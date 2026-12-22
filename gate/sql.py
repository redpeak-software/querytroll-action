"""Static dbt substitution. Never render templates or execute macros."""

from decimal import Decimal
import ast
import re

from sqlglot import exp, parse
from sqlglot.optimizer.scope import traverse_scope

from .inputs import raw, require
from .cost import key, SIZES

RULES = {
    "SCG001": (
        "BLOCK",
        "Full refresh enabled",
        "Set full_refresh=false and bound the incremental read.",
    ),
    "SCG002": (
        "BLOCK",
        "Incremental guard removed",
        "Restore the incremental filter on the source.",
    ),
    "SCG003": (
        "BLOCK",
        "Unbounded table scan",
        "Limit the read to a recent slice of the clustering key.",
    ),
    "SCG004": ("BLOCK", "Cartesian join", "Join on a key shared by both inputs."),
    "SCG005": (
        "WARN",
        "DISTINCT after join",
        "Verify the join grain and deduplicate the right side first.",
    ),
    "SCG006": ("WARN", "Oversized warehouse", "Use a smaller warehouse for this input size."),
    "SCG007": ("WARN", "Sort inside CTE or subquery", "Move ORDER BY to the final SELECT or add LIMIT."),
    "SCG008": ("WARN", "Wide projection", "Project only the columns consumed downstream."),
    "SCG009": (
        "BLOCK",
        "Incremental materialization removed",
        "Restore incremental materialization and its filter.",
    ),
    "QT-SF-REBUILD": (
        "BLOCK",
        "Snowflake destructive text-type or clustered rebuild",
        "Normalize Snowflake text types to canonical VARCHAR; avoid DROP+ADD COLUMN or full CLUSTER BY table rewrites.",
    ),
}
CORRECTNESS_RULES = {
    "SCG010": (
        "WARN",
        "Session-dependent date/timestamp filter",
        "Use CONVERT_TIMEZONE('UTC', CURRENT_TIMESTAMP()) before extracting a UTC date.",
    ),
    "SCG011": (
        "WARN",
        "Nullable subquery in NOT IN",
        "Replace NOT IN (SELECT ...) with NOT EXISTS or add WHERE <col> IS NOT NULL in the subquery.",
    ),
    "SCG012": (
        "WARN",
        "Non-deterministic LIMIT or ROW_NUMBER",
        "Use ORDER BY with a stable key before LIMIT or inside ROW_NUMBER() OVER (...).",
    ),
}
ALL_RULES = {**RULES, **CORRECTNESS_RULES}
LARGE = 1000
SMALL = 10
# Consume an unfinished delimiter once instead of retrying every opener
# against the remaining input. Reject the incomplete token in prepare().
TOKEN = re.compile(
    r"""(?P<comment>--[^\r\n]*|/\*.*?(?:\*/|\Z)|\{#.*?(?:#\}|\Z))|(?P<string>'(?:''|\\.|[^'\\])*'|\$\$.*?\$\$|"(?:""|[^"])*")|(?P<expr>\{\{.*?(?:\}\}|\Z))|(?P<tag>\{%.*?(?:%\}|\Z))""",
    re.S,
)
GUARD = re.compile(r"if\s+is_incremental\s*\(\s*\)\s*$", re.I)
SET_ASSIGN = re.compile(r"^set\s+([A-Za-z_]\w*)\s*=\s*(.+)$", re.S)
SET_BLOCK = re.compile(r"^set\s+([A-Za-z_]\w*)\s*$")
ENDSET = re.compile(r"^endset\s*$")
DATE = re.compile(r"(?:^|_)(?:date|day|month|year|time|timestamp|dt|ts|at)$", re.I)
MACRO_NS = frozenset({"dbt_utils", "dbt", "dbt_date", "adapter", "target", "modules"})
BUILTIN_NAMES = frozenset({"run_started_at", "invocation_id", "schema", "database", "model"})
CONFIG_COST_KEYS = frozenset({
    "incremental_strategy",
    "partition_by",
    "incremental_predicates",
    "materialized",
    "full_refresh",
    "snowflake_warehouse",
    "warehouse",
})
_UNKNOWN = object()


def _eval_static(expr, vars_map):
    if isinstance(expr, ast.Constant) and isinstance(expr.value, (int, float, str, bool, type(None))):
        return expr.value
    if isinstance(expr, ast.Name):
        low = expr.id.lower()
        if low in ("true", "false", "none"):
            return {"true": True, "false": False, "none": None}[low]
        if expr.id in vars_map and vars_map[expr.id] is not _UNKNOWN:
            return vars_map[expr.id]
        raise ValueError("unknown name")
    if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, (ast.UAdd, ast.USub)):
        val = _eval_static(expr.operand, vars_map)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return val if isinstance(expr.op, ast.UAdd) else -val
        raise ValueError("invalid unary")
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, (ast.Add, ast.Sub, ast.Mult, ast.FloorDiv, ast.Mod)):
        left, right = _eval_static(expr.left, vars_map), _eval_static(expr.right, vars_map)
        if isinstance(expr.op, ast.Add) and isinstance(left, str) and isinstance(right, str):
            return left + right
        if (
            isinstance(left, (int, float))
            and isinstance(right, (int, float))
            and not isinstance(left, bool)
            and not isinstance(right, bool)
        ):
            if isinstance(expr.op, ast.Add):
                return left + right
            if isinstance(expr.op, ast.Sub):
                return left - right
            if isinstance(expr.op, ast.Mult):
                return left * right
            if isinstance(expr.op, ast.FloorDiv) and right != 0:
                return left // right
            if isinstance(expr.op, ast.Mod) and right != 0:
                return left % right
        raise ValueError("invalid binop")
    if isinstance(expr, (ast.List, ast.Tuple)):
        return [_eval_static(x, vars_map) for x in expr.elts]
    if isinstance(expr, ast.Dict):
        return {
            _eval_static(k, vars_map): _eval_static(v, vars_map)
            for k, v in zip(expr.keys, expr.values)
            if k is not None
        }
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id == "var":
        if len(expr.args) >= 2:
            return _eval_static(expr.args[1], vars_map)
        for kw in expr.keywords:
            if kw.arg == "default":
                return _eval_static(kw.value, vars_map)
    raise ValueError("non-static expression")


