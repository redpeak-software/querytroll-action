"""Offline on-demand estimates from logical table sizes and explicit pruning hints."""

from decimal import Decimal as D, ROUND_CEILING

from sqlglot import exp, parse, parse_one
from sqlglot.optimizer.scope import traverse_scope

from .cost import Catalog, amount, key, lookback_days, money
from .inputs import require
from .sql import (
    cartesian,
    filtered_window,
    is_derived_sort_scope,
    is_unbounded_star,
    line,
    model_tree,
    placeholder_column,
    table_valued,
    unwrap_column,
)

MIB = 2**20
TIB = 2**40
RULES = {
    "BQ001": ("BLOCK", "Missing partition filter", "Constrain the partition field directly."),
    "BQ002": ("WARN", "Wide SELECT *", "Read only the columns used downstream."),
    "BQ003": ("BLOCK", "Cartesian join", "Join on a key shared by both inputs."),
    "BQ004": ("BLOCK", "Unpruned MERGE or full refresh", "Bound the partitions being rebuilt."),
    "BQ005": (
        "WARN",
        "Sort inside CTE or subquery",
        "Move ORDER BY to the final query or limit the result.",
    ),
    "QT-BQ-PART": (
        "BLOCK",
        "BigQuery CREATE TABLE missing PARTITION BY",
        "Add PARTITION BY <date_or_timestamp_col> to CREATE TABLE DDL to prevent unpruned downstream scans.",
    ),
}


def field(value):
    return value.get("field") if isinstance(value, dict) else value


def partition_type(spec):
    if isinstance(spec, dict):
        return str(spec.get("data_type", "")).lower()
    return ""


def partition_column(node, declared):
    """Recognize documented BigQuery time filters only with constant extra arguments."""
    # A cast implicit in a mismatched truncation can prevent partition pruning.
    # Keep the original wrapper until we check the partition's declared type.
    if declared in {"timestamp", "date", "datetime"}:
        operand = node.unnest()
        for wrapper, kind in ((exp.TimestampTrunc, "timestamp"), (exp.DateTrunc, "date"),
                              (exp.DatetimeTrunc, "datetime")):
            if isinstance(operand, wrapper) and kind != declared:
                return None
    node = unwrap_column(node)
    if isinstance(node, (exp.DateAdd, exp.DateSub, exp.TimestampAdd, exp.TimestampSub)):
        if isinstance(node.expression, exp.Literal):
            return node.this
    elif isinstance(node, (exp.DateDiff, exp.DatetimeDiff, exp.TimestampDiff)):
        for column, other in ((node.this, node.expression), (node.expression, node.this)):
            if isinstance(other, (exp.Cast, exp.Date, exp.Timestamp)):
                other = other.this
            if isinstance(other, (exp.Literal, exp.CurrentDate, exp.CurrentDatetime,
                                  exp.CurrentTimestamp)):
                return column
    elif isinstance(node, exp.Extract) and node.this.name.upper() in ("DATE", "YEAR"):
        return node.expression
    elif isinstance(node, exp.TimeToStr) and isinstance(node.this, exp.TsOrDsToTimestamp):
        # SQLGlot normalizes the BigQuery %F format to %Y-%m-%d.
        fmt = node.args.get("format")
        zone = node.args.get("zone")
        if (isinstance(fmt, exp.Literal) and fmt.this in ("%Y-%m-%d", "%Y%m%d")
                and (zone is None or isinstance(zone, exp.Literal))):
            return node.this.this
    return node


def prunes(expr, alias, fields, single, declared=""):
    if isinstance(expr, exp.Paren):
        return prunes(expr.this, alias, fields, single, declared)
    if isinstance(expr, (exp.And, exp.Or)):
        combine = all if isinstance(expr, exp.Or) else any
        return combine(prunes(x, alias, fields, single, declared) for x in (expr.left, expr.right))
    if not isinstance(expr, (exp.EQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.In, exp.Between)):
        return False
    # An upper bound on a date alone admits the entire history. Match the
    # equivalent reversed comparison too, without reversing date functions.
    if isinstance(expr, (exp.LT, exp.LTE)) and isinstance(unwrap_column(expr.this), exp.Column):
        return False
    if isinstance(expr, (exp.GT, exp.GTE)) and isinstance(unwrap_column(expr.expression), exp.Column):
        return False
    col = partition_column(expr.this, declared)
    if not isinstance(col, exp.Column) and isinstance(
        expr, (exp.EQ, exp.GT, exp.GTE, exp.LT, exp.LTE)
    ):
        col = partition_column(expr.expression, declared)
    if not isinstance(col, exp.Column) or key(col.name) not in fields:
        return False
    if not (key(col.table) == key(alias) or (single and not col.table)):
        return False
    return not expr.find(exp.Query) and all(
        c is col or placeholder_column(c) for c in expr.find_all(exp.Column)
    )


