from datetime import UTC, date, datetime

from stock_daily_report.models import DailyBar


def test_only_next_open_triggers_and_sell_measures_avoided_decline():
    from stock_daily_report.backtest import closing
    from stock_daily_report.report.closing import Signal

    days = [date(2026, 9, d) for d in (4, 7, 8, 9, 10, 11)]
    signal = Signal(
        code="600519",
        name="样本",
        side="sell",
        low=100,
        high=101,
        close=100,
        reason="偏弱",
    )
    bars = {
        day: DailyBar(
            trade_date=day,
            open=100,
            high=102,
            low=89,
            close=90 if i == 5 else 100,
            volume=100,
            amount=10000,
            turnover_rate=1,
            adjustment_mode="qfq",
            provider_name="fixture",
            source_timestamp=datetime.now(UTC),
        )
        for i, day in enumerate(days)
    }
    assert closing.evaluate(signal, days, bars)["hit"]
    assert not closing.evaluate(signal.model_copy(update={"side": "buy"}), days, bars)[
        "hit"
    ]
    assert closing.evaluate(signal, days[:2], bars)["status"] == "pending"
    bars[days[1]] = bars[days[1]].model_copy(update={"open": 102})
    assert closing.evaluate(signal, days, bars)["status"] == "outside"
    del bars[days[1]]
    assert closing.evaluate(signal, days, bars)["status"] == "missing"