def _sql_literal(value):
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if value is None:
        return "NULL"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return "'" + value.replace("'", "''") + "'"
    return None


def _attr_root(expr):
    cur = expr
    while isinstance(cur, ast.Attribute):
        cur = cur.value
    return cur.id if isinstance(cur, ast.Name) else None


def prepare(sql, node, manifest, *, disable_guard=False):
    config = dict(node.get("config") or {})
    refs = {}
    vars_map = {}
    guards = []
    active = True
    inside = False
    in_set_block = False
    unsupported = False
    jinja_fallback = False
    macro_seq = 0

    def next_macro(prefix="SCG_MACRO_"):
        nonlocal macro_seq, jinja_fallback
        jinja_fallback = True
        token = f"{prefix}{macro_seq}"
        macro_seq += 1
        return token

    guard_offset, guard_line = 0, 1

    def replace(match):
        nonlocal guard_offset, guard_line
        nonlocal active, inside, in_set_block, unsupported, jinja_fallback
        text = match[0]
        closer = {"/*": "*/", "{#": "#}", "{{": "}}", "{%": "%}"}.get(text[:2])
        require(not closer or text[2:].endswith(closer), "unterminated comment or template")
        blank = " " + "\n" * text.count("\n")
        if match.lastgroup == "comment":
            return blank
        if match.lastgroup == "string":
            return text if (active and not in_set_block) else blank
        body = text[2:-2].strip(" -\t\n\r")
        if match.lastgroup == "tag":
            if GUARD.fullmatch(body) and not inside and not in_set_block:
                guard_line += sql.count("\n", guard_offset, match.start())
                guard_offset = match.start()
                guards.append(guard_line)
                inside, active = True, not disable_guard
            elif inside and body == "else":
                active = not active
            elif inside and body == "endif":
                inside, active = False, True
            elif in_set_block and ENDSET.fullmatch(body):
                in_set_block = False
            elif active and not in_set_block:
                m_set = SET_ASSIGN.fullmatch(body)
                m_blk = SET_BLOCK.fullmatch(body)
                if m_set:
                    var_name, rhs = m_set.group(1), m_set.group(2)
                    try:
                        vars_map[var_name] = _eval_static(ast.parse(rhs, mode="eval").body, vars_map)
                    except (SyntaxError, ValueError, TypeError):
                        vars_map[var_name] = _UNKNOWN
                    jinja_fallback = True
                elif m_blk:
                    vars_map[m_blk.group(1)] = _UNKNOWN
                    in_set_block = True
                    jinja_fallback = True
                else:
                    unsupported = True
            elif not in_set_block:
                unsupported = True
            return blank
        if not active or in_set_block:
            return blank
        if body == "this":
            refs["SCG_THIS"] = None
            return "SCG_THIS" + blank
        if body in vars_map:
            jinja_fallback = True
            lit = _sql_literal(vars_map[body]) if vars_map[body] is not _UNKNOWN else None
            return (lit if lit is not None else next_macro("SCG_VAR_")) + blank
        try:
            call = ast.parse(body, mode="eval").body
            if isinstance(call, ast.Attribute) and _attr_root(call) in MACRO_NS:
                return next_macro() + blank
            if isinstance(call, ast.Name) and call.id in BUILTIN_NAMES:
                return next_macro() + blank
            if isinstance(call, ast.Call):
                if isinstance(call.func, ast.Name):
                    func = call.func.id
                    if func == "config":
                        for kw in call.keywords:
                            if kw.arg in CONFIG_COST_KEYS:
                                try:
                                    config[kw.arg] = _eval_static(kw.value, vars_map)
                                except (ValueError, TypeError):
                                    if kw.arg not in config:
                                        jinja_fallback = True
                        return blank
                    if func in ("ref", "source"):
                        args = [_eval_static(arg, vars_map) for arg in call.args]
                        ref = args[-1]
                        choices = []
                        for dep in node.get("depends_on", {}).get("nodes", []):
                            other = manifest["nodes"].get(dep) or manifest.get("sources", {}).get(
                                dep, {}
                            )
                            if other.get("name") != ref:
                                continue
                            if func == "source" and other.get("source_name") != args[0]:
                                continue
                            if func == "ref" and len(args) > 1 and other.get("package_name") != args[0]:
                                continue
                            choices.append(
                                other.get("relation_name")
                                or other.get("identifier")
                                or other.get("alias")
                                or ref
                            )
                        require(len(choices) <= 1, "ambiguous dbt relation")
                        placeholder = "SCG_REF_" + str(len(refs))
                        refs[placeholder] = (
                            choices[0] if choices else (".".join(args) if func == "source" else ref)
                        )
                        return placeholder + blank
                    if func in ("var", "env_var"):
                        try:
                            val = _eval_static(call, vars_map)
                            lit = _sql_literal(val)
                            if lit is not None:
                                jinja_fallback = True
                                return lit + blank
                        except (ValueError, TypeError):
                            pass
                        return next_macro() + blank
                    if func == "is_incremental":
                        return next_macro() + blank
                elif isinstance(call.func, ast.Attribute) and _attr_root(call.func) in MACRO_NS:
                    return next_macro() + blank
        except (IndexError, SyntaxError, ValueError, TypeError):
            pass
        unsupported = True
        return blank

    parts = []
    last = 0
    for match in TOKEN.finditer(sql):
        segment = sql[last : match.start()]
        parts.extend([segment if (active and not in_set_block) else "\n" * segment.count("\n"), replace(match)])
        last = match.end()
    require(not inside, "unterminated incremental block")
    require(not in_set_block, "unterminated set block")
    parts.append(sql[last:])
    compiled = node.get("compiled_code") or node.get("compiled_sql")
    if unsupported:
        require(
            compiled and sql.strip() == (raw(node) or "").strip(),
            "unsupported template requires matching compiled_code",
        )
        return compiled, config, guards, {}, True
    if jinja_fallback and compiled and sql.strip() == (raw(node) or "").strip():
        return compiled, config, guards, {}, True
    if jinja_fallback:
        config["_jinja_fallback"] = True
    return "".join(parts), config, guards, refs, False


