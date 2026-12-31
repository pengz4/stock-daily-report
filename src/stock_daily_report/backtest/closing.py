"""Score frozen daily observations, not hypothetical portfolio returns."""

import argparse
import json
from collections import Counter
from datetime import date
from pathlib import Path

from stock_daily_report.backtest.execution import is_suspended
from stock_daily_report.models import DailyBar
from stock_daily_report.providers.fixture import FixtureMarketDataProvider
from stock_daily_report.report.closing import Signal
from stock_daily_report.report.models import ReportDocument


def evaluate(signal: Signal, days: list[date], bars: dict[date, DailyBar]) -> dict:
    """days starts at signal date, followed by exchange sessions, not stock bars."""
    if len(days) < 2:
        return {"status": "pending"}
    base, entry = (bars.get(day) for day in days[:2])
    if not base or not entry:
        return {"status": "missing"}
    if (
        abs(base.close - signal.close) > 0.0001
        or base.adjustment_mode != entry.adjustment_mode
    ):
        return {"status": "basis_changed"}
    if is_suspended(entry) or entry.high == entry.low:
        return {"status": "blocked"}
    if not signal.low <= entry.open <= signal.high:
        return {"status": "outside", "open": entry.open}
    result = {"open": entry.open, "triggered": True}
    if len(days) < 6:
        return {**result, "status": "pending"}
    end = bars.get(days[5])
    if not end or is_suspended(end):
        return {**result, "status": "missing"}
    if end.adjustment_mode != base.adjustment_mode:
        return {**result, "status": "basis_changed"}
    change = end.close / entry.open - 1
    return {
        **result,
        "status": "scored",
        "return": change,
        "hit": change > 0 if signal.side == "buy" else change < 0,
    }


def replay(reports: Path, calendar: list[date], directory: Path) -> dict:
    if not calendar or calendar != sorted(set(calendar)):
        raise ValueError("Expected unique ascending exchange sessions")
    provider = FixtureMarketDataProvider(directory)
    cache = {}
    rows = []
    skipped = Counter()
    for path in sorted(reports.glob("????-??-??/report.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not payload.get("closing_plan"):
            skipped["legacy"] += 1
            continue
        report = ReportDocument.model_validate(payload)
        plan = report.closing_plan
        day = report.metadata.report_date
        if day.isoformat() != path.parent.name:
            raise ValueError(f"Report date mismatch: {path}")
        if plan.paused or not plan.signals:
            skipped["paused" if plan.paused else "empty"] += 1
            continue
        if day not in calendar:
            raise ValueError(f"Missing signal date in exchange calendar: {day}")
        start = calendar.index(day)
        sessions = calendar[start : start + 6]
        for signal in plan.signals:
            code = signal.code
            if code not in cache:
                bars = (
                    provider.get_daily_bars(code)
                    if (directory / f"{code}.csv").is_file()
                    else []
                )
                cache[code] = {bar.trade_date: bar for bar in bars}
                if len(cache[code]) != len(bars):
                    raise ValueError(f"Duplicate bar dates: {code}")
            rows.append(
                {
                    "date": day.isoformat(),
                    "version": plan.version,
                    "snapshot": report.metadata.snapshot_hash,
                    "config": report.metadata.config_hash,
                    **signal.model_dump(),
                    **evaluate(signal, sessions, cache[code]),
                }
            )
    summary = {}
    for side in ("buy", "sell"):
        samples = [r for r in rows if r["side"] == side]
        scored = [r for r in samples if r["status"] == "scored"]
        summary[side] = {
            "signals": len(samples),
            "triggered": sum(bool(r.get("triggered")) for r in samples),
            "status": Counter(r["status"] for r in samples),
            "hit_rate": sum(r["hit"] for r in scored) / len(scored) if scored else None,
        }
    return {"summary": summary, "skipped_reports": skipped, "observations": rows}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reports", type=Path)
    parser.add_argument("calendar", type=Path)
    parser.add_argument("bars", type=Path)
    args = parser.parse_args()
    if not args.reports.is_dir() or not args.bars.is_dir():
        parser.error("Expected report and bar directories")
    dates = [
        date.fromisoformat(s.strip())
        for s in args.calendar.read_text().splitlines()
        if s.strip()
    ]
    print(
        json.dumps(
            replay(args.reports, dates, args.bars),
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
        )
    )
