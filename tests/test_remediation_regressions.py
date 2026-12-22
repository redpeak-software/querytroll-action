"""Regression tests for QueryTroll Action P1/P2 audit remediations."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

SF_META = {
    "usd_per_credit": 3,
    "runs_per_day": 1,
    "default_warehouse": "M",
    "warehouses": {"M": {"gb_per_second": 2}},
    "tables": {
        "raw.events": {"gb": 1200, "cluster_keys": ["event_date"]},
        "raw.small_dim": {"gb": 50},
    },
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


def _extract_action_script():
    text = (ROOT / "action.yml").read_text("utf-8")
    match = re.search(r"(?ms)^      run: \|\n((?:        .*\n?)+)", text)
    assert match, "Could not extract composite step bash script from action.yml"
    return "\n".join(line[8:] if line.startswith("        ") else line for line in match.group(1).splitlines()) + "\n"


def _run_action_step(tmp_path, extra_env):
    tmp_path.mkdir(parents=True, exist_ok=True)
    gh_out = tmp_path / "github_output.txt"
    gh_out.write_text("", encoding="utf-8")
    runner_temp = tmp_path / "runner_temp"
    runner_temp.mkdir(parents=True, exist_ok=True)
    env = {
        "PATH": os.environ["PATH"],
        "GITHUB_ACTION_PATH": str(ROOT),
        "GITHUB_OUTPUT": str(gh_out),
        "RUNNER_TEMP": str(runner_temp),
        "QT_ENGINE": "",
        "HEAD_PATH": "",
        "META_PATH": "",
        "BASE_PATH": "",
        "DIFF_PATH": "",
        "PROJECT_PATH": "",
        "REPORT_DIR": "",
        "QT_TABLE_STATS": "",
        "QT_MODE": "advisory",
    }
    env.update(extra_env)
    script = _extract_action_script()
    proc = subprocess.run(
        ["bash", "-c", script],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    outputs = {}
    for line in gh_out.read_text("utf-8").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            outputs[k] = v
    return proc, outputs


# ---------------------------------------------------------------------------
# P1 #8: QT-SF-REBUILD must NOT self-trigger on metadata-only VARCHAR widening
# ---------------------------------------------------------------------------


def test_p1_8_sf_varchar_widening_does_not_trigger_rebuild(tmp_path):
    safe_ddls = [
        ("max_varchar", "ALTER TABLE raw.events ALTER COLUMN user_id SET DATA TYPE VARCHAR(16777216);"),
        ("bare_varchar", "ALTER TABLE raw.events ALTER COLUMN user_id SET DATA TYPE VARCHAR;"),
        ("sized_varchar", "ALTER TABLE raw.events ALTER COLUMN user_id SET DATA TYPE VARCHAR(256);"),
    ]
    for label, ddl in safe_ddls:
        proc, out_dir = _run_gate(tmp_path / label, _manifest("snowflake", ddl), SF_META, engine="snowflake")
        assert proc.returncode == 0, proc.stderr
        report = json.loads((out_dir / "report.json").read_text("utf-8"))
        rules = [f["rule"] for f in report["models"][0]["head"]["findings"]]
        assert "QT-SF-REBUILD" not in rules, f"False positive on {label}: {ddl}"
        assert report["models"][0]["head"]["gb_scanned"] == 0.0


def test_p1_8_sf_noncanonical_text_drop_add_and_cluster_still_trigger(tmp_path):
    risky_ddls = [
        ("string_alias", "ALTER TABLE raw.events ALTER COLUMN user_id SET DATA TYPE STRING;"),
        ("text_alias", "ALTER TABLE raw.events ALTER COLUMN user_id SET DATA TYPE TEXT;"),
        ("nvarchar_alias", "ALTER TABLE raw.events ALTER COLUMN user_id SET DATA TYPE NVARCHAR(100);"),
        ("char_alias", "ALTER TABLE raw.events ALTER COLUMN user_id SET DATA TYPE CHAR(10);"),
        (
            "drop_add",
            "ALTER TABLE raw.events DROP COLUMN user_id; ALTER TABLE raw.events ADD COLUMN user_id VARCHAR;",
        ),
        ("cluster_by", "ALTER TABLE raw.events CLUSTER BY (event_date);"),
    ]
    for label, ddl in risky_ddls:
        proc, out_dir = _run_gate(tmp_path / label, _manifest("snowflake", ddl), SF_META, engine="snowflake")
        assert proc.returncode == 0, proc.stderr
        report = json.loads((out_dir / "report.json").read_text("utf-8"))
        rules = {f["rule"] for f in report["models"][0]["head"]["findings"]}
        assert "QT-SF-REBUILD" in rules, f"Expected QT-SF-REBUILD on {label}: {ddl}"
        assert report["models"][0]["head"]["gb_scanned"] == 1200.0


# ---------------------------------------------------------------------------
# P1 #9: Free-tier upsell hidden-exposure calculation
# ---------------------------------------------------------------------------


def test_p1_9_free_tier_omitted_exposure_counts_only_hidden_incremental_models(tmp_path):
    out_dir = tmp_path / "proposed"
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-S",
            str(ROOT / "run.py"),
            "--metadata",
            str(ROOT / "examples/account_usage.json"),
            "--table-stats",
            str(ROOT / "examples/table_stats.json"),
            "--manifest",
            str(ROOT / "examples/manifest.json"),
            "--project",
            str(ROOT / "examples"),
            "--base-manifest",
            str(ROOT / "examples/base-manifest.json"),
            "--diff",
            str(ROOT / "examples/pr.diff"),
            "--output",
            str(out_dir),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    report = json.loads((out_dir / "report.json").read_text("utf-8"))
    expected = "Showing top 3 findings; 2 additional models (+$612.00/mo) omitted on Free tier"
    assert report.get("omitted_note") == expected
    comment = (out_dir / "comment.md").read_text("utf-8")
    assert expected in comment
    assert "$828.00/mo" not in comment


def test_p1_9_free_tier_omitted_note_excludes_passing_models_without_baseline(tmp_path):
    manifest = {
        "metadata": {"adapter_type": "snowflake"},
        "nodes": {
            f"model.demo.bad_{i}": {
                "name": f"bad_{i}",
                "resource_type": "model",
                "language": "sql",
                "original_file_path": f"models/bad_{i}.sql",
                "raw_code": "SELECT id FROM raw.events",
                "config": {"materialized": "table"},
            }
            for i in range(1, 5)
        },
    }
    manifest["nodes"]["model.demo.clean_pass"] = {
        "name": "clean_pass",
        "resource_type": "model",
        "language": "sql",
        "original_file_path": "models/clean_pass.sql",
        "raw_code": "SELECT id FROM raw.small_dim",
        "config": {"materialized": "table"},
    }
    proc, out_dir = _run_gate(tmp_path / "no_base", manifest, SF_META, engine="snowflake")
    assert proc.returncode == 0, proc.stderr
    report = json.loads((out_dir / "report.json").read_text("utf-8"))
    omitted_note = report.get("omitted_note", "")
    # Only the 1 hidden failing model (bad_4), NOT clean_pass!
    assert "1 additional model (" in omitted_note
    hidden_models = [m for m in report["models"] if m.get("hidden") and not m["head"]["findings"]]
    assert len(hidden_models) == 1
    assert f"(${hidden_models[0]['head']['monthly_usd']:,.2f}/mo)" in omitted_note


# ---------------------------------------------------------------------------
# P1 #11: Action fresh-checkout quickstart + README accuracy
# ---------------------------------------------------------------------------


def test_p1_11_action_zero_prep_fresh_checkout_exits_zero(tmp_path):
    proc_sf, out_sf = _run_action_step(tmp_path / "zero_sf", {})
    assert proc_sf.returncode == 0, proc_sf.stderr
    assert out_sf == {"status": "WARN", "code": "0"}
    assert "QueryTroll WARN" in proc_sf.stdout

    proc_bq, out_bq = _run_action_step(tmp_path / "zero_bq", {"QT_ENGINE": "bigquery"})
    assert proc_bq.returncode == 0, proc_bq.stderr
    assert out_bq == {"status": "WARN", "code": "0"}
    assert "QueryTroll WARN" in proc_bq.stdout


def test_p1_11_action_missing_optional_inputs_degrade_cleanly(tmp_path):
    work = tmp_path / "custom"
    work.mkdir(parents=True, exist_ok=True)
    m_path = work / "manifest.json"
    meta_path = work / "metadata.json"
    m_path.write_text(
        json.dumps(_manifest("snowflake", "SELECT id FROM raw.small_dim")),
        encoding="utf-8",
    )
    meta_path.write_text(json.dumps(SF_META), encoding="utf-8")

    proc, outputs = _run_action_step(
        work,
        {
            "HEAD_PATH": str(m_path),
            "META_PATH": str(meta_path),
            "BASE_PATH": str(work / "does_not_exist_base.json"),
            "QT_TABLE_STATS": str(work / "does_not_exist_stats.json"),
            "DIFF_PATH": str(work / "does_not_exist.diff"),
        },
    )
    assert proc.returncode == 0, proc.stderr
    assert outputs == {"status": "PASS", "code": "0"}
    assert "::warning" in proc.stderr

    # Missing required manifest still fails cleanly with exit 3
    proc_err, out_err = _run_action_step(
        tmp_path / "missing_req",
        {
            "HEAD_PATH": str(work / "missing_manifest.json"),
            "META_PATH": str(meta_path),
        },
    )
    assert proc_err.returncode == 3
    assert out_err == {"status": "ERROR", "code": "3"}


def test_p1_11_readme_has_no_legacy_local_action_and_accurate_gif_caption():
    readme = (ROOT / "README.md").read_text("utf-8")
    assert "uses: ./.ci/querytroll" not in readme
    assert "uses: redpeak-software/querytroll-action@v1" in readme
    assert "querytroll-go" in readme
    assert "advisory" in readme
    assert "https://querytroll.com/pricing" in readme


# ---------------------------------------------------------------------------
# P2 #13: ARRAY(SELECT ... ORDER BY ...) exempt; UNION ALL ... ORDER BY caught
# ---------------------------------------------------------------------------


def test_p2_13_array_subquery_order_by_exempt_in_cte(tmp_path):
    bq_sql = (
        "WITH c AS ("
        "  SELECT ARRAY(SELECT id FROM `prod.raw.events` WHERE _PARTITIONDATE = '2026-01-01' ORDER BY id DESC) AS ids"
        ") SELECT ids FROM c"
    )
    proc_bq, out_bq = _run_gate(tmp_path / "bq_arr", _manifest("bigquery", bq_sql), BQ_META, engine="bigquery")
    assert proc_bq.returncode == 0, proc_bq.stderr
    rep_bq = json.loads((out_bq / "report.json").read_text("utf-8"))
    assert "BQ005" not in {f["rule"] for f in rep_bq["models"][0]["head"]["findings"]}

    sf_sql = (
        "WITH c AS ("
        "  SELECT ARRAY(SELECT id FROM raw.events WHERE event_date >= '2026-01-01' ORDER BY id DESC) AS ids"
        ") SELECT ids FROM c"
    )
    proc_sf, out_sf = _run_gate(tmp_path / "sf_arr", _manifest("snowflake", sf_sql), SF_META, engine="snowflake")
    assert proc_sf.returncode == 0, proc_sf.stderr
    rep_sf = json.loads((out_sf / "report.json").read_text("utf-8"))
    assert "SCG007" not in {f["rule"] for f in rep_sf["models"][0]["head"]["findings"]}


def test_p2_13_union_all_order_by_caught_in_cte_both_dialects(tmp_path):
    bq_sql = (
        "WITH combined AS ("
        "  SELECT id FROM `prod.raw.events` WHERE _PARTITIONDATE = '2026-01-01' "
        "  UNION ALL "
        "  SELECT id FROM `prod.raw.events` WHERE _PARTITIONDATE = '2026-01-02' "
        "  ORDER BY id DESC"
        ") SELECT id FROM combined"
    )
    proc_bq, out_bq = _run_gate(tmp_path / "bq_union", _manifest("bigquery", bq_sql), BQ_META, engine="bigquery")
    assert proc_bq.returncode == 0, proc_bq.stderr
    rep_bq = json.loads((out_bq / "report.json").read_text("utf-8"))
    assert "BQ005" in {f["rule"] for f in rep_bq["models"][0]["head"]["findings"]}

    sf_sql = (
        "WITH combined AS ("
        "  SELECT id FROM raw.events WHERE event_date >= '2026-01-01' "
        "  UNION ALL "
        "  SELECT id FROM raw.events WHERE event_date >= '2026-01-02' "
        "  ORDER BY id DESC"
        ") SELECT id FROM combined"
    )
    proc_sf, out_sf = _run_gate(tmp_path / "sf_union", _manifest("snowflake", sf_sql), SF_META, engine="snowflake")
    assert proc_sf.returncode == 0, proc_sf.stderr
    rep_sf = json.loads((out_sf / "report.json").read_text("utf-8"))
    assert "SCG007" in {f["rule"] for f in rep_sf["models"][0]["head"]["findings"]}

    # UNION ALL with LIMIT inside CTE is bounded and must NOT warn
    bq_limited = (
        "WITH combined AS ("
        "  SELECT id FROM `prod.raw.events` WHERE _PARTITIONDATE = '2026-01-01' "
        "  UNION ALL "
        "  SELECT id FROM `prod.raw.events` WHERE _PARTITIONDATE = '2026-01-02' "
        "  ORDER BY id DESC LIMIT 10"
        ") SELECT id FROM combined"
    )
    proc_lim, out_lim = _run_gate(tmp_path / "bq_lim", _manifest("bigquery", bq_limited), BQ_META, engine="bigquery")
    assert proc_lim.returncode == 0, proc_lim.stderr
    rep_lim = json.loads((out_lim / "report.json").read_text("utf-8"))
    assert "BQ005" not in {f["rule"] for f in rep_lim["models"][0]["head"]["findings"]}


# ---------------------------------------------------------------------------
# P2 #15: Unrelated ALTER TABLE ... RENAME must not inflate migration scan size
# ---------------------------------------------------------------------------


def test_p2_15_alter_rename_not_charged_onto_flagged_migration(tmp_path):
    ddl_rename_table = (
        "ALTER TABLE raw.events RENAME TO raw.events_archive;\n"
        "ALTER TABLE raw.small_dim ALTER COLUMN label SET DATA TYPE TEXT;"
    )
    proc, out_dir = _run_gate(tmp_path / "rename_tbl", _manifest("snowflake", ddl_rename_table), SF_META, engine="snowflake")
    assert proc.returncode == 0, proc.stderr
    rep = json.loads((out_dir / "report.json").read_text("utf-8"))
    head = rep["models"][0]["head"]
    assert "QT-SF-REBUILD" in {f["rule"] for f in head["findings"]}
    assert head["gb_scanned"] == 50.0
    assert [s["name"] for s in head["sources"]] == ["raw.small_dim"]

    ddl_rename_col = (
        "ALTER TABLE raw.events RENAME COLUMN old_col TO new_col;\n"
        "ALTER TABLE raw.small_dim CLUSTER BY (id);"
    )
    proc2, out_dir2 = _run_gate(tmp_path / "rename_col", _manifest("snowflake", ddl_rename_col), SF_META, engine="snowflake")
    assert proc2.returncode == 0, proc2.stderr
    rep2 = json.loads((out_dir2 / "report.json").read_text("utf-8"))
    assert rep2["models"][0]["head"]["gb_scanned"] == 50.0

    ddl_safe_widen_plus_flagged = (
        "ALTER TABLE raw.events ALTER COLUMN user_id SET DATA TYPE VARCHAR(16777216);\n"
        "ALTER TABLE raw.small_dim ALTER COLUMN label SET DATA TYPE TEXT;"
    )
    proc3, out_dir3 = _run_gate(
        tmp_path / "safe_plus_flagged", _manifest("snowflake", ddl_safe_widen_plus_flagged), SF_META, engine="snowflake"
    )
    assert proc3.returncode == 0, proc3.stderr
    rep3 = json.loads((out_dir3 / "report.json").read_text("utf-8"))
    assert rep3["models"][0]["head"]["gb_scanned"] == 50.0

    ddl_rename_only = "ALTER TABLE raw.unlisted_table RENAME TO raw.unlisted_table_v2;"
    proc4, out_dir4 = _run_gate(tmp_path / "rename_only", _manifest("snowflake", ddl_rename_only), SF_META, engine="snowflake")
    assert proc4.returncode == 0, proc4.stderr
    rep4 = json.loads((out_dir4 / "report.json").read_text("utf-8"))
    assert rep4["models"][0]["head"]["findings"] == []
    assert rep4["models"][0]["head"]["gb_scanned"] == 0.0


def test_p1_11_readme_caption_matches_exit_3_error_contract():
    readme = (ROOT / "README.md").read_text("utf-8")
    action_yml = (ROOT / "action.yml").read_text("utf-8")
    assert "always exits 0" not in readme.lower(), "README hero caption contradicts exit-3 invalid-input contract"
    assert "always exits 0" not in action_yml.lower(), "action.yml input docs contradict exit-3 invalid-input contract"
    assert "exits `3` on invalid input" in readme.lower(), "README hero caption should mention exit 3 on invalid input"