def line(expr):
    return min((x.meta["line"] for x in expr.walk() if "line" in x.meta), default=1)


def table_valued(node):
    if isinstance(node, (exp.Unnest, exp.TableFromRows, exp.Explode)):
        return True
    if isinstance(node, exp.Lateral):
        return not isinstance(node.this, exp.Subquery)
    return False


def unwrap_column(node):
    while isinstance(
        node,
        (
            exp.Paren,
            exp.Date,
            exp.TsOrDsToDate,
            exp.TimestampTrunc,
            exp.DateTrunc,
            exp.DatetimeTrunc,
        ),
    ) or (
        isinstance(node, exp.Cast)
        and isinstance(node.to, exp.DataType)
        and node.to.this
        in (
            exp.DataType.Type.DATE,
            exp.DataType.Type.DATETIME,
            exp.DataType.Type.TIMESTAMP,
            exp.DataType.Type.TIMESTAMPTZ,
        )
    ):
        node = node.this
    return node


def placeholder_column(col):
    return not col.table and col.name.startswith(("SCG_VAR_", "SCG_MACRO_"))


def bounded(expr, alias, keys, single):
    """Look for local conjuncts on the correct alias. Both OR branches must prune."""
    if isinstance(expr, exp.Paren):
        return bounded(expr.this, alias, keys, single)
    if isinstance(expr, (exp.And, exp.Or)):
        combine = all if isinstance(expr, exp.Or) else any
        return combine(bounded(c, alias, keys, single) for c in (expr.left, expr.right))
    if not isinstance(expr, (exp.Between, exp.EQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.In)):
        return False
    col = None
    if isinstance(expr, (exp.Between, exp.EQ, exp.GT, exp.GTE, exp.In)):
        candidate = unwrap_column(expr.this)
        if isinstance(candidate, exp.Column):
            col = candidate
    if col is None and isinstance(expr, (exp.EQ, exp.LT, exp.LTE)):
        candidate = unwrap_column(expr.expression)
        if isinstance(candidate, exp.Column):
            col = candidate
    if not isinstance(col, exp.Column) or not (
        key(col.table) == key(alias) or (single and not col.table)
    ):
        return False
    if key(col.name) not in keys and (keys or not DATE.search(col.name)):
        return False
    return not expr.find(exp.Query) and not any(
        c is not col
        and not placeholder_column(c)
        and c.find_ancestor(exp.Select) is col.find_ancestor(exp.Select)
        for c in expr.find_all(exp.Column)
    )


def recent_bound(value, days):
    """Recognize a literal offset within the supplied calendar-day horizon."""
    def fits(literal, *, addition=False):
        if not isinstance(literal, exp.Literal) or literal.this is None:
            return False
        value = literal.this
        if not re.fullmatch(r"-?[0-9]{1,5}", value):
            return False
        offset = int(value)
        return 0 <= (-offset if addition else offset) <= days

    current = (exp.CurrentDate, exp.CurrentDatetime, exp.CurrentTimestamp)
    value = value.unnest()
    if isinstance(value, current):
        return True
    if not isinstance(value, (exp.Sub, exp.DateAdd, exp.DateSub, exp.TimestampAdd, exp.TimestampSub)):
        return False
    if not isinstance(value.this.unnest(), current):
        return False
    amount = value.expression
    if isinstance(value, exp.Sub):
        if not isinstance(amount, exp.Interval):
            return fits(amount)
        unit, amount = amount.text("unit"), amount.this
    else:
        unit = value.text("unit")
    if unit.upper() != "DAY":
        return False
    if isinstance(value, (exp.DateAdd, exp.TimestampAdd)):
        if isinstance(amount, exp.Neg):
            amount = amount.this
        else:
            return fits(amount, addition=True)
    return fits(amount)


