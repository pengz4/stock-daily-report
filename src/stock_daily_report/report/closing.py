"""Frozen next-open observations, using only the completed session."""

from __future__ import annotations

from datetime import date, datetime, time
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from math import isfinite
from statistics import median
from typing import TYPE_CHECKING, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, PositiveFloat

if TYPE_CHECKING:
    from .models import ReportDocument, StockReport

SHANGHAI = ZoneInfo("Asia/Shanghai")
# The watchlist also contains personal lists, which are not sectors.
THEMES = frozenset(
    [
        "脑机接口",
        "数字货币",
        "商业航天",
        "半导体",
        "生育",
        "烟花爆竹",
        "AI算力",
        "AI",
        "消费电子2B",
        "丝杠滚珠",
        "Peek材料",
        "鸿蒙",
        "消费电子2C",
        "固态电池",
        "光模块CPO",
        "光伏",
        "机器人",
        "福建海峡",
        "cowos",
        "海上线缆",
        "有色",
        "多元金融",
        "华为",
        "光刻机",
    ]
)


class Signal(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)
    code: str = Field(pattern=r"^\d{6}$")
    name: str
    side: Literal["buy", "sell"]
    low: PositiveFloat
    high: PositiveFloat
    close: PositiveFloat
    reason: str


class Sector(BaseModel):
    model_config = ConfigDict(frozen=True)
    name: str
    count: int
    total: int
    breadth: float
    change: float
    excess: float
    preferred: bool


class ClosingPlan(BaseModel):
    model_config = ConfigDict(frozen=True)
    version: Literal["next-open-v1"] = "next-open-v1"
    eligible: int = 0
    signals: tuple[Signal, ...] = ()
    sectors: tuple[Sector, ...] = ()
    paused: str | None = None
    held_codes: tuple[str, ...] | None = None
    uncovered: tuple[str, ...] = ()


def _signal(stock: StockReport) -> Signal | None:
    m = stock.metrics
    if not all(v and isfinite(v) and v > 0 for v in (m.close, m.ma20, m.ma60)):
        return None
    close, ma, slow = (Decimal(str(v)) for v in (m.close, m.ma20, m.ma60))
    if stock.decision_label == "偏强" and not stock.risks and close > ma > slow:
        side, reason = "buy", "偏强，回踩 MA20 附近"
        low, high = ma, min(close, ma * Decimal("1.01"))
    elif stock.decision_label in {"偏弱", "风险升高"} and close < ma:
        side, reason = "sell", f"{stock.decision_label}，跌破 MA20 后反弹观察"
        low, high = close, min(ma, close * Decimal("1.01"))
    else:
        return None
    low = low.quantize(Decimal(".01"), rounding=ROUND_CEILING)
    high = high.quantize(Decimal(".01"), rounding=ROUND_FLOOR)
    if low > high:
        return None
    return Signal(
        code=stock.code,
        name=stock.name,
        side=side,
        close=close,
        low=low,
        high=high,
        reason=reason,
    )


def _sectors(report: ReportDocument) -> tuple[Sector, ...]:
    pool = report.pool_overview
    if (
        not pool
        or pool.unavailable_reason
        or pool.quote_date != report.metadata.report_date
    ):
        return ()
    valid = [
        r
        for r in pool.rows
        if r.change_pct is not None
        and isfinite(r.change_pct)
        and r.latest_price
        and r.latest_price > 0
        and r.amount != 0
    ]
    if not valid or len(valid) < 0.7 * len(pool.rows):
        return ()
    benchmark = median(r.change_pct for r in valid)
    results = []
    for name in THEMES:
        total = sum(r.group == name for r in pool.rows)
        values = [r.change_pct for r in valid if r.group == name]
        if len(values) < max(3, total * 0.7):
            continue
        breadth = sum(v > 0 for v in values) / len(values)
        change = median(values)
        excess = change - benchmark
        results.append(
            Sector(
                name=name,
                count=len(values),
                total=total,
                breadth=breadth,
                change=change,
                excess=excess,
                preferred=0 < change <= 3 and breadth >= 0.6 and excess >= 0.5,
            )
        )
    return tuple(
        sorted(results, key=lambda x: (not x.preferred, -x.excess, -x.breadth, x.name))
    )


