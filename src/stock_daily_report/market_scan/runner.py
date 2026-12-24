"""Failure-isolated orchestration for deterministic full-market scans."""

from __future__ import annotations

import hashlib
import inspect
import json
import multiprocessing
import time
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Protocol

from pydantic import ValidationError

from stock_daily_report.market_scan.filters import (
    filter_history,
    filter_universe_quote,
)
from stock_daily_report.market_scan.identity import build_market_state_identity
from stock_daily_report.market_scan.models import (
    ConsensusRecord,
    MarketScanArtifact,
    MarketState,
    ProfileRankings,
    RankingRecord,
    ScanStatus,
)
from stock_daily_report.market_scan.report import write_scan_artifact
from stock_daily_report.market_scan.scoring import (
    CandidateScores,
    ProfileScore,
    rank_scores,
    score_candidate,
)
from stock_daily_report.market_scan.state import (
    INDEX_DEFINITIONS,
    calculate_breadth,
    calculate_market_state,
)
from stock_daily_report.models import DailyBar, MarketDataSettings, MarketScanSettings
from stock_daily_report.providers.base import (
    ProviderDataError,
    ProviderError,
    ProviderRequestMetric,
)
from stock_daily_report.providers.index import IndexBar, IndexCloseBar
from stock_daily_report.providers.service import (
    AllProvidersFailedError,
    DataQualityError,
)
from stock_daily_report.providers.universe import UniverseQuote

_FETCH_TIMEOUT_SECONDS = 120.0
_PROGRESS_INTERVAL = 50


def _fetch_history_worker(
    connection: object,
    history_provider: object,
    code: str,
    report_date: date,
) -> None:
    """Fetch one symbol in a process that can be terminated on timeout."""

    try:
        bars, provider_name, metrics = _fetch_history(
            history_provider, code, report_date
        )
        payload = (
            "ok",
            bars,
            provider_name,
            tuple(metric.model_dump(mode="json") for metric in metrics),
        )
    except AllProvidersFailedError as error:
        payload = (
            "all_providers_failed",
            tuple(
                (failure.provider, failure.code, failure.detail)
                for failure in error.failures
            ),
            tuple(metric.model_dump(mode="json") for metric in error.provider_metrics),
        )
    except DataQualityError as error:
        payload = (
            "data_quality",
            error.provider,
            error.quality,
            tuple(metric.model_dump(mode="json") for metric in error.provider_metrics),
        )
    except ProviderError as error:
        payload = ("provider_error", error.provider, error.code, error.detail)
    except Exception as error:  # noqa: BLE001
        payload = ("error", type(error).__name__, str(error))
    connection.send(payload)  # type: ignore[union-attr]
    connection.close()  # type: ignore[union-attr]


def _fetch_history_with_timeout(
    history_provider: object,
    code: str,
    report_date: date,
) -> tuple[
    Sequence[DailyBar | Mapping[str, object]],
    str,
    tuple[ProviderRequestMetric, ...],
]:
    """Run provider I/O in a killable child process on POSIX runners."""

    if not getattr(history_provider, "supports_hard_timeout", False):
        return _fetch_history(history_provider, code, report_date)
    try:
        context = multiprocessing.get_context("fork")
    except ValueError:
        return _fetch_history(history_provider, code, report_date)

    read_connection, write_connection = context.Pipe(duplex=False)
    process = context.Process(
        target=_fetch_history_worker,
        args=(write_connection, history_provider, code, report_date),
    )
    process.start()
    write_connection.close()
    try:
        if not read_connection.poll(_FETCH_TIMEOUT_SECONDS):
            process.terminate()
            process.join()
            raise ProviderError(
                _provider_name(history_provider),
                "fetch_timeout",
                f"history request exceeded {_FETCH_TIMEOUT_SECONDS:.1f}s",
            )
        payload = read_connection.recv()
    finally:
        read_connection.close()
        if process.is_alive():
            process.terminate()
        process.join()

    kind = payload[0]
    if kind == "ok":
        return (
            payload[1],
            payload[2],
            tuple(
                ProviderRequestMetric.model_validate(metric) for metric in payload[3]
            ),
        )
    if kind == "all_providers_failed":
        raise AllProvidersFailedError(
            [ProviderError(provider, code, detail) for provider, code, detail in payload[1]],
            provider_metrics=[
                ProviderRequestMetric.model_validate(metric) for metric in payload[2]
            ],
        )
    if kind == "data_quality":
        raise DataQualityError(
            payload[1],
            payload[2],
            provider_metrics=[
                ProviderRequestMetric.model_validate(metric) for metric in payload[3]
            ],
        )
    if kind == "provider_error":
        raise ProviderError(payload[1], payload[2], payload[3])
    raise RuntimeError(f"{payload[1]}: {payload[2]}")