def filtered_window(expr, matches, *, function_hint=False, days=1):
    """Return a qualifying guard, or None if a small filtered read is unsupported.

    The predicate must apply to this physical source. A conjunction needs one
    such guard. For a union of ranges, only a common guard proves the same slice.
    """
    def visit(child):
        return filtered_window(child, matches, function_hint=function_hint, days=days)

    if isinstance(expr, exp.Paren):
        return visit(expr.this)
    if isinstance(expr, (exp.And, exp.Or)):
        left = visit(expr.left)
        if isinstance(expr, exp.And):
            return left or visit(expr.right)
        if left is not None and left == visit(expr.right):
            return left
        return None
    if not matches(expr):
        return None
    column, value = expr.this, expr.expression
    reverse = isinstance(expr, (exp.LT, exp.LTE, exp.EQ)) and isinstance(unwrap_column(value), exp.Column)
    if reverse:
        column, value = value, column
    if not isinstance(unwrap_column(column), exp.Column):
        # Retain BigQuery's documented function scenarios for uncapped
        # estimates. Recognizing the function alone cannot prove a cap.
        return expr if function_hint else None
    for trunc in column.find_all(exp.TimestampTrunc, exp.DateTrunc, exp.DatetimeTrunc):
        if trunc.text("unit").upper() not in ("DAY", "HOUR", "MINUTE", "SECOND"):
            return None
    if isinstance(expr, exp.Between):
        low, high = expr.args["low"], expr.args["high"]
        return expr if recent_bound(low, days) and recent_bound(high, days) else None
    if isinstance(expr, exp.In):
        if len(expr.expressions) != 1:
            return None
        value = expr.expressions[0]
    if isinstance(expr, (exp.EQ, exp.In)):
        return expr if isinstance(unwrap_column(value), exp.Literal) or recent_bound(value, days) else None
    if (reverse or isinstance(expr, (exp.GT, exp.GTE))) and recent_bound(value, days):
        return expr
    return None


def cartesian(join):
    if table_valued(join.this):
        return False
    if join.kind == "CROSS":
        return True
    if join.args.get("using") or join.method == "NATURAL":
        return False
    on = join.args.get("on")
    if not on:
        return True
    right = key(join.this.alias_or_name)

    def links_inputs(test):
        if isinstance(test, exp.Paren):
            return links_inputs(test.this)
        if isinstance(test, (exp.And, exp.Or)):
            # Every OR arm needs a link; one constrained AND term suffices.
            combine = all if isinstance(test, exp.Or) else any
            return combine(links_inputs(side) for side in (test.left, test.right))
        columns = list(test.find_all(exp.Column))
        aliases = {key(c.table) for c in columns if c.table}
        if len(columns) < 2:
            return False
        if all(c.table for c in columns):
            return right in aliases and len(aliases) >= 2
        return len({c.sql() for c in columns}) >= 2

    return not links_inputs(on)


def _iter_in_scope(root, *, filter_values=False):
    """Nested filters have their own scope. A scalar projection can feed the outer filter."""
    stack = [root]
    while stack:
        node = stack.pop()
        yield node
        if filter_values:
            if isinstance(node, exp.Exists):
                continue  # EXISTS ignores the projected value.
            if isinstance(node, exp.Select):
                stack.extend(reversed(node.expressions))
                continue
            if isinstance(node, exp.Subquery):
                stack.append(node.this)
                continue
            if isinstance(node, exp.SetOperation):
                stack.extend([node.expression, node.this])
                continue
        for child in reversed(list(node.iter_expressions())):
            if isinstance(child, exp.Query) and not filter_values:
                continue
            stack.append(child)


def _is_explicit_tz_wrapped(node, stop):
    cur = node.parent
    while cur is not None:
        if isinstance(cur, (exp.ConvertTimezone, exp.AtTimeZone)):
            return True
        if isinstance(cur, exp.Anonymous) and cur.name.upper() in {
            "CONVERT_TIMEZONE",
            "SYS_EXTRACT_UTC",
        }:
            return True
        if cur is stop:
            break
        cur = cur.parent
    return False


def _session_dependent_time_node(expr, stop):
    for node in _iter_in_scope(expr, filter_values=True):
        if isinstance(node, exp.CurrentDate):
            # CURRENT_DATE('UTC') passes an explicit timezone literal.
            if isinstance(node.this, exp.Literal) and node.this.is_string:
                continue
            # Once the session date has been selected, converting it cannot
            # recover the instant at which to choose the target zone's date.
            return node
        elif isinstance(node, exp.Localtimestamp):
            if not _is_explicit_tz_wrapped(node, stop):
                return node
        elif isinstance(node, exp.CurrentTimestamp):
            # Snowflake SYSDATE() always returns UTC (parsed with sysdate=True).
            if node.args.get("sysdate"):
                continue
            if not _is_explicit_tz_wrapped(node, stop):
                return node
    return None


def _unwrap_parens(node):
    while isinstance(node, exp.Paren):
        node = node.this
    return node


def _is_non_null_literal(node):
    node = _unwrap_parens(node)
    if isinstance(node, exp.Neg):
        node = _unwrap_parens(node.this)
    return isinstance(node, (exp.Literal, exp.Boolean))


def _guaranteed_non_null_expr(expr):
    expr = _unwrap_parens(expr)
    if _is_non_null_literal(expr):
        return True
    if isinstance(expr, exp.Count):
        return True
    if isinstance(expr, exp.Window) and isinstance(expr.this, (exp.Count, exp.RowNumber)):
        return True
    if isinstance(expr, exp.If):
        # SQLGlot normalizes Snowflake ZEROIFNULL(x) to IF(x IS NULL, 0, x).
        test = expr.this
        if isinstance(test, exp.Is) and isinstance(test.expression, exp.Null):
            return _is_non_null_literal(expr.args.get("true")) and test.this == expr.args.get("false")
    if isinstance(expr, exp.Coalesce):
        args = [expr.this, *expr.expressions]
        return any(a is not None and _is_non_null_literal(a) for a in args)
    if isinstance(expr, exp.Anonymous) and expr.name.upper() in {"IFNULL", "NVL", "ZEROIFNULL"}:
        if expr.name.upper() == "ZEROIFNULL":
            return True
        return any(_is_non_null_literal(a) for a in expr.expressions)
    return False


