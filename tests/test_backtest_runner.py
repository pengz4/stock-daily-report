import json
from pathlib import Path

import yaml

from stock_daily_report.backtest.runner import run_backtest
from stock_daily_report.config import load_backtest_settings, load_watchlist
from stock_daily_report.models import Watchlist
from stock_daily_report.providers.fixture import FixtureMarketDataProvider


def test_run_backtest_writes_report_with_assumptions_and_evaluations(tmp_path):
    root = Path(__file__).parents[1]
    report_path = run_backtest(
        load_backtest_settings(root / "config/backtest.yaml"),
        Watchlist(stocks=[{"code": "600519", "name": "贵州茅台"}]),
        FixtureMarketDataProvider(root / "fixtures/bars"),
        output_root=tmp_path,
    )

    report = json.loads(report_path.read_text(encoding="utf-8"))

    assert report_path == tmp_path / "reports" / "backtests" / "2026-09-04" / "report.json"
    assert report["backtest_assumptions"]["rule_version"] == "backtest-v1"
    assert "simplified-v1:600519" in report["evaluations"]


def test_structural_backtest_workflow_watchlist_has_fixture_coverage():
    root = Path(__file__).parents[1]
    workflow = yaml.safe_load(
        (root / ".github/workflows/structural-backtest.yml").read_text(
            encoding="utf-8"
        )
    )
    command = next(
        step["run"]
        for step in workflow["jobs"]["backtest"]["steps"]
        if step["name"] == "Run deterministic fixture backtest"
    )
    watchlist_token = command.split("--watchlist ", 1)[1].split()[0]
    watchlist_path = root / watchlist_token
    fixture_directory = root / "fixtures/bars"

    watchlist = load_watchlist(watchlist_path)

    assert {
        stock.code for stock in watchlist.stocks
    } <= {
        path.stem for path in fixture_directory.glob("*.csv")
    }
