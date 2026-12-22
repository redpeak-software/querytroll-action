"""Local artifacts, all derived from one evaluation."""

import json
import re
from decimal import Decimal
from html import escape
from pathlib import Path
from urllib.parse import quote

from .sql import ALL_RULES, RULES
from .bigquery import RULES as BQ_RULES


def engine_rules(report):
    if report["engine"] == "bigquery":
        return BQ_RULES
    return ALL_RULES if report.get("correctness_enabled") else RULES


ROOT = Path(__file__).parent


def dumps(obj):
    def encode(x):
        if isinstance(x, Decimal):
            return float(x)
        raise TypeError(type(x).__name__)

    return json.dumps(obj, default=encode, allow_nan=False, indent=2)


def sarif(report):
    visible = {f["rule"] for m in report["models"] for f in m["head"]["findings"]}
    rules = [
        dict(
            id=code,
            shortDescription=dict(text=name),
            help=dict(text=hint),
            defaultConfiguration=dict(
                level="error" if level == "BLOCK" and report["mode"] == "enforce" else "warning"
            ),
        )
        for code, (level, name, hint) in engine_rules(report).items()
        if report["plan"] != "free" or code in visible
    ]
    results = []
    for model in report["models"]:
        head = model["head"]
        for f in head["findings"]:
            message = f"{f['title']}. {f['detail']} {f['hint']} Model projection ${head['monthly_usd']:,.2f}/mo."
            results.append(
                dict(
                    ruleId=f["rule"],
                    message=dict(text=message),
                    level="error" if f["level"] == "BLOCK" else "warning",
                    locations=[
                        dict(
                            physicalLocation=dict(
                                artifactLocation=dict(uri=quote(model["path"])),
                                region=dict(startLine=f["line"]),
                            )
                        )
                    ],
                )
            )
    return {
        "version": "2.1.0",
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "runs": [
            dict(
                tool=dict(
                    driver=dict(
                        name="QueryTroll",
                        informationUri="https://querytroll.com",
                        semanticVersion="1.1.0",
                        rules=rules,
                    )
                ),
                results=results,
            )
        ],
    }


def delta(value):
    if value is None:
        return "No baseline"
    return ("+" if value > 0 else "-" if value < 0 else "") + f"${abs(value):,.2f}/mo"


def cap_amount(value):
    """Keep fractional-cent limits visible without expanding tiny exponents."""
    if value and value.adjusted() < -10:
        return f"${value:E}"
    whole, _, fraction = format(value or Decimal(0), ",f").partition(".")
    return f"${whole}.{fraction.rstrip('0').ljust(2, '0')}"


def notices(r):
    plan = r["plan"].title() + " · " + r["mode"].title()
    if r["simulated"]:
        plan += " · Local simulation"
    if r["plan"] == "free":
        plan += " · Top 3 findings · No merge block"
    yield plan
    if r.get("license_warning"):
        yield r["license_warning"]
    for note in (r["calibration"], r["note"]):
        if note:
            yield note
    if any(s.get("filter_hint_ignored") for m in r["models"] for s in m["head"]["sources"]):
        yield "Full table size used where the filter cannot establish a narrow scan"
    if r["totals"].get("partial"):
        yield "Partial estimate · add missing incremental destination sizes to verify the total"
    elif any(m["base"] and m["base"].get("target_unknown") for m in r["models"]):
        yield "Incomplete baseline · add missing incremental destination sizes to compare costs"
    if any(h.get("jinja_fallback") for m in r["models"] for h in (m["head"], m["base"]) if h):
        yield "Advisory · Standard dbt Jinja macros approximated statically (run dbt compile for exact SQL)"
    if r["budgets"] and r["models"]:
        count = len(r["models"])
        yield (f"Cap covers {count} selected model{'s' if count != 1 else ''} at proposed costs. "
               "It applies to the combined estimate, regardless of individual rule results.")
    for key, budget in r["budgets"].items():
        period = "Monthly" if key == "monthly_usd" else "Per-run"
        state = {True: "exceeded", False: "within limit", None: "unverified"}[budget["exceeded"]]
        if not r["models"]:
            state = "No models selected · no warehouse spend assessed"
        label = f"{period} cap {cap_amount(budget['limit'])} · {state}"
        projected = budget["projected"]
        if budget["exceeded"] is not None and projected != r["totals"][key]:
            # Show more digits if a six-place illustration would obscure a breach.
            shown = round(projected, 6)
            if (shown > budget["limit"]) != (projected > budget["limit"]):
                shown = projected
            label += f" · checked before rounding (about {cap_amount(shown)})"
        yield label