class UniverseProvider(Protocol):
    """Minimal universe provider contract used by the scanner."""

    name: str

    def get_quotes(self) -> list[UniverseQuote]:
        """Return one current bulk quote snapshot."""


class HistoryProvider(Protocol):
    """Minimal direct history provider contract used by the scanner."""

    name: str

    def get_daily_bars(
        self,
        code: str,
        *,
        start: date | None = None,
        end: date | None = None,
    ) -> list[DailyBar | Mapping[str, object]]:
        """Return history no later than ``end``."""


@dataclass(frozen=True)
class _CandidateResult:
    quote: UniverseQuote
    status: ScanStatus
    scores: CandidateScores | None
    latest_trade_date: date | None
    provider_name: str | None
    history_hash: str | None
    provider_names: tuple[str, ...]
    provider_metrics: tuple[ProviderRequestMetric, ...] = ()


def scan_market(
    settings: MarketScanSettings,
    universe_provider: UniverseProvider,
    history_provider: object,
    *,
    report_date: date,
    generated_at: datetime | None = None,
    configuration_hash: str | None = None,
    index_provider: object | None = None,
    market_state: MarketState | None = None,
    universe_quotes: Sequence[UniverseQuote] | None = None,
    resume_from: Mapping[str, _CandidateResult] | None = None,
) -> MarketScanArtifact:
    """Scan, filter, and rank a universe without allowing one symbol to abort.

    ``universe_quotes``, when provided, replaces a live ``get_quotes()`` call so
    a resumed scan uses the original snapshot instead of a newer one.

    ``resume_from`` supplies already-completed candidate results so a resumed
    scan skips re-fetching their history. Its keys must be a subset of the
    eligible candidates; any eligible candidate absent from ``resume_from`` is
    processed normally (subject to ``max_candidates``).
    """

    _require_date(report_date)
    timestamp = _normalize_timestamp(generated_at or datetime.now(UTC))
    if universe_quotes is None:
        universe_quotes = tuple(
            sorted(universe_provider.get_quotes(), key=lambda quote: quote.code)
        )
    quotes = tuple(universe_quotes)
    _require_unique_quotes(quotes)
    if market_state is None and index_provider is not None:
        market_state = _build_market_state(
            settings,
            index_provider,
            quotes,
            report_date=report_date,
            generated_at=timestamp,
            breadth_provider=_provider_name(universe_provider),
        )
    exclusion_counts: Counter[str] = Counter()
    failure_counts: Counter[str] = Counter()
    statuses: dict[str, ScanStatus] = {}
    candidates: list[UniverseQuote] = []

    for quote in quotes:
        eligibility = filter_universe_quote(
            quote,
            report_date=report_date,
            settings=settings,
        )
        if eligibility.eligible:
            candidates.append(quote)
            continue
        exclusion_counts.update(eligibility.reason_codes)
        statuses[quote.code] = ScanStatus(
            code=quote.code,
            name=quote.name,
            status="universe_excluded",
            reason_codes=eligibility.reason_codes,
        )

    resume_from = dict(resume_from or {})
    results: dict[str, _CandidateResult] = dict(resume_from)

    remaining = [quote for quote in candidates if quote.code not in results]
    selected = remaining[: settings.max_candidates]
    for quote in remaining[settings.max_candidates :]:
        reason = "candidate_limit_exceeded"
        failure_counts[reason] += 1
        statuses[quote.code] = ScanStatus(
            code=quote.code,
            name=quote.name,
            status="not_processed",
            reason_codes=(reason,),
        )

    executor = ThreadPoolExecutor(max_workers=settings.max_workers)
    try:
        futures: dict[Future[_CandidateResult], str] = {
            executor.submit(
                _process_candidate,
                quote,
                history_provider,
                report_date,
                settings,
            ): quote.code
            for quote in selected
        }
        _collect_with_timeout(
            futures,
            results,
            quotes_by_code={quote.code: quote for quote in selected},
            provider_name=_provider_name(history_provider),
            max_workers=settings.max_workers,
        )
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    trend_scores: list[ProfileScore] = []
    balanced_scores: list[ProfileScore] = []
    valid_results: dict[str, _CandidateResult] = {}
    for code in sorted(results):
        result = results[code]
        statuses[code] = result.status
        if result.status.status == "history_excluded":
            exclusion_counts.update(result.status.reason_codes)
        elif result.status.status == "history_failed":
            failure_counts.update(result.status.reason_codes)
        elif result.scores is not None:
            valid_results[code] = result
            trend_scores.append(result.scores.trend)
            balanced_scores.append(result.scores.balanced)

    eligible_count = len(candidates)
    valid_count = len(valid_results)
    coverage = valid_count / eligible_count if eligible_count else 0.0
    rankings = ProfileRankings()
    consensus: tuple[ConsensusRecord, ...] = ()
    scan_complete = len(selected) == len(remaining)
    if scan_complete and coverage >= settings.minimum_coverage_ratio:
        trend = _ranking_records(
            rank_scores(trend_scores),
            valid_results,
            limit=min(settings.trend_limit, 30),
        )
        balanced = _ranking_records(
            rank_scores(balanced_scores),
            valid_results,
            limit=min(settings.balanced_limit, 30),
        )
        rankings = ProfileRankings(trend=trend, balanced=balanced)
        consensus = _consensus(rankings)

    provider_names = {
        _provider_name(universe_provider),
        _provider_name(history_provider),
    }
    for result in results.values():
        provider_names.update(result.provider_names)
    if market_state is not None:
        provider_names.update(
            index.provider
            for index in market_state.indices
            if index.provider is not None
        )
        if market_state.breadth.provider is not None:
            provider_names.add(market_state.breadth.provider)
    normalized_statuses = tuple(statuses[code] for code in sorted(statuses))
    _log_provider_metrics(results)
    market_state_identity = (
        build_market_state_identity(settings.market_state, market_state)
        if market_state is not None
        else None
    )
    return MarketScanArtifact(
        rule_version=settings.rule_version,
        report_date=report_date,
        generated_at=timestamp,
        universe_count=len(quotes),
        eligible_count=eligible_count,
        valid_count=valid_count,
        coverage=coverage,
        exclusion_counts=dict(sorted(exclusion_counts.items())),
        failure_counts=dict(sorted(failure_counts.items())),
        rankings=rankings,
        consensus=consensus,
        statuses=normalized_statuses,
        config_hash=configuration_hash or market_scan_config_hash(settings),
        input_hash=_input_hash(quotes, results, report_date, market_state),
        provider_names=tuple(sorted(name for name in provider_names if name)),
        market_state=market_state,
        market_state_identity=market_state_identity,
    )