def _identifier_key(identifier):
    return identifier.name if identifier.quoted else identifier.name.upper()


def _same_column_ref(projected, target):
    projected = _unwrap_parens(projected)
    target = _unwrap_parens(target)
    if isinstance(projected, exp.Column) and isinstance(target, exp.Column):
        if _identifier_key(projected.this) != _identifier_key(target.this):
            return False
        if projected.table and target.table:
            return [_identifier_key(p) for p in projected.parts] == [
                _identifier_key(p) for p in target.parts
            ]
        if projected.table or target.table:
            # A correlated outer alias is not a guard for a local column.
            select = projected.find_ancestor(exp.Select)
            source = select.args.get("from_")
            if not source or select.args.get("joins"):
                return False
            alias = source.this.args.get("alias")
            local = alias.this if alias else source.this.this
            qualified = projected if projected.table else target
            return isinstance(local, exp.Identifier) and (
                _identifier_key(local) == _identifier_key(qualified.args["table"])
            )
        return True
    return projected == target


def _predicate_guards_not_null(pred, projected):
    pred = _unwrap_parens(pred)
    if isinstance(pred, exp.And):
        return any(_predicate_guards_not_null(side, projected) for side in (pred.left, pred.right))
    if isinstance(pred, exp.Or):
        return all(_predicate_guards_not_null(side, projected) for side in (pred.left, pred.right))
    if isinstance(pred, (exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE)):
        return any(_same_column_ref(projected, side) for side in (pred.left, pred.right))
    if isinstance(pred, exp.Between):
        return _same_column_ref(projected, pred.this)
    if isinstance(pred, exp.Not):
        inner = _unwrap_parens(pred.this)
        if isinstance(inner, exp.Is) and isinstance(inner.expression, exp.Null):
            return _same_column_ref(projected, inner.this)
    if isinstance(pred, exp.NullSafeNEQ):
        if isinstance(pred.expression, exp.Null):
            return _same_column_ref(projected, pred.this)
        if isinstance(pred.this, exp.Null):
            return _same_column_ref(projected, pred.expression)
    return False


def _subquery_filters_non_null(query):
    query = _unwrap_parens(query)
    while isinstance(query, exp.Subquery):
        query = query.this
    if isinstance(query, exp.Except):
        return _subquery_filters_non_null(query.this)
    if isinstance(query, exp.Intersect):
        return _subquery_filters_non_null(query.this) or _subquery_filters_non_null(query.expression)
    if isinstance(query, exp.Union):
        return _subquery_filters_non_null(query.this) and _subquery_filters_non_null(
            query.expression
        )
    if not isinstance(query, exp.Select):
        return False
    filters = [query.args.get(name) for name in ("where", "having", "qualify")]
    projections = query.expressions
    if not projections:
        return False
    for item in projections:
        proj = item.this if isinstance(item, exp.Alias) else item
        if proj.is_star:
            return False
        if _guaranteed_non_null_expr(proj):
            continue
        if not any(f and _predicate_guards_not_null(f.this, proj) for f in filters):
            return False
    return True


def _not_in_subqueries(select):
    for node in _iter_in_scope(select):
        # Snowflake SQLGlot parses `x NOT IN (SELECT ...)` and `x != ALL (SELECT ...)` as NEQ(All(Query)).
        if isinstance(node, exp.NEQ) and isinstance(node.expression, exp.All):
            target = node.expression.this
            if isinstance(target, exp.Subquery):
                target = target.this
            if isinstance(target, exp.Query):
                yield node, target
        elif isinstance(node, exp.Not):
            inner = _unwrap_parens(node.this)
            if isinstance(inner, exp.In):
                subq = inner.args.get("query")
                if isinstance(subq, exp.Subquery) and isinstance(subq.this, exp.Query):
                    yield node, subq.this
                elif isinstance(subq, exp.Query):
                    yield node, subq


def _limit_selects_rows(limit_node):
    if isinstance(limit_node, exp.Limit):
        val = limit_node.expression
    elif isinstance(limit_node, exp.Fetch):
        val = limit_node.args.get("count")
    else:
        return False
    val = _unwrap_parens(val)
    if isinstance(val, exp.Literal) and re.fullmatch("0+", val.this):
        return False
    if isinstance(val, exp.Null) or (isinstance(val, (exp.Literal, exp.RawString)) and val.this == ""):
        # Snowflake treats NULL and empty strings as unlimited.
        offset = limit_node.parent.args.get("offset")
        return bool(
            offset and not isinstance(offset.expression, exp.Null)
            and offset.expression.name not in ("0", "")
        )
    return True


def _has_order(expr):
    order = expr.args.get("order")
    if not order:
        return False
    for item in order.expressions:
        value = _unwrap_parens(item.this)
        if isinstance(value, (exp.Null, exp.Boolean, exp.RawString)):
            continue
        if isinstance(value, exp.Literal):
            # Only query-level integer ordinals refer to projection positions.
            if isinstance(expr, exp.Window) or not value.is_int:
                continue
        if isinstance(expr, exp.Window) and value in (expr.args.get("partition_by") or []):
            continue
        return True
    return False