def _after_close(day: date, timestamp: datetime) -> bool:
    stamp = timestamp.astimezone(SHANGHAI)
    return day.weekday() < 5 and stamp.date() == day and stamp.time() >= time(15, 30)


def needs_closing_refresh(report: ReportDocument, now: datetime) -> bool:
    day = report.metadata.report_date
    return _after_close(day, now) and (
        not _after_close(day, report.metadata.generated_at)
        or any(
            s.latest_trade_date != day
            or not _after_close(day, s.latest_source_timestamp)
            for s in report.stocks
        )
    )


def build_plan(
    report: ReportDocument, held_codes: frozenset[str] | None = None
) -> ClosingPlan:
    day = report.metadata.report_date
    held = tuple(sorted(held_codes)) if held_codes is not None else None
    if not _after_close(day, report.metadata.generated_at):
        return ClosingPlan(
            held_codes=held,
            paused="暂停提示：非报告日收盘后生成，不能当作当日收盘数据。",
        )
    eligible = [
        s
        for s in report.stocks
        if s.latest_trade_date == day
        and _after_close(day, s.latest_source_timestamp)
        and not s.quality_issues
        and not {
            "invalid_data_quality",
            "stale_data",
            "insufficient_history",
            "insufficient_metric_data",
        }.intersection(s.risks)
    ]
    if not eligible:
        return ClosingPlan(held_codes=held, paused="暂停提示：没有通过检查的当日日线。")
    return ClosingPlan(
        held_codes=held,
        uncovered=tuple(sorted(set(held or ()) - {s.code for s in eligible})),
        eligible=len(eligible),
        sectors=_sectors(report),
        signals=tuple(
            sig
            for s in eligible
            if (sig := _signal(s))
            and (held_codes is None or (sig.side == "sell") == (s.code in held_codes))
        ),
    )


def sections(report: ReportDocument) -> list[tuple[str, list[str]]]:
    plan = report.closing_plan
    if plan is None:
        return []
    title = "收盘计划 · 下一交易日开盘"
    coverage = "未覆盖不代表安全，持仓请在自选配置中标记 core。"
    if plan.held_codes is not None:
        title = "私有持仓 · " + title
        count = len(plan.held_codes)
        coverage = f"持仓覆盖 {count - len(plan.uncovered)}/{count}。仅持仓看卖点，仅未持仓看买点。"
        if plan.uncovered:
            coverage += "缺有效日线：" + "、".join(plan.uncovered)
    if plan.paused:
        return [(title, [plan.paused])]
    result = [
        (
            title,
            [
                (
                    f"日线有效 {plan.eligible} / 自选 {report.metadata.stock_count} 只。"
                    f"{coverage}"
                ),
                (
                    "仅看次日开盘价（元），区间含边界，跳空越界或停牌即失效，不追价。"
                    "卖点仅供已有持仓复核，并非止损指令。研究规则，未经收益验证。"
                ),
            ],
        )
    ]
    sell_label = (
        "卖点观察 · 已持有" if plan.held_codes is not None else "卖点观察 · 未核对持仓"
    )
    for side, label in (("sell", sell_label), ("buy", "买点观察 · 回踩")):
        rows = [
            f"{s.name} {s.code}　{s.low:.2f}–{s.high:.2f} 元　｜ 收 {s.close:.2f} · {s.reason}"
            for s in plan.signals
            if s.side == side
        ]
        result.append((label, rows or ["无符合条件的信号"]))
    sectors = []
    if not any(s.preferred for s in plan.sectors):
        sectors.append(
            "暂无优先介入候选。"
            if plan.sectors
            else "同日行情或有效分组样本不足，暂停排名。"
        )
    for s in plan.sectors[:5]:
        label = "优先关注" if s.preferred else "暂观望"
        sectors.append(
            f"{label} · {s.name}　中位涨跌 {s.change:+.2f}% ｜ "
            f"相对全池 {s.excess:+.2f} 个百分点 ｜ 上涨 {s.breadth:.0%} ｜ 有效 {s.count}/{s.total}"
        )
    sectors.append(
        "仅自选主题，非全市场行业。上涨占比 ≥60%、中位涨幅 (0,3%]、"
        "跑赢全池中位数 ≥0.5 个百分点才优先关注；仍需个股信号确认。"
    )
    result.append(("板块分析 · 自选主题前五", sectors))
    return result