def run_market_scan(
    settings: MarketScanSettings,
    universe_provider: UniverseProvider,
    history_provider: object,
    *,
    report_date: date,
    output_root: str | Path,
    generated_at: datetime | None = None,
    configuration_hash: str | None = None,
    index_provider: object | None = None,
    directory: str | Path = "market-scans",
) -> Path:
    """Run one scan and persist its immutable date-partitioned artifact."""

    artifact = scan_market(
        settings,
        universe_provider,
        history_provider,
        report_date=report_date,
        generated_at=generated_at,
        configuration_hash=configuration_hash,
        index_provider=index_provider,
    )
    return write_scan_artifact(output_root, artifact, directory=directory)


def _process_candidate(
    quote: UniverseQuote,
    history_provider: object,
    report_date: date,
    settings: MarketScanSettings,
) -> _CandidateResult:
    try:
        raw_bars, provider_name, provider_metrics = _fetch_history_with_timeout(
            history_provider,
            quote.code,
            report_date,
        )
        bars = tuple(_normalize_bar(bar) for bar in raw_bars)
    except DataQualityError as error:
        reasons = tuple(dict.fromkeys((*error.quality.issue_codes, error.code)))
        return _excluded_result(
            quote,
            reasons=reasons,
            provider_name=error.provider,
            provider_metrics=error.provider_metrics,
        )
    except AllProvidersFailedError as error:
        return _failed_result(
            quote,
            reason=error.code,
            provider_name=error.provider,
            provider_names=tuple(
                sorted(
                    {
                        failure.provider
                        for failure in error.failures
                        if failure.provider
                    }
                )
            ),
            provider_metrics=error.provider_metrics,
        )
    except ProviderError as error:
        return _failed_result(
            quote,
            reason=error.code,
            provider_name=error.provider,
        )
    except (KeyError, TypeError, ValueError, ValidationError):
        return _failed_result(
            quote,
            reason="history_data_invalid",
            provider_name=_provider_name(history_provider),
        )
    except Exception:  # noqa: BLE001
        return _failed_result(
            quote,
            reason="history_fetch_failed",
            provider_name=_provider_name(history_provider),
        )

    history_hash = _hash_json([_stable_bar_payload(bar) for bar in bars])
    providers = tuple(sorted({bar.provider_name for bar in bars} | {provider_name}))
    eligibility = filter_history(
        quote.code,
        bars,
        report_date=report_date,
        settings=settings,
    )
    if not eligibility.eligible:
        return _CandidateResult(
            quote=quote,
            status=ScanStatus(
                code=quote.code,
                name=quote.name,
                status="history_excluded",
                reason_codes=eligibility.reason_codes,
                provider_name=provider_name,
            ),
            scores=None,
            latest_trade_date=None,
            provider_name=provider_name,
            history_hash=history_hash,
            provider_names=providers,
            provider_metrics=provider_metrics,
        )
    try:
        scores = score_candidate(quote.code, bars, as_of=report_date)
    except Exception:  # noqa: BLE001
        return _CandidateResult(
            quote=quote,
            status=ScanStatus(
                code=quote.code,
                name=quote.name,
                status="history_failed",
                reason_codes=("scoring_failed",),
                provider_name=provider_name,
            ),
            scores=None,
            latest_trade_date=None,
            provider_name=provider_name,
            history_hash=history_hash,
            provider_names=providers,
            provider_metrics=provider_metrics,
        )
    return _CandidateResult(
        quote=quote,
        status=ScanStatus(
            code=quote.code,
            name=quote.name,
            status="valid",
            reason_codes=(),
            provider_name=provider_name,
        ),
        scores=scores,
        latest_trade_date=max(bar.trade_date for bar in bars),
        provider_name=provider_name,
        history_hash=history_hash,
        provider_names=providers,
        provider_metrics=provider_metrics,
    )