def comment(r):
    """Emit GitHub Markdown and its local preview in lockstep."""
    md, html = [], []

    def add(source, rendered):
        md.append(source)
        html.append(rendered)

    status = r["status"]
    totals = r["totals"]
    impact = f"${totals['usd_per_run']:,.2f}/run · ${totals['monthly_usd']:,.2f}/mo"
    if totals.get("partial"):
        impact = "Known reads · " + impact
    change = delta(totals["monthly_delta"])
    if totals["monthly_delta"] is None and any(m["base"] for m in r["models"]):
        change = "Comparison unavailable"
    add(
        f"### QueryTroll · `{status}`",
        f'<h3>QueryTroll <span class="badge {status}">{status}</span></h3>',
    )
    add(
        f"**{impact}**  \nChange vs. base `{change}`",
        f'<strong class="impact">{impact}</strong><p>Change vs. base <code>{change}</code></p>',
    )
    for text in notices(r):
        add("**" + text + "**", f'<p class="note"><strong>{escape(text)}</strong></p>')
    if not r["models"]:
        add("No SQL model changes detected.", '<p class="empty">No SQL model changes detected.</p>')
    elif r["plan"] == "free" and not r.get("omitted_note"):
        clean = sum(m["status"] == "PASS" for m in r["models"])
        if clean:
            text = f"No matching findings in {clean} reviewed model{'s' if clean != 1 else ''}."
            add(text, f'<p class="note">{text}</p>')
    for number, m in enumerate(r["models"], 1):
        if r["plan"] == "free" and not m["head"]["findings"]:
            continue
        head = m["head"]
        findings = head["findings"]
        # Public comments use the private report's row order. Never copy
        # input paths, diffs, SQL fragments or source-derived fixes here.
        name = f"Model {number}"
        level = m["status"]
        price = f"${head['monthly_usd']:,.2f}/mo"
        add(
            f"**{level}** `{name}` · {price}",
            f'<div class="entry"><b class="{level}">{level}</b> <code>{escape(name)}</code> · {price}</div>',
        )
        if findings:
            first = findings[0]
            title = f"{first['rule']} L{first['line']} · {first['title']}"
            add(
                f"{title}  \nFix → {first['hint']}",
                f'<div>{escape(title)}</div><div class="fix">Fix → {escape(first["hint"])}</div>',
            )
        body, rendered = [], []
        if m.get("budget_note"):
            body.append(m["budget_note"])
            rendered.append(f"<p>{escape(m['budget_note'])}</p>")
        if m["base"] and m["monthly_delta"] is not None:
            baseline = m["base"]
            comparison = (
                (
                    f"{baseline['size']} → {head['size']} · "
                    if r["engine"] == "snowflake"
                    else f"{baseline['billed_bytes']:,} → {head['billed_bytes']:,} billed bytes · "
                )
                + f"${baseline['monthly_usd']:,.2f} → ${head['monthly_usd']:,.2f}/mo · "
                f"{delta(m['monthly_delta'])}"
            )
            body.append(comparison)
            rendered.append(f"<p>{comparison}</p>")
        for f in findings[1:]:
            title = f"{f['rule']} L{f['line']} · {f['title']}"
            body.append(f"**{f['level']}** {title}  \nFix → {f['hint']}")
            rendered.append(f"<p><b>{f['level']}</b> {escape(title)}</p><p>Fix → {escape(f['hint'])}</p>")
        if body:
            summary = "<details><summary>View details</summary>"
            add(
                summary + "\n\n" + "\n\n".join(body) + "\n\n</details>",
                summary + "".join(rendered) + "</details>",
            )
    if r.get("omitted_note"):
        add("_" + r["omitted_note"] + "_", f'<p class="note">{escape(r["omitted_note"])}</p>')
    if r["plan"] != "free":
        summary = f"<details><summary>All {len(engine_rules(r))} rules · active findings</summary>"
        counts = [f["rule"] for m in r["models"] for f in m["head"]["findings"]]
        lines = [
            f"{code} · {name} · {counts.count(code)}"
            for code, (_, name, _) in engine_rules(r).items()
        ]
        add(
            summary + "\n\n- " + "\n- ".join(lines) + "\n\n</details>",
            summary + "<ul>" + "".join(f"<li>{escape(x)}</li>" for x in lines) + "</ul></details>",
        )
    if r["engine"] == "bigquery":
        note = f"BigQuery on-demand · {totals['billed_bytes']:,} billed bytes/run · ${r['usd_per_tib']:.2f}/TiB · {r['days_per_month']} days"
    else:
        note = f"Projected compute · ${r['usd_per_credit']:.2f}/credit · {r['days_per_month']} days"
    add("_" + note + "_", f'<p class="note">{note}</p>')
    if r["plan"] == "free":
        add(
            "Reviewed locally by QueryTroll v1.1.0 · Zero warehouse credentials · "
            "[Unlock CI merge-blocking budgets & custom table_stats.json calibration ($199/mo or $1,990/yr)](https://querytroll.com/pricing)",
            '<p class="note">Reviewed locally by QueryTroll v1.1.0 · Zero warehouse credentials · '
            '<a href="https://querytroll.com/pricing">Founding Team ($199/mo or $1,990/yr)</a></p>',
        )
    else:
        add(
            "Reviewed locally by QueryTroll v1.1.0 · Zero warehouse credentials",
            '<p class="note">Reviewed locally by QueryTroll v1.1.0 · Zero warehouse credentials</p>',
        )
    return "\n\n".join(md) + "\n", "".join(html)