def _check_correctness(scopes, add, loc):
    for scope in scopes:
        expr = scope.expression
        limit = expr.args.get("limit")
        if limit and _limit_selects_rows(limit) and not _has_order(expr):
            add(
                "SCG012",
                loc(limit),
                "LIMIT without a meaningful ORDER BY returns arbitrary rows across runs.",
                "ORDER BY id LIMIT 100",
            )
        if not isinstance(expr, exp.Select):
            continue

        # SCG010: Session-dependent CURRENT_DATE/CURRENT_TIMESTAMP/LOCALTIMESTAMP in filter predicates.
        filter_clauses = []
        where = expr.args.get("where")
        if where:
            filter_clauses.append(("WHERE", where))
        for join in expr.args.get("joins", []):
            on = join.args.get("on")
            if on:
                filter_clauses.append(("JOIN ON", on))
        having = expr.args.get("having")
        if having:
            filter_clauses.append(("HAVING", having))
        qualify = expr.args.get("qualify")
        if qualify:
            filter_clauses.append(("QUALIFY", qualify))
        for clause_name, clause_expr in filter_clauses:
            offender = _session_dependent_time_node(clause_expr, clause_expr)
            if offender is not None:
                add(
                    "SCG010",
                    loc(offender if "line" in offender.meta else offender.parent),
                    f"Session-dependent date/timestamp in {clause_name} without explicit timezone conversion.",
                    "CONVERT_TIMEZONE('UTC', CURRENT_TIMESTAMP())::DATE",
                )

        # SCG011: Nullable subquery in NOT IN (SELECT ...).
        for pred_node, subquery in _not_in_subqueries(expr):
            if not _subquery_filters_non_null(subquery):
                add(
                    "SCG011",
                    loc(pred_node),
                    "NOT IN (SELECT ...) returns zero rows silently if the subquery produces any NULL.",
                    "WHERE NOT EXISTS (SELECT 1 FROM other o WHERE o.id = t.id)",
                )

        # An outer ORDER BY cannot order a window.
        for node in _iter_in_scope(expr):
            if isinstance(node, exp.Window):
                is_row_number = isinstance(node.this, exp.RowNumber) or (
                    isinstance(node.this, exp.Anonymous) and node.this.name.upper() == "ROW_NUMBER"
                )
                if is_row_number and not _has_order(node):
                    add(
                        "SCG012",
                        loc(node),
                        "ROW_NUMBER() OVER (...) without a meaningful ORDER BY assigns arbitrary row numbers across runs.",
                        "ROW_NUMBER() OVER (PARTITION BY id ORDER BY updated_at DESC)",
                    )


def is_unbounded_star(expr, alias):
    """Return True for SELECT * or alias.*, exempting intentional EXCEPT/EXCLUDE projections."""
    if not expr.is_star:
        return False
    star = expr.this if isinstance(expr, exp.Column) else expr
    if isinstance(star, exp.Star) and star.args.get("except_"):
        return False
    return not isinstance(expr, exp.Column) or key(expr.table) == key(alias)


def is_derived_sort_scope(query):
    """Return True if query is directly a CTE, set-op branch, or derived FROM/JOIN subquery."""
    parent = query.parent
    while isinstance(parent, exp.Subquery):
        parent = parent.parent
    return isinstance(parent, (exp.CTE, exp.From, exp.Join, exp.SetOperation))


_SNOWFLAKE_NONCANONICAL_TEXT_TYPES = frozenset({
    exp.DataType.Type.TEXT,
    exp.DataType.Type.CHAR,
    exp.DataType.Type.NCHAR,
    exp.DataType.Type.NVARCHAR,
})
_SNOWFLAKE_RENAME_ACTIONS = (exp.AlterRename, exp.RenameColumn)


def _table_label(tbl):
    if isinstance(tbl, exp.Table):
        return ".".join(p.name for p in tbl.parts if p.name)
    return str(tbl)