def _collect_with_timeout(
    futures: Mapping[Future[_CandidateResult], str],
    results: dict[str, _CandidateResult],
    *,
    quotes_by_code: Mapping[str, UniverseQuote],
    provider_name: str,
    max_workers: int,
    timeout_seconds: float | None = None,
) -> None:
    """Time running work, not symbols waiting for an executor worker."""

    pending: set[Future[_CandidateResult]] = set(futures)
    budget = _FETCH_TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds
    deadlines: dict[Future[_CandidateResult], float] = {}
    total = len(pending)
    completed = 0
    while pending:
        now = time.monotonic()
        done = {future for future in pending if future.done()}
        for future in done:
            results[futures[future]] = future.result()
            completed += 1
        pending -= done
        if done:
            _report_progress(completed, total)
        for future in pending:
            if future.running():
                deadlines.setdefault(future, now + budget)
        blocked_workers = sum(
            future.running() for future in futures if future not in pending
        )
        if blocked_workers >= max_workers:
            cancelled = {future for future in pending if future.cancel()}
            for future in cancelled:
                code = futures[future]
                results[code] = _failed_result(
                    quotes_by_code[code],
                    reason="fetch_workers_unavailable",
                    provider_name=provider_name,
                )
                completed += 1
            pending -= cancelled
        expired = {
            future for future in pending
            if future in deadlines and deadlines[future] <= now
        }
        if expired:
            pending -= expired
            for future in expired:
                future.cancel()
                code = futures[future]
                results[code] = _failed_result(
                    quotes_by_code[code],
                    reason="fetch_timeout",
                    provider_name=provider_name,
                )
                completed += 1
            _report_progress(completed, total)
            continue
        if not pending:
            break
        wait(
            pending,
            timeout=min(0.1, budget / 10),
            return_when=FIRST_COMPLETED,
        )
    _report_progress(completed, total)