def artifacts(r, label, *, demo=False):
    md, rendered = comment(r)
    payload = dumps(r)
    template = (ROOT / "preview.html").read_text("utf-8")
    if not r["models"]:
        headline = "No models selected"
    elif r["totals"].get("partial"):
        headline = "Known reads only · <span>estimate incomplete</span>"
    elif demo:
        headline = "Sample pull request <span>Projected monthly cost</span>"
    else:
        headline = "Estimated cost of the <span>selected models</span>"
    mapping = {
        "HEADLINE": headline,
        "REPORT": payload.replace("<", r"\u003c").replace(">", r"\u003e").replace("&", r"\u0026"),
        "COMMENT": rendered,
        "MARKDOWN": escape(md),
        "LABEL": escape(label),
        "NOTICES": " · ".join(escape(x) for x in list(notices(r))[1:] if x != r["calibration"]),
    }
    page = re.sub(r"@@(\w+)@@", lambda match: mapping[match[1]], template)
    files = {
        "report.json": payload + "\n",
        "report.sarif": dumps(sarif(r)) + "\n",
        "comment.md": md,
        "index.html": page,
    }
    if r["plan"] != "free":
        files["exception-audit.json"] = dumps(r["audit"]) + "\n"
        rows = ["repository,projected_monthly_usd,monthly_delta_usd,estimated_monthly_savings_usd"]
        for repo, totals in r["repositories"].items():
            spend = "" if totals.get("partial") else totals["monthly_usd"]
            change = totals["monthly_delta"]
            savings = "" if change is None else max(0, -change)
            rows.append(f"{repo},{spend},{'' if change is None else change},{savings}")
        files["cfo-savings.csv"] = "\n".join(rows) + "\n"
    return files