class BigQueryCatalog(Catalog):
    engine = "bigquery"
    rate = D("6.25")

    def __init__(self, metadata, stats_path=None, *, capped=False):
        self.capped = capped
        self.runs = amount(metadata.get("runs_per_day", 1), "0.00001", "86400")
        self.days = amount(metadata.get("days_per_month", 30), "1", "31")
        self.schedules = metadata.get("schedules", {})
        self.tables, self.info, self.stats = {}, {}, {}
        self.partitioned = {}
        for name, row in metadata.get("tables", {}).items():
            name = key(name.replace("`", ""))
            require(name not in self.info, "duplicate table")
            lookback_days(row)
            self.info[name] = row
            values = {k.lower(): v for k, v in row.items()}
            size = values.get("total_logical_bytes", values.get("bytes"))
            if size is not None or "gb" in row:
                gb = amount(size, maximum="1e24") / 10**9 if size is not None else amount(row["gb"])
                self.tables[name] = (gb, gb, set())
        if stats_path:
            self.load_stats(stats_path)

    def scan(self, name, alias, condition, single, partition=None):
        name = name.replace("`", "")
        gb, _, _, calibrated, count = self.resolve(name)
        row = self.lookup(self.info, key(name)) or {}
        column = field(
            row.get("partition_field")
            or row.get("partition_by")
            or row.get("partition_key")
            or partition
        )
        partitioned = bool(
            column
            or row.get("partitioned")
            or amount(row.get("total_partitions", 0))
            or self.lookup(self.partitioned, key(name))
        )
        fields = (
            {key(column), "_PARTITIONTIME", "_PARTITIONDATE"}
            if column
            else {"_PARTITIONTIME", "_PARTITIONDATE"}
        )

        declared = next((partition_type(spec) for spec in (
            row.get("partition_field"), row.get("partition_by"), row.get("partition_key"), partition
        ) if column and field(spec) and key(field(spec)) == key(column) and partition_type(spec)), "")

        def matches(test):
            return prunes(test, alias, fields, single, declared)

        bounded = partitioned and matches(condition)
        scanned = gb
        reduced = min(gb, amount(row.get("filtered_gb", gb))) if bounded else gb
        if reduced < gb:
            if filtered_window(condition, matches, function_hint=not self.capped,
                               days=lookback_days(row)) is not None:
                scanned = reduced
        mib = (scanned * 10**9 / MIB).to_integral_value(rounding=ROUND_CEILING)
        return dict(
            name=name,
            gb=gb,
            gb_scanned=scanned,
            billed_bytes=int(max(10, mib)) * MIB,
            partitioned=partitioned,
            bounded=bounded,
            calibrated=calibrated,
            row_count=count,
            column_count=amount(row.get("column_count", 0)),
            **({"filter_hint_ignored": True} if reduced < scanned else {}),
        )

    def quote_scan(self, uid, sources):
        runs = amount(self.schedules.get(uid, self.runs), "0.00001", "86400")
        billed = sum(s["billed_bytes"] for s in sources)
        usd = billed * self.rate / TIB
        return dict(
            size="BQ",
            gb_scanned=sum(s["gb_scanned"] for s in sources),
            billed_bytes=billed,
            runs_per_day=runs,
            usd_per_run=money(usd),
            monthly_usd=money(usd * runs * self.days),
        )