def _report_progress(completed: int, total: int) -> None:
    if completed % _PROGRESS_INTERVAL == 0 or completed == total:
        print(
            f"[market-scan] {completed}/{total} symbols processed",
            flush=True,
        )


def _fetch_history(
    history_provider: object,
    code: str,
    report_date: date,
) -> tuple[
    Sequence[DailyBar | Mapping[str, object]],
    str,
    tuple[ProviderRequestMetric, ...],
]:
    fetch = getattr(history_provider, "fetch", None)
    if callable(fetch):
        parameters = inspect.signature(fetch).parameters
        accepts_as_of = "as_of" in parameters or any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in parameters.values()
        )
        fetched = (
            fetch(code, end=report_date, as_of=report_date)
            if accepts_as_of
            else fetch(code, end=report_date)
        )
        return (
            fetched.bars,
            fetched.provider_name,
            tuple(getattr(fetched, "provider_metrics", ())),
        )
    get_daily_bars = getattr(history_provider, "get_daily_bars", None)
    if not callable(get_daily_bars):
        raise TypeError("history provider must expose fetch or get_daily_bars")
    return (
        get_daily_bars(code, end=report_date),
        _provider_name(history_provider),
        (),
    )


def _normalize_bar(value: DailyBar | Mapping[str, object]) -> DailyBar:
    if isinstance(value, DailyBar):
        return value
    if not isinstance(value, Mapping):
        raise TypeError("history rows must be DailyBar instances or mappings")
    return DailyBar.model_validate(value)


def _failed_result(
    quote: UniverseQuote,
    *,
    reason: str,
    provider_name: str,
    provider_names: tuple[str, ...] = (),
    provider_metrics: tuple[ProviderRequestMetric, ...] = (),
) -> _CandidateResult:
    providers = tuple(
        sorted({name for name in (*provider_names, provider_name) if name})
    )
    return _CandidateResult(
        quote=quote,
        status=ScanStatus(
            code=quote.code,
            name=quote.name,
            status="history_failed",
            reason_codes=(reason,),
            provider_name=provider_name,
            provider_names=provider_names,
        ),
        scores=None,
        latest_trade_date=None,
        provider_name=provider_name,
        history_hash=None,
        provider_names=providers,
        provider_metrics=provider_metrics,
    )


def _excluded_result(
    quote: UniverseQuote,
    *,
    reasons: tuple[str, ...],
    provider_name: str,
    provider_metrics: tuple[ProviderRequestMetric, ...] = (),
) -> _CandidateResult:
    return _CandidateResult(
        quote=quote,
        status=ScanStatus(
            code=quote.code,
            name=quote.name,
            status="history_excluded",
            reason_codes=reasons,
            provider_name=provider_name,
        ),
        scores=None,
        latest_trade_date=None,
        provider_name=provider_name,
        history_hash=None,
        provider_names=(provider_name,) if provider_name else (),
        provider_metrics=provider_metrics,
    )


def _ranking_records(
    scores: Sequence[ProfileScore],
    results: Mapping[str, _CandidateResult],
    *,
    limit: int,
) -> tuple[RankingRecord, ...]:
    records: list[RankingRecord] = []
    for rank, score in enumerate(scores[:limit], start=1):
        result = results[score.code]
        records.append(
            RankingRecord(
                code=score.code,
                name=result.quote.name,
                profile=score.profile,
                rank=rank,
                score=score.total,
                components={
                    "trend": score.components.trend,
                    "momentum": score.components.momentum,
                    "volume": score.components.volume,
                    "structure": score.components.structure,
                    "risk": score.components.risk,
                },
                evidence_codes=score.evidence_codes,
                risk_codes=score.risk_codes,
                latest_trade_date=result.latest_trade_date,
                provider_name=result.provider_name,
            )
        )
    return tuple(records)


