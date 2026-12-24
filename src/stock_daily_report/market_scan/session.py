"""Shanghai exchange session checks for live scans and archived rankings."""

from datetime import date, datetime, time
from zoneinfo import ZoneInfo

from stock_daily_report.market_scan.models import MarketScanArtifact

SHANGHAI = ZoneInfo("Asia/Shanghai")

# SSE notices c_20251222_10802507 and c_20261223_10841920.
_CLOSURES = {
    2026: ((101, 103), (215, 223), (404, 406), (501, 505), (619, 621),
           (925, 927), (1001, 1007)),
    2027: ((101, 103), (205, 213), (403, 405), (501, 505), (609, 609),
           (915, 915), (1001, 1007)),
}


def close_session_issue(report_date: date, timestamp: datetime) -> str | None:
    closures = _CLOSURES.get(report_date.year)
    if closures is None:
        return f"A-share exchange calendar not configured for {report_date.year}"
    month_day = report_date.month * 100 + report_date.day
    if report_date.weekday() >= 5 or any(a <= month_day <= b for a, b in closures):
        return f"{report_date} is not an A-share trading session"
    local = timestamp.astimezone(SHANGHAI)
    if local.date() != report_date or local.time() < time(15):
        return f"Market scan requires {report_date} after 15:00 Asia/Shanghai"
    return None


def scan_session_issue(artifact: MarketScanArtifact) -> str | None:
    issue = close_session_issue(artifact.report_date, artifact.generated_at)
    if issue:
        return issue
    records = (*artifact.rankings.trend, *artifact.rankings.balanced, *artifact.consensus)
    if any(record.latest_trade_date != artifact.report_date for record in records):
        return "Market scan rankings contain bars from a different trading session"
    return None
