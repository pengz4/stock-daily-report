import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml


def _workflow():
    path = Path(__file__).parents[1] / ".github" / "workflows" / "market-scan.yml"
    return path, yaml.safe_load(path.read_text(encoding="utf-8"))


def _daily_workflow():
    path = Path(__file__).parents[1] / ".github" / "workflows" / "daily-report.yml"
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_index_summary_allows_incomplete_scan_to_persist_checkpoint(tmp_path):
    path, workflow = _workflow()
    step = next(
        step for step in workflow["jobs"]["market-scan"]["steps"]
        if step["name"] == "Summarize index availability"
    )
    summary = tmp_path / "summary.txt"
    progress = tmp_path / "market-scans/2026-10-20/progress.json"
    progress.parent.mkdir(parents=True)
    progress.write_text("{}")
    script = step["run"].replace(
        "${{ steps.report-date.outputs.report_date }}", "2026-10-20"
    ).replace("python -", f'"{sys.executable}" -')
    result = subprocess.run(
        ["bash", "-e", "-c", script], cwd=tmp_path,
        env={
            **os.environ,
            "GITHUB_STEP_SUMMARY": str(summary),
            "PYTHONPATH": str(path.parents[2] / "src"),
        },
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "checkpoint will be persisted" in summary.read_text()


@pytest.mark.parametrize("has_checkpoint", [True, False])
def test_scan_step_leaves_time_to_publish_progress_after_timeout(tmp_path, has_checkpoint):
    _, workflow = _workflow()
    step = next(s for s in workflow["jobs"]["market-scan"]["steps"]
                if s["name"] == "Generate market scan")
    script = step["run"].replace(
        "${{ steps.report-date.outputs.report_date }}", "2026-12-23"
    )
    checkpoint = tmp_path / "market-scans/2026-12-23/progress.json"
    if has_checkpoint:
        checkpoint.parent.mkdir(parents=True)
        checkpoint.write_text("{}")
    result = subprocess.run(
        ["bash", "-e", "-c", "timeout() { return 124; }\n"
         "python() { return 99; }\n" + script],
        cwd=tmp_path, env={**os.environ, "REFRESH_MARKET_STATE": "false"},
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == (0 if has_checkpoint else 124), result.stderr
    assert "checkpoint" in (result.stdout + result.stderr).lower()


def test_market_scan_workflow_is_scheduled_before_daily_and_dispatchable():
    _, workflow = _workflow()
    triggers = workflow.get("on", workflow.get(True))

    assert triggers["schedule"][0]["cron"] < "30 8 * * 1-5"
    assert triggers["workflow_dispatch"]["inputs"]["report_date"]["required"] is False
    assert (
        "Current Shanghai date"
        in triggers["workflow_dispatch"]["inputs"]["report_date"]["description"]
    )


def test_market_scan_workflow_is_bounded_and_uses_locked_python():
    _, workflow = _workflow()
    job = workflow["jobs"]["market-scan"]
    steps = job["steps"]
    python_step = next(step for step in steps if step["name"] == "Set up Python")
    install_step = next(step for step in steps if step["name"] == "Install project")

    assert "concurrency" not in workflow
    assert job["concurrency"] == {
        "group": "stock-daily-report-history",
        "cancel-in-progress": False,
        "queue": "max",
    }
    daily = _daily_workflow()
    assert daily["concurrency"]["group"] != job["concurrency"]["group"]
    assert daily["jobs"]["generate"]["concurrency"] == job["concurrency"]
    assert "needs" not in job
    watchlist_job = workflow["jobs"]["watchlist-scan"]
    assert watchlist_job["concurrency"] == job["concurrency"]
    assert job["timeout-minutes"] > 0
    assert python_step["with"]["python-version"] == "3.11"
    assert "-r requirements.lock" in install_step["run"]


def test_market_scan_workflow_reuses_and_persists_independent_artifacts():
    _, workflow = _workflow()
    steps = workflow["jobs"]["market-scan"]["steps"]
    generate = next(
        step["run"] for step in steps if step["name"] == "Generate market scan"
    )
    persist = next(
        step["run"] for step in steps if step["name"] == "Persist market scan history"
    )

    assert 'report_date="${{ steps.report-date.outputs.report_date }}"' in generate
    assert "stock_daily_report.cli market-scan" in generate
    assert "scan.json" not in generate
    assert "--settings config/market_scan.yaml" in generate
    assert "--data-settings config/settings.yaml" in generate
    assert "--output-root ." in generate
    assert "market-scans" in persist
    assert "reports-history" in persist
    assert "reports " not in persist
    assert "snapshots" not in persist


def test_watchlist_scan_merges_history_and_serializes_history_writers():
    _, workflow = _workflow()
    watchlist_job = workflow["jobs"]["watchlist-scan"]
    persist = next(
        step["run"]
        for step in watchlist_job["steps"]
        if step["name"] == "Persist watchlist scan history"
    )

    assert "rm -rf .report-history/watchlist-scans" not in persist
    assert "cp -a watchlist-scans/. .report-history/watchlist-scans/" in persist
    assert watchlist_job["concurrency"] == {
        "group": "stock-daily-report-history",
        "cancel-in-progress": False,
        "queue": "max",
    }
    generate = next(
        step["run"] for step in watchlist_job["steps"]
        if step["name"] == "Generate watchlist scan"
    )
    assert "--resumable" in generate


def test_history_publish_retries_fail_the_job_when_push_never_succeeds():
    _, workflow = _workflow()

    for job_name, step_name in (
        ("watchlist-scan", "Persist watchlist scan history"),
        ("market-scan", "Persist market scan history"),
    ):
        step = next(
            step["run"]
            for step in workflow["jobs"][job_name]["steps"]
            if step["name"] == step_name
        )
        assert "push_succeeded=false" in step
        assert 'if [ "$push_succeeded" != true ]; then' in step
        assert "exit 1" in step


def test_daily_workflow_restores_same_date_market_scan_history_when_available():
    workflow = _daily_workflow()
    steps = workflow["jobs"]["generate"]["steps"]
    merge = next(
        step["run"] for step in steps if step["name"] == "Merge previous report history"
    )

    assert "if [ -d .report-history/market-scans ]; then" in merge
    assert "cp -a .report-history/market-scans ./market-scans" in merge


def test_data_jobs_share_same_date_response_cache_without_recovery_files():
    _, scan_workflow = _workflow()
    daily = _daily_workflow()
    jobs = [
        scan_workflow["jobs"]["watchlist-scan"],
        scan_workflow["jobs"]["market-scan"],
        daily["jobs"]["generate"],
    ]
    prefixes = []
    for job in jobs:
        steps = job["steps"]
        cache = next(
            step for step in steps if step.get("uses") == "actions/cache@v4"
        )
        options = cache["with"]
        assert options["path"] == ".cache/stock-daily-report/*.json"
        assert "steps.report-date.outputs.report_date" in options["key"]
        assert "github.run_id" in options["key"]
        assert "github.job" in options["key"]
        prefixes.append(options["restore-keys"])
        assert steps.index(cache) > next(
            index for index, step in enumerate(steps) if step.get("id") == "report-date"
        )
        assert steps.index(cache) < next(
            index for index, step in enumerate(steps)
            if step["name"].startswith("Generate ")
        )
    assert len(set(prefixes)) == 1