def _check_snowflake_ddl(statements, add, loc):
    """Detect Snowflake destructive text-type ALTERs, DROP+ADD COLUMN, and CLUSTER BY rewrites."""
    dropped_by_table = {}
    affected_tables = []
    flagged_tables = set()

    for stmt in statements:
        if isinstance(stmt, exp.Alter) and (stmt.args.get("kind") or "").upper() == "TABLE":
            tbl_name = _table_label(stmt.this)
            tbl_key = key(tbl_name)
            actions = stmt.args.get("actions") or []
            is_pure_rename = bool(actions) and all(
                isinstance(a, _SNOWFLAKE_RENAME_ACTIONS) for a in actions
            )
            if tbl_name and not is_pure_rename:
                affected_tables.append(tbl_name)
            dropped_cols = dropped_by_table.setdefault(tbl_key, {})
            for action in actions:
                if isinstance(action, exp.AlterColumn):
                    dtype = action.args.get("dtype")
                    if isinstance(dtype, exp.DataType) and dtype.this in _SNOWFLAKE_NONCANONICAL_TEXT_TYPES:
                        col_name = action.this.name if hasattr(action.this, "name") else str(action.this)
                        flagged_tables.add(tbl_key)
                        add(
                            "QT-SF-REBUILD",
                            loc(action),
                            f"ALTER COLUMN {col_name} to non-canonical Snowflake text type on {tbl_name} can trigger schema-diff rebuilds and AUTOMATIC_CLUSTERING credit burn.",
                            f"-- Normalize to canonical VARCHAR / VARCHAR(16777216) (metadata-only widening); avoid STRING/TEXT/CHAR/NVARCHAR alias churn on {tbl_name}.",
                        )
                elif isinstance(action, exp.Drop) and (action.args.get("kind") or "").upper() == "COLUMN":
                    for col in action.args.get("tables") or ([action.this] if action.this else []):
                        col_name = col.name if hasattr(col, "name") else str(col)
                        if col_name:
                            dropped_cols[key(col_name)] = (col_name, loc(action))
                elif isinstance(action, exp.ColumnDef):
                    col_name = action.this.name if hasattr(action.this, "name") else str(action.this)
                    if col_name and key(col_name) in dropped_cols:
                        _, drop_line = dropped_cols[key(col_name)]
                        flagged_tables.add(tbl_key)
                        add(
                            "QT-SF-REBUILD",
                            loc(action),
                            f"DROP COLUMN + ADD COLUMN on {tbl_name}.{col_name} (dropped L{drop_line}) destroys micro-partitions and triggers AUTOMATIC_CLUSTERING re-billing.",
                            f"-- Avoid DROP+ADD on {tbl_name}.{col_name}; use metadata-only widening or an additive column.",
                        )
                elif isinstance(action, (exp.Cluster, getattr(exp, "ClusterProperty", exp.Cluster))):
                    flagged_tables.add(tbl_key)
                    add(
                        "QT-SF-REBUILD",
                        loc(action),
                        f"ALTER TABLE {tbl_name} CLUSTER BY rewrites micro-partitions and triggers recurring AUTOMATIC_CLUSTERING credits.",
                        f"-- Check SYSTEM$CLUSTERING_INFORMATION('{tbl_name}') before changing CLUSTER BY.",
                    )
        elif isinstance(stmt, exp.Create) and (stmt.kind or "").upper() == "TABLE":
            if stmt.args.get("replace"):
                props = stmt.args.get("properties")
                cluster_types = (exp.Cluster, getattr(exp, "ClusterProperty", exp.Cluster))
                if props and any(isinstance(p, cluster_types) for p in props.expressions):
                    tbl_name = _table_label(stmt.this)
                    flagged_tables.add(key(tbl_name))
                    add(
                        "QT-SF-REBUILD",
                        loc(stmt),
                        f"CREATE OR REPLACE TABLE {tbl_name} with CLUSTER BY destroys micro-partitions and re-triggers full AUTOMATIC_CLUSTERING billing.",
                        f"-- Use incremental MERGE / INSERT OVERWRITE instead of CREATE OR REPLACE TABLE on clustered table {tbl_name}.",
                    )
    return affected_tables, flagged_tables


def model_tree(text, dialect):
    statements = parse(text, read=dialect)
    require(len(statements) == 1, "expected a single model query")
    tree = statements[0]
    if isinstance(tree, exp.Create) and tree.kind == "TABLE":
        tree = tree.expression
    require(isinstance(tree, (exp.Query, exp.Merge)), "expected a query or MERGE")
    # SQLGlot accepts an unfinished SELECT as an empty projection.
    require(all(q.expressions for q in tree.find_all(exp.Select)), "missing SELECT projection")
    return tree


