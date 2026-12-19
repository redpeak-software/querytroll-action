import re
from collections import Counter
from copy import copy
from decimal import Decimal, ROUND_HALF_UP
from difflib import unified_diff

from .bigquery import BigQueryCatalog, TIB
from .cost import Catalog, money
from .inputs import raw, read_json, select, require
from .policy import configure, decide
from .sql import analyze


def billable_units(head):
    if "billed_bytes" in head:
        return head["billed_bytes"]
    return head["seconds"] * head["credits_per_hour"]


def review_sql(uid, node, sql, manifest, catalog, previous=None, *, include_correctness):
    def evaluate(query):
        return analyze(uid, node, query, manifest, catalog, previous,
                       include_correctness=include_correctness)

    result = evaluate(sql)
    compiled = node.get("compiled_code") or node.get("compiled_sql")
    if (not compiled or result["compiled"]
            or sql.strip() != (raw(node) or "").strip() or sql.strip() == compiled.strip()):
        return result
    # Even a query with no unsupported macros can be rewritten during
    # compilation. Do not let a stale artifact erase risk in the source.
    built = evaluate(compiled)
    original = Counter(item["rule"] for item in result["findings"])
    require(original <= Counter(item["rule"] for item in built["findings"])
            and billable_units(built) >= billable_units(result)
            and (not result.get("target_unknown") or built.get("target_unknown")),
            "conflicting raw and compiled SQL; rebuild the manifest")
    built["compiled"] = True
    for item in built["findings"]:
        item["line"] = 1
    return built


def review(args, catalog, repo, manifest):
    prior = read_json(args.base_manifest) if args.base_manifest else None
    models = []
    include_correctness = bool(getattr(args, "correctness", False))
    for uid, path, node, sql, base_node, before in select(args, manifest, prior):
        base = None
        if before:
            # Preserve manifest inheritance when only a patch is available.
            fallback = dict(
                node,
                config=node.get("config", {}),
                raw_code=before,
                compiled_code=None,
                compiled_sql=None,
            )
            base = review_sql(
                uid,
                base_node or fallback,
                before,
                prior or manifest,
                catalog,
                include_correctness=include_correctness,
            )
        head = review_sql(
            uid,
            node,
            sql,
            manifest,
            catalog,
            base,
            include_correctness=include_correctness,
        )
        diff = (
            "\n".join(
                unified_diff(
                    (before or "").splitlines(),
                    sql.splitlines(),
                    "a/" + path,
                    "b/" + path,
                    lineterm="",
                )
            )
            if before is not None
            else None
        )
        removed = [
            line[1:].strip() for line in (diff or "").splitlines()[2:] if line.startswith("-")
        ]
        for issue in head["findings"]:
            if issue["rule"] == "SCG004":
                joins = [
                    line for line in removed if "JOIN " in line.upper() and " ON " in line.upper()
                ]
                if len(joins) == 1:
                    issue["fix"] = joins[0]
            if issue["rule"] == "SCG002":
                filters = [line for line in removed if line.upper().startswith(("WHERE ", "AND "))]
                if len(filters) == 1:
                    issue["fix"] = "{% if is_incremental() %} " + filters[0] + " {% endif %}"
        # Two comparable reads are required for a savings claim. A missing
        # destination in the base alone does not invalidate the head cap.
        delta = None
        if before is not None and not any(h.get("target_unknown") for h in (head, base) if h):
            delta = head["monthly_usd"] - (base["monthly_usd"] if base else 0)
        models.append(
            dict(
                id=uid,
                name=node["name"],
                path=path if repo == "main" else repo + "/" + path,
                repo=repo,
                monthly_delta=delta,
                diff=diff,
                base=base,
                head=head,
            )
        )
    return models


