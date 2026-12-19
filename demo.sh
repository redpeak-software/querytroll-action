#!/usr/bin/env bash
set -euo pipefail
umask 077
cd "$(dirname "$0")"
reports=$(mktemp -d "${TMPDIR:-/tmp}/querytroll-demo.XXXXXXXX")
review() {
  local name=$1 expected=$2 verdict
  shift 2
  verdict=$(python3 -I -B -S run.py --output "$reports/$name" "$@")
  printf '%s → %s\n' "$name" "$verdict"
  if [[ "$verdict" != "QueryTroll $expected" ]]; then
    printf 'Unexpected sample result. Expected %s.\n' "$expected" >&2
    exit 3
  fi
  printf 'Open %s/%s/index.html\n' "$reports" "$name"
}
snowflake=(--metadata examples/account_usage.json --table-stats examples/table_stats.json)
proposal=("${snowflake[@]}" --manifest examples/manifest.json --project examples \
  --base-manifest examples/base-manifest.json --diff examples/pr.diff \
  --label 'Synthetic Snowflake proposal')
review proposed WARN "${proposal[@]}"
review baseline PASS "${snowflake[@]}" --manifest examples/base-manifest.json --label 'Synthetic Snowflake baseline'
bq=examples/bigquery-demo
review bigquery WARN --engine bigquery --manifest "$bq/manifest.json" \
  --base-manifest "$bq/base-manifest.json" --metadata "$bq/metadata.json" \
  --table-stats "$bq/table_stats.json" --label "Synthetic BigQuery proposal"
