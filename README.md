# QueryTroll Free

[![GitHub Marketplace](https://img.shields.io/badge/GitHub%20Marketplace-QueryTroll%20SQL%20Cost%20Gate-orange?logo=github)](https://github.com/marketplace/actions/querytroll-sql-cost-gate)
[![PyPI](https://img.shields.io/pypi/v/querytroll?logo=pypi)](https://pypi.org/project/querytroll/)
[![VS Code Marketplace](https://img.shields.io/badge/VS%20Code%20Marketplace-QueryTroll%20SQL%20Cost%20Linter-007ACC?logo=visualstudiocode)](https://marketplace.visualstudio.com/items?itemName=redpeak-software.querytroll-sql-cost-linter)
[![Open VSX](https://img.shields.io/badge/Open%20VSX-QueryTroll%20SQL%20Cost%20Linter-c160ef)](https://open-vsx.org/extension/redpeak-software/querytroll-sql-cost-linter)
[![Indexed on TensorBlock MCP Index](https://mcp-index.tensorblock.co/v1/servers/github-redpeak-software-querytroll-action-33fe24a3/badge.svg)](https://www.tensorblock.co/mcp/servers/github-redpeak-software-querytroll-action-33fe24a3)


See what a dbt change could cost before merging it. Try three local reports with synthetic Snowflake and BigQuery models. QueryTroll reads local files, runs no SQL, and needs no warehouse login, Python packages or API keys.

[![QueryTroll catching a 2,400 GB Snowflake dbt scan in 0.481ms](docs/demo.gif)](https://querytroll.com/pricing)

*Demo shows [`querytroll-go`](https://github.com/redpeak-software/querytroll-go) / Team **enforce** mode (`0.481 ms` scan, `exit 2` `BLOCK` merge block, zero warehouse credentials). This Free GitHub Action runs in **advisory** mode (exits `0` on completed `WARN`/`PASS` reviews; exits `3` on invalid input or missing config); upgrade to Team enforce (`$199/mo` or `$1,990/yr`) at [querytroll.com/pricing](https://querytroll.com/pricing) · [Book a Same-Day Repo Audit (`$499`)](https://redpeaksoftware.com/same-day-audit)*


> **QueryTroll Founding Team is live now (`$199/mo` or `$1,990/yr` via Paddle):** Unlock automated PR merge enforcement, monthly USD budget caps, and org-wide policy baselines at **[querytroll.com/pricing](https://querytroll.com/pricing)** — or grab the **[AppSumo Lifetime Deal (`$99 / $199 / $349` · 99-year offline license)](https://appsumo.com/pl/1Rjm0f9OyG4/)** while live — alongside our free MIT open-source tools ([`querytroll-action`](https://github.com/redpeak-software/querytroll-action), [`querytroll-go`](https://github.com/redpeak-software/querytroll-go), [`querytroll-ml`](https://github.com/redpeak-software/querytroll-ml)).

## What's New in v1.1.0

- **Snowflake Destructive Rebuild Rule (`QT-SF-REBUILD`):** Catches `ALTER TABLE ... ALTER COLUMN ... SET DATA TYPE STRING/TEXT/CHAR/NCHAR/NVARCHAR` alias churn (while allowing metadata-only `VARCHAR` / `VARCHAR(16777216)` widening), `DROP COLUMN` + `ADD COLUMN` churn, and `CREATE OR REPLACE TABLE ... CLUSTER BY` / `ALTER TABLE ... CLUSTER BY` rewrites that trigger `AUTOMATIC_CLUSTERING` credit burn.
- **BigQuery Unpartitioned DDL (`QT-BQ-PART`) & Subquery `ORDER BY` (`SCG007`/`BQ005`):** Catches `CREATE [OR REPLACE] TABLE ... AS SELECT` missing `PARTITION BY` and intermediate `ORDER BY` without `LIMIT` inside both CTEs and derived subqueries.
- **False-Positive Elimination:** Recognizes BigQuery `SELECT * EXCEPT(...)`, Snowflake `SELECT * EXCLUDE(...)`, dbt `is_incremental()` guards, and `_PARTITIONDATE`/`_PARTITIONTIME` filters cleanly.

## Quickstart (`pip` / `uvx` & GitHub Action)

Install the Python CLI and local stdio MCP server from PyPI:

```bash
pip install querytroll
querytroll --help
```

Or run directly with `uvx` without installing globally:

```bash
uvx querytroll --help
uvx --from querytroll querytroll-mcp
```

Or add the [QueryTroll SQL Cost Gate](https://github.com/marketplace/actions/querytroll-sql-cost-gate) GitHub Action to your pull-request workflow.

**Zero-prep Quickstart (runs on any fresh checkout, exits `0`):** omit `manifest` and `metadata` to run the bundled synthetic Snowflake dbt sample immediately (set `engine: bigquery` to try the BigQuery sample):

```yaml
- name: QueryTroll SQL Cost Gate (zero-prep sample)
  uses: redpeak-software/querytroll-action@v1
  with:
    mode: advisory
```

**Your own dbt project:** point `manifest` at your `dbt parse`/`dbt compile` output and `metadata` at your local table-size JSON. Optional files (`base-manifest`, `table-stats`, `diff`) are skipped with a warning if not yet present on a fresh checkout instead of failing the job:

```yaml
- name: QueryTroll SQL Cost Gate
  uses: redpeak-software/querytroll-action@v1
  with:
    mode: advisory
    manifest: target/manifest.json
    metadata: metadata/account_usage.json
    base-manifest: base/manifest.json
    table-stats: metadata/table_stats.json
```

## Run the sample

Use Linux with Bash, Python 3.10 or newer, unzip and sha256sum. Put querytroll-free.zip and SHA256SUMS.txt together in an empty folder. Check the digest against an independently trusted copy before running the code. Open a terminal there and run this block.

```bash
(
  set -eu
  sha256sum --check SHA256SUMS.txt
  mkdir .ci
  unzip -q querytroll-free.zip -d .ci
  cd .ci/querytroll
  bash demo.sh
)
```

Already extracted? Open the querytroll folder in a terminal and run `bash demo.sh`. Each run prints fresh local paths. Open each index.html in a browser.

| Report | Expected | What to check |
| --- | --- | --- |
| proposed | WARN | Select fct_events. Losing the incremental filter adds a projected $5,040 per month for this model. The full proposal adds $6,616.80. |
| baseline | PASS | Four original Snowflake models. No matching findings in the sample. |
| bigquery | WARN | Select events_rollup. The partition filter is missing and a cross join appears. The projected change is $4,483.62 per month. |

Each result is an estimate from synthetic sizes, schedules and rates. The report shows at most three findings across all selected models. Check Models reviewed before relying on a result. PASS can mean zero selected models. WARN and PASS both exit 0. Invalid input or a missing parser exits 3 without a verdict. Delete the printed report folders after use.

## GitHub Action on the bundled sample

In any Linux workflow job with Python 3.10+ available as `python3`, call the published Action directly with read-only permissions and zero warehouse credentials. Omitting `manifest` and `metadata` runs the bundled synthetic Snowflake PR sample out of the box:

```yaml
- name: Review synthetic dbt changes
  uses: redpeak-software/querytroll-action@v1
  with:
    mode: advisory
```

Expect `QueryTroll WARN` with exit code `0`. The Action writes private files to `$RUNNER_TEMP/querytroll`. It does not publish comments or artifacts. This Free build runs in `advisory` mode only and cannot block merges (upgrade to Team enforce at [querytroll.com/pricing](https://querytroll.com/pricing)). Existing workflows can keep the legacy `fail-on` input; Free ignores it, even when set to `WARN`. Use a new output folder for each run and discard outputs on an error.

## Try a trusted dbt project

Run `python3 -I -B -S run.py --help` inside querytroll. Replace the two sample manifests and metadata with current, trusted artifacts for one repository. Include matching compiled SQL for macro changes, complete table sizes and equivalent baseline information. The scripts folder has optional read-only inventory queries. Running queries yourself in a warehouse may incur costs. Check your own billing history and workload assumptions before drawing conclusions.

Keep the Action and its workflow outside any proposed code. Hosted runners process files in the cloud. Use an isolated customer-controlled runner for private inputs. Reports may contain SQL, literals, cost estimates and paths. Review any summary before sharing. Keep the full reports private.

## Hosted API / Paid MCP Tool (Pay-Per-Audit)

Need to run SQL cost audits over HTTP or from an MCP-enabled agent without managing local runners?

- **[Snowflake SQL Cost Auditor on Apify Store](https://apify.com/redpeaksoftware/redpeak-sql-cost-auditor)** — `$0.05/audit` pay-per-audit hosted API and MCP tool (no monthly subscription).

## Related Tools, Companion Runtimes & Benchmarks

- **Go Fast-CLI (`14,054` SQL models/sec static binary):** [`redpeak-software/querytroll-go`](https://github.com/redpeak-software/querytroll-go) ([`v1.1.0` release](https://github.com/redpeak-software/querytroll-go/releases/tag/v1.1.0)) — zero-dependency Go binary with SARIF 2.1.0 output for massive dbt monorepos
- **ML Cost Predictor (`CatBoost` P50/P90 + SHAP):** `pip install querytroll-ml` ([PyPI](https://pypi.org/project/querytroll-ml/) · [`redpeak-software/querytroll-ml`](https://github.com/redpeak-software/querytroll-ml)) — offline CatBoost + SQLGlot PR cost predictor with SHAP cost-driver attribution
- **IDE Extensions (VS Code / Cursor / Windsurf):** [VS Code Marketplace (`redpeak-software.querytroll-sql-cost-linter`)](https://marketplace.visualstudio.com/items?itemName=redpeak-software.querytroll-sql-cost-linter) · [Open VSX](https://open-vsx.org/extension/redpeak-software/querytroll-sql-cost-linter)
- **DEV.to 30-Repo Benchmark Post:** [We Scanned 30 Public dbt Repos With an Offline SQL Cost Linter — Here Is What Actually Broke](https://dev.to/redpeaksoftware/we-scanned-30-public-dbt-repos-with-an-offline-sql-cost-linter-here-is-what-actually-broke-1oc9)
- **Official MCP Registry:** [`io.github.redpeak-software/querytroll-action`](https://registry.modelcontextprotocol.io/v0.1/servers/io.github.redpeak-software%2Fquerytroll-action/versions/latest)
- **GitHub Marketplace Action:** [QueryTroll SQL Cost Gate](https://github.com/marketplace/actions/querytroll-sql-cost-gate) (`uses: redpeak-software/querytroll-action@v1`)
- **Free Zero-Upload Browser Linter:** [querytroll.com/sql-cost-linter](https://querytroll.com/sql-cost-linter)
- **20-File Benchmark Suite:** [redpeak-software/sql-cost-antipatterns](https://github.com/redpeak-software/sql-cost-antipatterns)
- **Agent Skills CLI:** `npx skills add redpeak-software/skills` (Claude Code, Codex, Cursor, Windsurf, OpenCode)
- **Python CLI & MCP Server (PyPI):** `pip install querytroll` ([pypi.org/project/querytroll](https://pypi.org/project/querytroll/))
- **Paid Offline Developer & Ops Tools (itch.io):** [redpeaksoftware.itch.io](https://redpeaksoftware.itch.io/) (`$15–$39` instant download)
- **More Tools:** [Red Peak Software](https://redpeaksoftware.com/)

## License, Non-Affiliation & AS-IS Disclaimer

The package includes the [QueryTroll MIT license](LICENSE) (© 2026 Red Peak Software LLC, Wyoming, USA) and [SQLGlot MIT license](vendor/LICENSE). SQLGlot 28.10.1 loads from its bundled wheel after a digest check.

**Independent Publisher & Non-Affiliation:** QueryTroll is independent software published by Red Peak Software LLC and is not affiliated with, endorsed by, or sponsored by GitHub, Inc., Microsoft Corporation (Visual Studio Marketplace), dbt Labs, Inc., Snowflake Inc., Google LLC (Google Cloud / BigQuery), or Apify Technologies s.r.o.

**AS-IS Notice:** Diagnostics and cost projections are deterministic static estimates provided **AS IS** without warranty of any kind and do not guarantee warehouse billing outcomes. Support: `support@querytroll.com`.