def analyze(uid, node, sql, manifest, catalog, previous=None, *, include_correctness=False):
    text, cfg, guards, refs, compiled = prepare(sql, node, manifest)
    materialized = cfg.get("materialized", "view")
    flag = str(cfg.get("full_refresh")).lower()
    require(flag in ("true", "false", "none"), "invalid full_refresh")
    full = flag == "true"
    incremental = materialized == "incremental"
    if guards and (full or not incremental):
        text, cfg, _, refs, compiled = prepare(sql, node, manifest, disable_guard=True)
    jinja_fallback = bool(cfg.pop("_jinja_fallback", False))
    if catalog.engine == "bigquery":
        from .bigquery import analyze_query

        return analyze_query(
            uid,
            node,
            text,
            cfg,
            guards,
            refs,
            compiled,
            catalog,
            previous,
            manifest,
            jinja_fallback=jinja_fallback,
        )
    raw_statements = [s for s in parse(text, read="snowflake") if s is not None]
    findings = []
    sources = []
    factor = Decimal(1)
    warehouse = cfg.get("snowflake_warehouse") or cfg.get("warehouse") or catalog.default
    size = catalog.warehouse(warehouse)[0]

    def loc(expr):
        return 1 if compiled else line(expr)

    def add(code, at, detail, fix):
        level, title, hint = ALL_RULES[code]
        finding = dict(rule=code, level=level, title=title, line=at, detail=detail, hint=hint, fix=fix)
        if code in CORRECTNESS_RULES:
            finding["category"] = "correctness"
        findings.append(finding)

    # Support Snowflake ALTER TABLE DDL scripts (single or multi-statement DROP+ADD COLUMN migrations)
    if raw_statements and all(isinstance(s, exp.Alter) for s in raw_statements):
        affected, flagged_tables = _check_snowflake_ddl(raw_statements, add, loc)
        seen_tables = set()
        for tbl_name in affected:
            tk = key(tbl_name)
            if tk in seen_tables:
                continue
            seen_tables.add(tk)
            flagged = tk in flagged_tables
            gb, _, _, calibrated, rows = catalog.resolve(tbl_name)
            sources.append(
                dict(
                    name=tbl_name,
                    gb=gb,
                    gb_scanned=gb if flagged else Decimal(0),
                    bounded=not flagged,
                    calibrated=calibrated,
                    row_count=rows,
                )
            )
        total = sum((s["gb_scanned"] for s in sources), Decimal(0))
        return dict(
            **catalog.quote(uid, warehouse, total, factor),
            sources=sources,
            guarded=bool(guards),
            incremental=incremental,
            full_refresh=full,
            compiled=compiled,
            jinja_fallback=jinja_fallback,
            findings=sorted(findings, key=lambda x: (x["level"], x["rule"], x["line"])),
        )

    _check_snowflake_ddl(raw_statements, add, loc)
    tree = model_tree(text, "snowflake")

    scopes = list(traverse_scope(tree))
    if isinstance(tree, exp.Merge):
        # Scope traversal visits nested queries, but skips direct MERGE inputs.
        # Charge their full reads conservatively, without assuming ON prunes.
        for table in (tree.this, tree.args["using"]):
            if isinstance(table, exp.Table):
                scopes.extend(traverse_scope(exp.select("1").from_(table.copy())))
    for scope in scopes:
        select = scope.expression
        if isinstance(select, (exp.Select, exp.SetOperation)):
            order = select.args.get("order")
            if order and is_derived_sort_scope(select) and not select.args.get("limit"):
                unsorted = select.copy()
                unsorted.set("order", None)
                replacement = unsorted.sql(dialect="snowflake", comments=False)
                if "SCG_" in replacement or len(replacement) > 180 or "\n" in replacement:
                    replacement = (
                        "-- Remove this intermediate ORDER BY and sort the final SELECT if needed."
                    )
                add(
                    "SCG007",
                    loc(order),
                    "Intermediate rows are sorted before the final query.",
                    replacement,
                )
                factor += Decimal("0.25")
        if not isinstance(select, exp.Select):
            continue
        joins = select.args.get("joins", [])
        for join in joins:
            if cartesian(join):
                add(
                    "SCG004",
                    loc(join.this),
                    "Join can multiply every input row.",
                    "JOIN dim d ON f.id = d.id",
                )
                factor *= 4
        if joins and select.args.get("distinct"):
            add(
                "SCG005",
                loc(select),
                "DISTINCT can hide repeated join keys.",
                "QUALIFY ROW_NUMBER() OVER (PARTITION BY id ORDER BY updated_at DESC) = 1",
            )
            factor += Decimal("0.5")
        where = select.args.get("where")
        single = sum(1 for n, _ in scope.selected_sources.values() if not table_valued(n)) == 1
        for alias, (relation, source) in scope.selected_sources.items():
            if not isinstance(source, exp.Table):
                continue
            name = refs.get(source.name, ".".join(part.name for part in source.parts))
            if name is None:
                name = node.get("relation_name")
                require(name, "missing target relation")
            gb, reduced, keys, calibrated, rows = catalog.resolve(name)

            def matches(test):
                return bounded(test, alias, keys, single)

            pruned = bool(where and matches(where.this))
            scanned = gb
            if pruned and reduced < gb:
                days = catalog.lookup(catalog.lookbacks, key(name))
                if days is not None and filtered_window(where.this, matches, days=days) is not None:
                    scanned = reduced
            sources.append(
                dict(
                    name=name,
                    gb=gb,
                    gb_scanned=scanned,
                    bounded=pruned,
                    calibrated=calibrated,
                    row_count=rows,
                    **({"filter_hint_ignored": True} if pruned and reduced < scanned else {}),
                )
            )
            if gb >= LARGE:
                column = next(iter(sorted(keys)), "event_date").lower()
                if not re.fullmatch(r"[a-z_]\w*", column):
                    column = "event_date"
                if not pruned:
                    add(
                        "SCG003",
                        loc(source),
                        f"{name} has no recognized pruning predicate.",
                        f"WHERE {column} >= DATEADD(day, -1, CURRENT_DATE())",
                    )
                if any(is_unbounded_star(x, alias) for x in select.expressions):
                    add(
                        "SCG008",
                        loc(select),
                        f"All columns requested from {name}.",
                        f"SELECT id, {column} FROM {name}",
                    )
    if include_correctness:
        _check_correctness(scopes, add, loc)
    total = sum((s["gb_scanned"] for s in sources), Decimal(0))
    largest = max((s["gb"] for s in sources), default=0)
    target = node.get("relation_name") or node.get("alias") or node.get("name")
    if target:
        try:
            largest = max(largest, catalog.table(target)[0])
        except ValueError:
            pass
    if previous:
        largest = max([largest] + [s["gb"] for s in previous["sources"]])
    if largest >= LARGE:
        if full:
            add("SCG001", 1, "A large model forces a rebuild.", "{{ config(full_refresh=false) }}")
        if previous and previous["incremental"] and not incremental:
            add(
                "SCG009",
                1,
                "An incremental model is now rebuilt.",
                "{{ config(materialized='incremental') }}",
            )
        elif incremental and previous and previous["guarded"] and not guards and not full:
            add(
                "SCG002",
                1,
                "The base model limited incremental reads.",
                "{% if is_incremental() %} WHERE event_date >= DATEADD(day, -1, CURRENT_DATE()) {% endif %}",
            )
    if (
        total <= SMALL
        and SIZES.index(size) >= SIZES.index("XL")
        and (cfg.get("snowflake_warehouse") or cfg.get("warehouse"))
    ):
        smaller = next((w for w in catalog.warehouses if catalog.warehouse(w)[0] == "XS"), "XS")
        add(
            "SCG006",
            1,
            f"{size} assigned to a small read.",
            "{{ config(snowflake_warehouse='" + smaller + "') }}",
        )
    return dict(
        **catalog.quote(uid, warehouse, total, factor),
        sources=sources,
        guarded=bool(guards),
        incremental=incremental,
        full_refresh=full,
        compiled=compiled,
        jinja_fallback=jinja_fallback,
        findings=sorted(findings, key=lambda x: (x["level"], x["rule"], x["line"])),
    )