def _consensus(rankings: ProfileRankings) -> tuple[ConsensusRecord, ...]:
    balanced = {record.code: record for record in rankings.balanced}
    records = []
    for trend in rankings.trend:
        if trend.code not in balanced:
            continue
        other = balanced[trend.code]
        records.append(
            ConsensusRecord(
                code=trend.code,
                name=trend.name,
                trend_rank=trend.rank,
                balanced_rank=other.rank,
                trend_score=trend.score,
                balanced_score=other.score,
                latest_trade_date=trend.latest_trade_date,
                provider_name=trend.provider_name,
            )
        )
    return tuple(records)


def _input_hash(
    quotes: Sequence[UniverseQuote],
    results: Mapping[str, _CandidateResult],
    report_date: date,
    market_state: object | None,
) -> str:
    state_payload = None
    if market_state is not None:
        state_payload = market_state.model_dump(mode="json")
        state_payload.pop("generated_at", None)
    return _hash_json(
        {
            "report_date": report_date.isoformat(),
            "quotes": [
                {
                    "code": quote.code,
                    "name": quote.name,
                    "market": quote.market,
                    "latest_price": quote.latest_price,
                    "volume": quote.volume,
                    "amount": quote.amount,
                    "quote_date": quote.quote_date.isoformat(),
                    "change_pct": quote.change_pct,
                }
                for quote in quotes
            ],
            "histories": {
                code: {
                    "history_hash": result.history_hash,
                    "status": result.status.status,
                    "reason_codes": result.status.reason_codes,
                    "provider_name": result.provider_name,
                }
                for code, result in sorted(results.items())
            },
            "market_state": state_payload,
        }
    )


def _build_market_state(
    settings: MarketScanSettings,
    index_provider: object,
    quotes: Sequence[UniverseQuote],
    *,
    report_date: date,
    generated_at: datetime,
    breadth_provider: str,
) -> MarketState:
    """Build state from the exact quote snapshot and isolated index requests."""

    index_bars: dict[str, Sequence[IndexBar] | BaseException] = {}
    for code in settings.market_state.index_codes:
        try:
            raw_bars, _index_provider_name, _provider_metrics = _fetch_history_with_timeout(
                index_provider,
                code,
                report_date,
            )
            index_bars[code] = tuple(
                bar if isinstance(bar, IndexCloseBar) else _normalize_bar(bar)
                for bar in raw_bars
            )
        except ProviderError as error:
            index_bars[code] = error
        except (KeyError, TypeError, ValueError, ValidationError) as error:
            index_bars[code] = ProviderDataError(
                _provider_name(index_provider),
                "index_data_invalid",
                str(error),
            )
        except Exception as error:  # noqa: BLE001
            index_bars[code] = ProviderDataError(
                _provider_name(index_provider),
                "index_fetch_failed",
                str(error),
            )

    names_by_code = {code: name for name, code in INDEX_DEFINITIONS}
    definitions = tuple(
        (names_by_code.get(code, code), code)
        for code in settings.market_state.index_codes
    )
    return calculate_market_state(
        report_date=report_date,
        generated_at=generated_at,
        breadth=calculate_breadth(quotes, provider=breadth_provider),
        index_bars=index_bars,
        index_definitions=definitions,
    )


def _stable_bar_payload(bar: DailyBar) -> dict[str, object]:
    return {
        "trade_date": bar.trade_date.isoformat(),
        "open": bar.open,
        "high": bar.high,
        "low": bar.low,
        "close": bar.close,
        "volume": bar.volume,
        "amount": bar.amount,
        "turnover_rate": bar.turnover_rate,
        "adjustment_mode": bar.adjustment_mode,
        "provider_name": bar.provider_name,
    }