def analyze_query(
    uid, node, text, cfg, guards, refs, compiled, catalog, previous, manifest, *, jinja_fallback=False
):
    raw_stmts = [s for s in parse(text, read="bigquery") if s is not None]
    raw_create = raw_stmts[0] if len(raw_stmts) == 1 and isinstance(raw_stmts[0], exp.Create) else None
    tree = model_tree(text, "bigquery")
    findings, sources = [], []
    full = str(cfg.get("full_refresh")).lower() == "true"
    incremental = cfg.get("materialized") == "incremental"

    target_name = node.get("relation_name") or node.get("alias") or node.get("name")
    dependencies = {}
    for dep in node.get("depends_on", {}).get("nodes", []):
        parent = manifest["nodes"].get(dep) or manifest.get("sources", {}).get(dep, {})
        relation = (
            parent.get("relation_name")
            or parent.get("identifier")
            or parent.get("alias")
            or parent.get("name")
        )
        if relation:
            dependencies[key(relation.replace("`", ""))] = (parent.get("config") or {}).get(
                "partition_by"
            )

    def add(code, expr, detail, fix):
        level, title, hint = RULES[code]
        findings.append(
            dict(
                rule=code,
                level=level,
                title=title,
                line=1 if compiled else line(expr),
                detail=detail,
                hint=hint,
                fix=fix,
            )
        )

    def scan(table, alias, condition, single, select=None, target=False, name=None):
        name = name or refs.get(table.name, ".".join(p.name for p in table.parts))
        if name is None:
            name = node.get("relation_name")
            require(name, "missing target relation")
        if alias in refs and not table.alias:
            alias = name.replace("`", "").split(".")[-1]
        partition = (
            cfg.get("partition_by")
            if target
            else catalog.lookup(dependencies, key(name.replace("`", "")))
        )
        source = catalog.scan(name, alias, condition, single, partition)
        sources.append(source)
        if source["partitioned"] and not source["bounded"]:
            add(
                "BQ001",
                table,
                f"{name} has no recognized partition bound.",
                "-- Filter the partition column against a constant date or range.",
            )
        if select and (source["column_count"] >= 20 or source["gb"] >= 1000):
            if any(is_unbounded_star(x, alias) for x in select.expressions):
                add("BQ002", select, f"All columns requested from {name}.", "SELECT id, event_date")
        return source

    if raw_create is not None and (raw_create.kind or "").upper() == "TABLE":
        props = raw_create.args.get("properties")
        prop_exprs = props.expressions if props else []
        is_temp = any(isinstance(p, exp.TemporaryProperty) for p in prop_exprs)
        has_partition = any(isinstance(p, exp.PartitionedByProperty) for p in prop_exprs)
        if not is_temp and not has_partition:
            tbl_label = ".".join(p.name for p in raw_create.this.parts if p.name) if isinstance(raw_create.this, exp.Table) else str(raw_create.this)
            add(
                "QT-BQ-PART",
                raw_create,
                f"CREATE TABLE {tbl_label} has no PARTITION BY clause.",
                f"CREATE OR REPLACE TABLE `{tbl_label}` PARTITION BY event_date AS ...",
            )

    for scope in traverse_scope(tree):
        select = scope.expression
        if isinstance(select, (exp.Select, exp.SetOperation)):
            order = select.args.get("order")
            if order and is_derived_sort_scope(select) and not select.args.get("limit"):
                add(
                    "BQ005",
                    order,
                    "Intermediate rows are sorted.",
                    "-- Remove the intermediate ORDER BY.",
                )
        if not isinstance(select, exp.Select):
            continue
        for join in select.args.get("joins", []):
            if cartesian(join):
                add(
                    "BQ003", join, "Join can multiply every input row.", "JOIN dim d ON f.id = d.id"
                )
        where = select.args.get("where")
        single = sum(1 for n, _ in scope.selected_sources.values() if not table_valued(n)) == 1
        for alias, (_, source) in scope.selected_sources.items():
            if isinstance(source, exp.Table):
                scan(source, alias, where and where.this, single, select)

    target_unknown = False
    if isinstance(tree, exp.Merge):
        on = tree.args.get("on")
        dest = scan(tree.this, tree.this.alias_or_name, on, False, target=True)
        using = tree.args["using"]
        if isinstance(using, exp.Table):
            scan(using, using.alias_or_name, on, False)
        unsafe = not dest["bounded"]
    elif incremental and not full and (cfg.get("incremental_strategy") or "merge") == "merge":
        predicates = cfg.get("incremental_predicates") or []
        require(isinstance(predicates, list), "expected incremental_predicates list")
        condition = (
            parse_one(" AND ".join(f"({p})" for p in predicates), read="bigquery")
            if predicates
            else None
        )
        target_key = key(target_name.replace("`", ""))
        if catalog.lookup(catalog.tables, target_key) or catalog.lookup(catalog.stats, target_key):
            dest = scan(tree, "DBT_INTERNAL_DEST", condition, False, target=True, name=target_name)
            unsafe = not dest["bounded"]
        else:
            target_unknown = True
            column = field(cfg.get("partition_by"))
            unsafe = not column or not prunes(
                condition, "DBT_INTERNAL_DEST", {key(column)}, False, partition_type(cfg.get("partition_by"))
            )
    else:
        explicit_rebuild = full or (previous and previous["incremental"] and not incremental)
        if explicit_rebuild:
            unsafe = (
                sources
                and (
                    not any(s["bounded"] for s in sources)
                    or any(s["partitioned"] and not s["bounded"] for s in sources)
                )
            )
        else:
            unsafe = (
                cfg.get("materialized") == "table"
                and any(s["partitioned"] and not s["bounded"] for s in sources)
            )
    if unsafe:
        add(
            "BQ004",
            tree,
            "The write can touch every partition.",
            "-- Restrict the destination in MERGE ON or use a bounded incremental model.",
        )
    return dict(
        **catalog.quote_scan(uid, sources),
        sources=sources,
        target_unknown=target_unknown,
        guarded=bool(guards),
        incremental=incremental,
        full_refresh=full,
        compiled=compiled,
        jinja_fallback=jinja_fallback,
        findings=sorted(findings, key=lambda x: (x["level"], x["rule"], x["line"])),
    )
