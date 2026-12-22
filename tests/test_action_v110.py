"""End-to-end verification of QueryTroll Action v1.1.0 rules, false-positive fixes, and artifacts."""

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _run_gate(tmp_path, manifest, metadata, *, engine=None, base_manifest=None):
    tmp_path.mkdir(parents=True, exist_ok=True)
    m_path = tmp_path / "manifest.json"
    meta_path = tmp_path / "metadata.json"
    out_dir = tmp_path / "out"
    m_path.write_text(json.dumps(manifest), encoding="utf-8")
    meta_path.write_text(json.dumps(metadata), encoding="utf-8")
    cmd = [
        sys.executable,
        "-I",
        "-B",
        "-S",
        str(ROOT / "run.py"),
        "--manifest",
        str(m_path),
        "--metadata",
        str(meta_path),
        "--output",
        str(out_dir),
    ]
    if engine:
        cmd.extend(["--engine", engine])
    if base_manifest is not None:
        b_path = tmp_path / "base.json"
        b_path.write_text(json.dumps(base_manifest), encoding="utf-8")
        cmd.extend(["--base-manifest", str(b_path)])
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=30)
    return proc, out_dir


SF_META = {
    "usd_per_credit": 3,
    "runs_per_day": 1,
    "default_warehouse": "M",
    "warehouses": {"M": {"gb_per_second": 2}},
    "tables": {"raw.events": {"gb": 1200, "cluster_keys": ["event_date"]}},
}
BQ_META = {
    "runs_per_day": 1,
    "tables": {
        "prod.raw.events": {"gb": 1200, "partition_field": "event_date"},
    },
}


def _manifest(adapter, sql_code, name="fct_events"):
    return {
        "metadata": {"adapter_type": adapter},
        "nodes": {
            f"model.demo.{name}": {
                "name": name,
                "resource_type": "model",
                "language": "sql",
                "original_file_path": f"models/{name}.sql",
                "raw_code": sql_code,
                "config": {"materialized": "table"},
            }
        },
    }


def test_action_demo_examples_pass():
    proc = subprocess.run(
        ["bash", str(ROOT / "demo.sh")],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    assert "QueryTroll WARN" in proc.stdout
    assert "QueryTroll PASS" in proc.stdout


def test_v110_false_positive_fixes(tmp_path):
    bq_sql = "SELECT * EXCEPT (pii_email) FROM `prod.raw.events` WHERE _PARTITIONDATE >= '2026-01-01'"
    proc, out_dir = _run_gate(tmp_path / "bq_fp", _manifest("bigquery", bq_sql), BQ_META, engine="bigquery")
    assert proc.returncode == 0, proc.stderr
    report = json.loads((out_dir / "report.json").read_text("utf-8"))
    assert report["models"][0]["head"]["findings"] == []

    sf_sql = "SELECT t.* EXCLUDE (raw_payload) FROM raw.events t WHERE t.event_date >= '2026-01-01'"
    proc2, out_dir2 = _run_gate(tmp_path / "sf_fp", _manifest("snowflake", sf_sql), SF_META, engine="snowflake")
    assert proc2.returncode == 0, proc2.stderr
    report2 = json.loads((out_dir2 / "report.json").read_text("utf-8"))
    assert report2["models"][0]["head"]["findings"] == []


def test_v110_snowflake_rebuild_and_bq_unpartitioned(tmp_path):
    sf_ddl = "ALTER TABLE raw.events ALTER COLUMN user_id SET DATA TYPE VARCHAR(256);"
    proc, out_dir = _run_gate(tmp_path / "sf_ddl", _manifest("snowflake", sf_ddl), SF_META, engine="snowflake")
    assert proc.returncode == 0, proc.stderr
    report = json.loads((out_dir / "report.json").read_text("utf-8"))
    assert "QT-SF-REBUILD" in {f["rule"] for f in report["models"][0]["head"]["findings"]}

    sarif = json.loads((out_dir / "report.sarif").read_text("utf-8"))
    assert sarif["version"] == "2.1.0"
    assert sarif["runs"][0]["tool"]["driver"]["semanticVersion"] == "1.1.0"

    comment = (out_dir / "comment.md").read_text("utf-8")
    assert "https://querytroll.com/pricing" in comment

    bq_ddl = (
        "CREATE OR REPLACE TABLE `prod.mart.events` AS "
        "SELECT id FROM `prod.raw.events` WHERE _PARTITIONDATE = '2026-01-01';"
    )
    proc2, out_dir2 = _run_gate(tmp_path / "bq_ddl", _manifest("bigquery", bq_ddl), BQ_META, engine="bigquery")
    assert proc2.returncode == 0, proc2.stderr
    report2 = json.loads((out_dir2 / "report.json").read_text("utf-8"))
    assert "QT-BQ-PART" in {f["rule"] for f in report2["models"][0]["head"]["findings"]}


def test_v110_subquery_order_by_without_limit(tmp_path):
    sf_sql = (
        "SELECT s.id FROM "
        "(SELECT id FROM raw.events WHERE event_date >= '2026-01-01' ORDER BY id DESC) s"
    )
    proc, out_dir = _run_gate(tmp_path / "sf_sub", _manifest("snowflake", sf_sql), SF_META, engine="snowflake")
    assert proc.returncode == 0, proc.stderr
    report = json.loads((out_dir / "report.json").read_text("utf-8"))
    assert "SCG007" in {f["rule"] for f in report["models"][0]["head"]["findings"]}

    bq_sql = (
        "SELECT s.id FROM "
        "(SELECT id FROM `prod.raw.events` WHERE _PARTITIONDATE = '2026-01-01' ORDER BY id DESC) s"
    )
    proc2, out_dir2 = _run_gate(tmp_path / "bq_sub", _manifest("bigquery", bq_sql), BQ_META, engine="bigquery")
    assert proc2.returncode == 0, proc2.stderr
    report2 = json.loads((out_dir2 / "report.json").read_text("utf-8"))
    assert "BQ005" in {f["rule"] for f in report2["models"][0]["head"]["findings"]}