def evaluate(args):
    configure(args)
    metadata = read_json(args.metadata)
    manifest = read_json(args.manifest)
    engine = (
        args.engine
        or manifest.get("metadata", {}).get("adapter_type")
        or metadata.get("engine")
        or "snowflake"
    ).lower()
    require(engine in ("snowflake", "bigquery"), "unsupported adapter")
    if engine == "bigquery":
        capped = args.monthly_budget is not None or args.per_run_budget is not None
        catalog = BigQueryCatalog(metadata, args.table_stats, capped=capped)
    else:
        catalog = Catalog(metadata, args.table_stats)
    models = review(args, catalog, "main", manifest)
    repos = {"main"}
    for repo, head, base in args.repo:
        require(
            repo not in repos and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", repo),
            "invalid or duplicate repository",
        )
        repos.add(repo)
        extra = copy(args)
        extra.manifest, extra.base_manifest = head, None if base == "-" else base
        extra.project, extra.diff, extra.changed = None, None, []
        other = read_json(head)
        require(
            args.engine or other.get("metadata", {}).get("adapter_type", engine) == engine,
            "use one engine per review",
        )
        models.extend(review(extra, catalog, repo, other))

    totals, projected = aggregate(models, catalog)
    by_repo = {}
    if args.plan != "free":
        for repo in sorted(repos):
            selected = [m for m in models if m["repo"] == repo]
            by_repo[repo] = summarize(selected, catalog)
    sources = [s for m in models for h in (m["head"], m["base"]) if h for s in h["sources"]]
    matched = sum(s["calibrated"] for s in sources)
    calibration = ""
    if matched:
        calibration = "Calibrated from local table_stats.json"
        if matched < len(sources):
            calibration += " · partial coverage"
    elif args.table_stats:
        calibration = "No matching table sizes · using local metadata"
    if engine == "snowflake" and models:
        # A per-model floor is a scenario assumption. Even an unchanged
        # estimate can mask more work when several models share a resume.
        floors = {int(h["minimum_seconds"]) for m in models for h in (m["head"], m["base"]) if h}
        if floors:
            label = str(min(floors)) if len(floors) == 1 else f"{min(floors)}–{max(floors)}"
            caution = ("Assumes a warm warehouse."
                       if floors == {1} else
                       "Check shared warehouse resumes for hidden increases.")
            floor_note = f"{label}s minimum per model. {caution}"
            calibration = " · ".join(part for part in (calibration, floor_note) if part)
    result = dict(
        schema_version=2,
        **decide(args, models, totals, projected),
        calibration=calibration,
        repositories=by_repo,
        engine=engine,
        **{("usd_per_tib" if engine == "bigquery" else "usd_per_credit"): catalog.rate},
        days_per_month=catalog.days,
        totals=totals,
        models=models,
    )
    if engine == "snowflake" and getattr(args, "correctness", False):
        result["correctness_enabled"] = True
    return result


def aggregate(models, catalog):
    """Sum physical units first. Keep cap comparisons independent of display cents."""
    bigquery = catalog.engine == "bigquery"
    divisor = TIB if bigquery else 3600

    def monthly(which):
        return sum(
            billable_units(m[which]) * m[which]["runs_per_day"] for m in models if m[which]
        ) * catalog.days

    run_units = sum(billable_units(m["head"]) for m in models)
    month_units = monthly("head")
    projected = dict(
        usd_per_run=run_units * catalog.rate / divisor,
        monthly_usd=month_units * catalog.rate / divisor,
    )
    totals = dict(gb_scanned=sum(m["head"]["gb_scanned"] for m in models))
    if bigquery:
        totals["billed_bytes"] = run_units
        if any(m["head"].get("target_unknown") for m in models):
            totals["partial"] = True
    for key, units, credits in (
        ("usd_per_run", run_units, "credits_per_run"),
        ("monthly_usd", month_units, "monthly_credits"),
    ):
        if not bigquery:
            totals[credits] = (Decimal(units) / divisor).quantize(
                Decimal(".000001"), rounding=ROUND_HALF_UP
            )
        totals[key] = money(projected[key])
    # Displayed delta reconciles to the difference of the two displayed totals.
    totals["monthly_delta"] = (
        totals["monthly_usd"] - money(monthly("base") * catalog.rate / divisor)
        if all(m["monthly_delta"] is not None for m in models)
        else None
    )
    return totals, projected


def summarize(models, catalog):
    return aggregate(models, catalog)[0]