def _hash_json(value: object) -> str:
    encoded = json.dumps(
        value,
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def market_scan_config_hash(
    settings: MarketScanSettings,
    market_data_settings: MarketDataSettings | None = None,
) -> str:
    """Return the canonical identity hash for market-scan configuration."""

    scan_configuration = settings.model_dump(mode="json")
    if market_data_settings is None:
        return _hash_json(scan_configuration)
    return _hash_json(
        {
            "market_data": market_data_settings.model_dump(mode="json"),
            "market_scan": scan_configuration,
        }
    )


def scoring_config_hash(settings: MarketScanSettings) -> str:
    """Hash only the scoring-semantic settings, excluding runtime parameters.

    ``max_workers`` and ``max_candidates`` affect batching and concurrency,
    not the ranked outcome, so they are deliberately excluded. This lets a
    resume survive tuning those values (for example, to fit the job timeout)
    without invalidating an in-progress checkpoint.
    """

    semantic = settings.model_dump(mode="json")
    semantic.pop("max_workers", None)
    semantic.pop("max_candidates", None)
    semantic["history_freshness"] = "same-session-v1"
    return _hash_json(semantic)


def _provider_name(provider: object) -> str:
    name = getattr(provider, "name", provider.__class__.__name__)
    return str(name).strip() or provider.__class__.__name__


def _quote_to_json(quote: UniverseQuote) -> dict[str, object]:
    """Serialize a ``UniverseQuote`` for checkpoint storage."""

    return {
        "code": quote.code,
        "name": quote.name,
        "market": quote.market,
        "latest_price": quote.latest_price,
        "volume": quote.volume,
        "amount": quote.amount,
        "quote_date": quote.quote_date.isoformat(),
        "change_pct": quote.change_pct,
    }


def _quote_from_json(document: Mapping[str, object]) -> UniverseQuote:
    """Rebuild a ``UniverseQuote`` from a checkpoint document."""

    quote_date = document.get("quote_date")
    if isinstance(quote_date, str):
        parsed_date = date.fromisoformat(quote_date)
    elif isinstance(quote_date, date):
        parsed_date = quote_date
    else:
        raise TypeError("universe quote is missing a valid quote_date")
    return UniverseQuote(
        code=str(document["code"]),
        name=str(document["name"]),
        market=str(document["market"]),  # type: ignore[arg-type]
        latest_price=document.get("latest_price"),
        volume=document.get("volume"),
        amount=document.get("amount"),
        quote_date=parsed_date,
        change_pct=document.get("change_pct"),
    )


def _candidate_result_to_json(result: _CandidateResult) -> dict[str, object]:
    """Serialize a ``_CandidateResult`` for checkpoint storage."""

    return {
        "quote": _quote_to_json(result.quote),
        "status": result.status.model_dump(mode="json"),
        "scores": _scores_to_json(result.scores) if result.scores else None,
        "latest_trade_date": (
            result.latest_trade_date.isoformat()
            if result.latest_trade_date is not None
            else None
        ),
        "provider_name": result.provider_name,
        "history_hash": result.history_hash,
        "provider_names": list(result.provider_names),
        "provider_metrics": [
            metric.model_dump(mode="json") for metric in result.provider_metrics
        ],
    }


def _candidate_result_from_json(
    document: Mapping[str, object],
) -> _CandidateResult:
    """Rebuild a ``_CandidateResult`` from a checkpoint document."""

    quote = _quote_from_json(document["quote"])  # type: ignore[arg-type]
    status = ScanStatus.model_validate(document["status"])
    raw_scores = document.get("scores")
    scores = _scores_from_json(raw_scores) if raw_scores else None
    latest = document.get("latest_trade_date")
    latest_trade_date = (
        date.fromisoformat(latest) if isinstance(latest, str) else latest
    )
    provider_names = tuple(document.get("provider_names") or ())
    provider_metrics = tuple(
        ProviderRequestMetric.model_validate(metric)
        for metric in document.get("provider_metrics", ())
    )
    return _CandidateResult(
        quote=quote,
        status=status,
        scores=scores,
        latest_trade_date=latest_trade_date,
        provider_name=document.get("provider_name"),
        history_hash=document.get("history_hash"),
        provider_names=provider_names,
        provider_metrics=provider_metrics,
    )


def _log_provider_metrics(results: Mapping[str, _CandidateResult]) -> None:
    totals: dict[str, dict[str, object]] = defaultdict(
        lambda: {
            "requests": 0,
            "cache_hits": 0,
            "retries": 0,
            "failures": 0,
            "latency_ms": [],
        }
    )
    for result in results.values():
        for metric in result.provider_metrics:
            values = totals[metric.provider_name]
            if metric.cache_hit:
                values["cache_hits"] = int(values["cache_hits"]) + 1
                continue
            values["requests"] = int(values["requests"]) + 1
            values["retries"] = int(values["retries"]) + int(metric.retry)
            values["failures"] = int(values["failures"]) + int(
                metric.outcome in {"failure", "data_rejected"}
            )
            latencies = values["latency_ms"]
            assert isinstance(latencies, list)
            latencies.append(metric.duration_ms)

    summary: dict[str, dict[str, int | float]] = {}
    for provider_name, values in sorted(totals.items()):
        request_count = int(values["requests"])
        latencies = values["latency_ms"]
        assert isinstance(latencies, list)
        summary[provider_name] = {
            "requests": request_count,
            "cache_hits": int(values["cache_hits"]),
            "retries": int(values["retries"]),
            "failures": int(values["failures"]),
            "failure_rate": (
                int(values["failures"]) / request_count if request_count else 0.0
            ),
            "average_latency_ms": (
                round(sum(latencies) / len(latencies), 1) if latencies else 0.0
            ),
            "max_latency_ms": max(latencies, default=0),
        }
    print(
        "[market-scan] provider_metrics="
        + json.dumps(summary, sort_keys=True, separators=(",", ":")),
        flush=True,
    )


def _scores_to_json(scores: CandidateScores) -> dict[str, object]:
    """Serialize ``CandidateScores`` into a flat JSON document."""

    return {
        "trend": _profile_score_to_json(scores.trend),
        "balanced": _profile_score_to_json(scores.balanced),
    }


def _scores_from_json(document: Mapping[str, object]) -> CandidateScores:
    """Rebuild ``CandidateScores`` from a flat JSON document."""

    return CandidateScores(
        trend=_profile_score_from_json(document["trend"]),  # type: ignore[arg-type]
        balanced=_profile_score_from_json(document["balanced"]),  # type: ignore[arg-type]
    )


def _profile_score_to_json(score: ProfileScore) -> dict[str, object]:
    """Serialize a ``ProfileScore`` into a flat JSON document."""

    return {
        "code": score.code,
        "profile": score.profile,
        "rule_version": score.rule_version,
        "as_of": score.as_of.isoformat() if score.as_of is not None else None,
        "total": score.total,
        "components": {
            "trend": score.components.trend,
            "momentum": score.components.momentum,
            "volume": score.components.volume,
            "structure": score.components.structure,
            "risk": score.components.risk,
        },
        "evidence_codes": list(score.evidence_codes),
        "risk_codes": list(score.risk_codes),
    }


def _profile_score_from_json(document: Mapping[str, object]) -> ProfileScore:
    """Rebuild a ``ProfileScore`` from a flat JSON document."""

    from stock_daily_report.market_scan.scoring import ScoreComponents

    components = document["components"]
    as_of = document.get("as_of")
    return ProfileScore(
        code=str(document["code"]),
        profile=document["profile"],  # type: ignore[arg-type]
        rule_version=str(document["rule_version"]),
        as_of=date.fromisoformat(as_of) if isinstance(as_of, str) else as_of,
        total=float(document["total"]),
        components=ScoreComponents(
            trend=float(components["trend"]),
            momentum=float(components["momentum"]),
            volume=float(components["volume"]),
            structure=float(components["structure"]),
            risk=float(components["risk"]),
        ),
        evidence_codes=tuple(document.get("evidence_codes") or ()),
        risk_codes=tuple(document.get("risk_codes") or ()),
    )


def _require_unique_quotes(quotes: Sequence[UniverseQuote]) -> None:
    codes = [quote.code for quote in quotes]
    if len(codes) != len(set(codes)):
        raise ValueError("universe provider returned duplicate stock codes")


def _require_date(value: date) -> None:
    if isinstance(value, datetime) or not isinstance(value, date):
        raise TypeError("report_date must be a date, not a datetime")


def _normalize_timestamp(value: datetime) -> datetime:
    if not isinstance(value, datetime):
        raise TypeError("generated_at must be a datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("generated_at must be timezone-aware")
    return value.astimezone(UTC)


__all__ = [
    "HistoryProvider",
    "UniverseProvider",
    "market_scan_config_hash",
    "run_market_scan",
    "scan_market",
    "scoring_config_hash",
]
