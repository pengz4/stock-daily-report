import hashlib
import json
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from stock_daily_report import cli as cli_module
from stock_daily_report import pipeline as pipeline_module
from stock_daily_report.config import (
    ConfigurationError,
    load_market_scan_settings,
    load_settings,
)
from stock_daily_report.market_scan.models import (
    MarketBreadth,
    MarketIndexState,
    MarketScanArtifact,
    MarketState,
    ProfileRankings,
)
from stock_daily_report.market_scan.report import write_scan_artifact
from stock_daily_report.models import DailyBar, MarketDataSettings
from stock_daily_report.providers.base import ProviderAvailabilityError
from stock_daily_report.providers.service import MarketDataService
from stock_daily_report.providers.universe import AkShareUniverseProvider

REPORT_DATE = date(2026, 9, 11)


@pytest.fixture(autouse=True)
def _fixed_scan_clock(monkeypatch):
    monkeypatch.setattr(
        cli_module, "_market_now", lambda: datetime(2026, 9, 11, 8, tzinfo=UTC),
        raising=False,
    )


@pytest.mark.parametrize(("day", "hour", "reason"), [
    (date(2026, 9, 11), 6, "after 15:00"),
    (date(2026, 9, 25), 8, "not an A-share trading session"),
    (date(2027, 1, 1), 8, "not an A-share trading session"),
])
def test_live_scan_refuses_preclose_and_exchange_holiday(
    monkeypatch, tmp_path, capsys, day, hour, reason,
):
    monkeypatch.setattr(cli_module, "_current_market_date", lambda: day)
    monkeypatch.setattr(cli_module, "_market_now", lambda: datetime(
        day.year, day.month, day.day, hour, tzinfo=UTC,
    ))
    called = []
    monkeypatch.setattr(cli_module, "run_market_scan", lambda *a, **kw: called.append(kw))
    result = cli_module.main(["market-scan", "--date", str(day), "--output-root", str(tmp_path)])
    assert result == 1
    assert reason in capsys.readouterr().err
    assert not called


def _stub_daily_cli(monkeypatch, *, market_scan_path):
    settings = SimpleNamespace(notifications=SimpleNamespace(enabled_channels=()))
    watchlist = object()
    market_scan_settings = SimpleNamespace(market_state=object())
    loaded_paths = []

    monkeypatch.setattr(cli_module, "load_settings", lambda path: settings)
    monkeypatch.setattr(cli_module, "load_watchlist", lambda path: watchlist)

    def load_scan_settings(path):
        loaded_paths.append(path)
        return market_scan_settings

    monkeypatch.setattr(cli_module, "load_market_scan_settings", load_scan_settings)
    monkeypatch.setattr(
        cli_module,
        "run_daily_report",
        lambda *args, **kwargs: SimpleNamespace(html_path=Path("report.html")),
    )

    assert (
        cli_module.main(
            [
                "daily",
                "--date",
                REPORT_DATE.isoformat(),
                *(
                    ["--market-scan-settings", str(market_scan_path)]
                    if market_scan_path is not None
                    else []
                ),
            ]
        )
        == 0
    )
    return loaded_paths


def test_daily_cli_uses_explicit_market_scan_settings_path(monkeypatch, tmp_path):
    market_scan_path = tmp_path / "config" / "market_scan.yaml"

    loaded_paths = _stub_daily_cli(
        monkeypatch,
        market_scan_path=market_scan_path,
    )

    assert loaded_paths == [market_scan_path]


def test_daily_cli_defaults_market_scan_settings_to_project_root(monkeypatch):
    loaded_paths = _stub_daily_cli(monkeypatch, market_scan_path=None)

    assert loaded_paths == [
        cli_module._project_root() / "config" / "market_scan.yaml"
    ]


def _scan_settings():
    return load_market_scan_settings(
        Path(__file__).parents[1] / "config" / "market_scan.yaml"
    )


def _scan_config_hash(settings, data_settings=None) -> str:
    payload = settings.model_dump(mode="json")
    if data_settings is not None:
        payload = {
            "market_data": data_settings.market_data.model_dump(mode="json"),
            "market_scan": payload,
        }
    encoded = json.dumps(
        payload,
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _empty_artifact(
    *,
    report_date: date,
    config_hash: str,
    market_state: MarketState | None = None,
    market_state_identity: str | None = None,
) -> MarketScanArtifact:
    return MarketScanArtifact(
        rule_version="market-scan-v1",
        report_date=report_date,
        generated_at=datetime(report_date.year, report_date.month, report_date.day, 8, tzinfo=UTC),
        universe_count=0,
        eligible_count=0,
        valid_count=0,
        coverage=0.0,
        exclusion_counts={},
        failure_counts={},
        rankings=ProfileRankings(),
        consensus=(),
        statuses=(),
        config_hash=config_hash,
        input_hash="1" * 64,
        provider_names=("akshare-universe", "market-data-service"),
        market_state=market_state,
        market_state_identity=market_state_identity,
    )


def _unavailable_market_state() -> MarketState:
    return MarketState(
        report_date=REPORT_DATE,
        generated_at=datetime(2026, 9, 11, 8, 0, tzinfo=UTC),
        rule_version="market-state-v1",
        indices=(
            MarketIndexState(
                name="上证指数",
                code="000001",
                status="unavailable",
                error_code="offline",
                error_message="fixture",
            ),
        ),
        breadth=MarketBreadth(
            status="unavailable",
            error_code="offline",
            error_message="fixture",
        ),
        status="unavailable",
        conclusion="市场状态数据不足",
    )


def test_market_scan_cli_accepts_date_settings_and_output_root(
    monkeypatch, tmp_path, capsys
):
    settings = object()
    data_settings = SimpleNamespace(market_data=MarketDataSettings())
    universe_provider = object()
    history_service = object()
    index_provider = object()
    settings_path = tmp_path / "market-scan.yaml"
    data_settings_path = tmp_path / "settings.yaml"
    output_root = tmp_path / "output"
    artifact_path = output_root / "market-scans" / "2026-09-11" / "scan.json"
    calls = []

    monkeypatch.setattr(
        cli_module,
        "load_market_scan_settings",
        lambda path: settings if path == settings_path else pytest.fail(str(path)),
    )
    monkeypatch.setattr(
        cli_module,
        "load_settings",
        lambda path: (
            data_settings if path == data_settings_path else pytest.fail(str(path))
        ),
    )
    monkeypatch.setattr(cli_module, "_current_market_date", lambda: REPORT_DATE, raising=False)
    universe_options = {}

    def build_universe(**kwargs):
        universe_options.update(kwargs)
        return universe_provider

    monkeypatch.setattr(
        cli_module,
        "AkShareUniverseProvider",
        build_universe,
    )
    monkeypatch.setattr(
        cli_module,
        "IndexHistoryService",
        lambda *a, **k: index_provider,
        raising=False,
    )

    def fake_build_market_data_service(configured_settings, *, output_root):
        assert configured_settings is data_settings
        assert output_root == output_root_path
        return history_service

    output_root_path = output_root
    monkeypatch.setattr(
        cli_module,
        "build_market_data_service",
        fake_build_market_data_service,
        raising=False,
    )
    monkeypatch.setattr(
        cli_module,
        "market_scan_config_hash",
        lambda configured_scan, configured_data: (
            "a" * 64
            if configured_scan is settings and configured_data is data_settings.market_data
            else pytest.fail("unexpected configuration hash inputs")
        ),
        raising=False,
    )

    def fake_run_market_scan(
        configured_settings,
        configured_universe_provider,
        configured_history_provider,
        *,
        report_date,
        output_root: Path,
        configuration_hash,
        index_provider,
    ):
        calls.append(
            (
                configured_settings,
                configured_universe_provider,
                configured_history_provider,
                report_date,
                output_root,
                configuration_hash,
                index_provider,
            )
        )
        return artifact_path

    monkeypatch.setattr(cli_module, "run_market_scan", fake_run_market_scan)

    result = cli_module.main(
        [
            "market-scan",
            "--date",
            "2026-09-11",
            "--settings",
            str(settings_path),
            "--data-settings",
            str(data_settings_path),
            "--output-root",
            str(output_root),
        ]
    )

    assert result == 0
    assert universe_options == {
        "cache_directory": output_root / ".cache/stock-daily-report",
        "cache_ttl_seconds": data_settings.market_data.cache_ttl_seconds,
        "retries": 2,
        "retry_delay_seconds": 5,
    }
    assert calls == [
        (
            settings,
            universe_provider,
            history_service,
            REPORT_DATE,
            output_root,
            "a" * 64,
            index_provider,
        )
    ]
    assert capsys.readouterr().out == f"{artifact_path}\n"


def test_market_scan_cli_rejects_non_positive_max_batches(capsys):
    result = cli_module.main(
        [
            "market-scan",
            "--date",
            REPORT_DATE.isoformat(),
            "--resumable",
            "--max-batches",
            "0",
        ]
    )

    captured = capsys.readouterr()
    assert result == 1
    assert captured.err == "--max-batches must be a positive integer\n"


def test_market_scan_cli_resumes_existing_artifact_when_requested(
    monkeypatch, tmp_path, capsys
):
    settings = _scan_settings()
    data_settings = SimpleNamespace(market_data=MarketDataSettings())
    universe_provider = object()
    history_service = object()
    index_provider = object()
    artifact_path = tmp_path / "market-scans" / REPORT_DATE.isoformat() / "scan.json"
    artifact_path.parent.mkdir(parents=True)
    artifact_path.write_text("existing", encoding="utf-8")
    observed = {}

    monkeypatch.setattr(cli_module, "_current_market_date", lambda: REPORT_DATE)
    monkeypatch.setattr(cli_module, "load_market_scan_settings", lambda _path: settings)
    monkeypatch.setattr(cli_module, "load_settings", lambda _path: data_settings)
    monkeypatch.setattr(
        cli_module,
        "AkShareUniverseProvider",
        lambda **kwargs: universe_provider,
    )
    monkeypatch.setattr(
        cli_module,
        "IndexHistoryService",
        lambda *a, **k: index_provider,
        raising=False,
    )
    monkeypatch.setattr(
        cli_module,
        "market_scan_config_hash",
        lambda _scan, _data: "a" * 64,
    )
    monkeypatch.setattr(
        cli_module,
        "_existing_scan_artifact",
        lambda path, **_kwargs: path,
    )
    monkeypatch.setattr(
        cli_module,
        "build_market_data_service",
        lambda _settings, *, output_root: history_service,
    )

    from stock_daily_report.market_scan import resumable as resumable_module

    def fake_run_resumable_scan(
        configured_settings,
        configured_universe_provider,
        configured_history_provider,
        *,
        report_date,
        output_root,
        configuration_hash,
        index_provider,
        directory,
        max_batches,
        refresh_market_state,
    ):
        observed.update(
            settings=configured_settings,
            universe=configured_universe_provider,
            history=configured_history_provider,
            date=report_date,
            root=output_root,
            config=configuration_hash,
            index=index_provider,
            directory=directory,
            max_batches=max_batches,
        )
        return artifact_path

    monkeypatch.setattr(
        resumable_module,
        "run_resumable_scan",
        fake_run_resumable_scan,
    )

    result = cli_module.main(
        [
            "market-scan",
            "--date",
            REPORT_DATE.isoformat(),
            "--resumable",
            "--output-root",
            str(tmp_path),
        ]
    )

    assert result == 0
    assert observed == {
        "settings": settings,
        "universe": universe_provider,
        "history": history_service,
        "date": REPORT_DATE,
        "root": tmp_path,
        "config": "a" * 64,
        "index": index_provider,
        "directory": "market-scans",
        "max_batches": None,
    }
    assert capsys.readouterr().out == f"{artifact_path}\n"


def test_market_scan_cli_wires_index_provider_for_market_scope(
    monkeypatch, tmp_path, capsys
):
    settings = object()
    data_settings = SimpleNamespace(market_data=MarketDataSettings())
    universe_provider = object()
    history_service = object()
    index_provider = object()
    artifact_path = tmp_path / "market-scans" / "2026-09-11" / "scan.json"
    observed = {}

    monkeypatch.setattr(cli_module, "_current_market_date", lambda: REPORT_DATE)
    monkeypatch.setattr(cli_module, "load_market_scan_settings", lambda _path: settings)
    monkeypatch.setattr(cli_module, "load_settings", lambda _path: data_settings)
    monkeypatch.setattr(cli_module, "AkShareUniverseProvider", lambda **kwargs: universe_provider)
    monkeypatch.setattr(
        cli_module,
        "IndexHistoryService",
        lambda *a, **k: index_provider,
        raising=False,
    )
    monkeypatch.setattr(
        cli_module,
        "build_market_data_service",
        lambda _settings, *, output_root: history_service,
    )
    monkeypatch.setattr(
        cli_module,
        "market_scan_config_hash",
        lambda _scan, _data: "a" * 64,
    )

    def fake_run_market_scan(
        configured_settings,
        configured_universe_provider,
        configured_history_provider,
        *,
        report_date,
        output_root,
        configuration_hash,
        index_provider,
    ):
        observed.update(
            settings=configured_settings,
            universe=configured_universe_provider,
            history=configured_history_provider,
            date=report_date,
            root=output_root,
            config=configuration_hash,
            index=index_provider,
        )
        return artifact_path

    monkeypatch.setattr(cli_module, "run_market_scan", fake_run_market_scan)

    result = cli_module.main(
        [
            "market-scan",
            "--date",
            REPORT_DATE.isoformat(),
            "--output-root",
            str(tmp_path),
        ]
    )

    assert result == 0
    assert observed == {
        "settings": settings,
        "universe": universe_provider,
        "history": history_service,
        "date": REPORT_DATE,
        "root": tmp_path,
        "config": "a" * 64,
        "index": index_provider,
    }
    assert capsys.readouterr().out == f"{artifact_path}\n"


def test_market_scan_cli_rejects_backdated_live_scan_without_artifact(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.setattr(cli_module, "_current_market_date", lambda: REPORT_DATE, raising=False)
    monkeypatch.setattr(
        cli_module,
        "load_market_scan_settings",
        lambda _path: _scan_settings(),
    )
    monkeypatch.setattr(
        cli_module,
        "run_market_scan",
        lambda *_args, **_kwargs: pytest.fail("backdated scan must not run"),
    )

    result = cli_module.main(
        [
            "market-scan",
            "--date",
            "2026-09-10",
            "--output-root",
            str(tmp_path),
        ]
    )

    captured = capsys.readouterr()
    assert result == 1
    assert (
        captured.err
        == "Live market scans only support the current Asia/Shanghai date "
        "2026-09-11; requested 2026-09-10.\n"
    )
    assert not (tmp_path / "market-scans").exists()


def test_market_scan_cli_uses_configured_fallback_and_report_date(
    monkeypatch, tmp_path, capsys
):
    class UnavailableProvider:
        name = "akshare"

        def get_daily_bars(self, code, *, start=None, end=None):
            del code, start, end
            raise ProviderAvailabilityError("akshare", "network_error", "offline")

    class FallbackProvider:
        name = "sina"

        def get_daily_bars(self, code, *, start=None, end=None):
            del code, start
            return [
                DailyBar(
                    trade_date=end,
                    open=10.0,
                    high=11.0,
                    low=9.0,
                    close=10.5,
                    volume=1_000.0,
                    amount=10_500.0,
                    turnover_rate=0.5,
                    adjustment_mode="qfq",
                    provider_name="sina",
                    source_timestamp=datetime(2026, 9, 11, 8, 0, tzinfo=UTC),
                )
            ]

    project_root = Path(__file__).parents[1]
    configured = load_settings(project_root / "config" / "settings.yaml")
    configured = configured.model_copy(
        update={
            "market_data": configured.market_data.model_copy(
                update={
                    "cache_directory": str(tmp_path / "cache"),
                    "minimum_history_bars": 1,
                    "max_completed_trading_day_lag": 0,
                }
            )
        }
    )
    artifact_path = tmp_path / "market-scans" / REPORT_DATE.isoformat() / "scan.json"
    observed = {}

    monkeypatch.setattr(cli_module, "_current_market_date", lambda: REPORT_DATE, raising=False)
    monkeypatch.setattr(
        cli_module,
        "load_market_scan_settings",
        lambda _path: _scan_settings(),
    )
    monkeypatch.setattr(cli_module, "load_settings", lambda _path: configured)
    monkeypatch.setattr(cli_module, "AkShareUniverseProvider", lambda **kwargs: object())
    monkeypatch.setattr(
        pipeline_module,
        "AkShareMarketDataProvider",
        lambda **_kwargs: UnavailableProvider(),
    )
    monkeypatch.setattr(
        pipeline_module,
        "SinaMarketDataProvider",
        lambda **_kwargs: FallbackProvider(),
    )

    def fake_run_market_scan(
        _settings,
        _universe_provider,
        history_provider,
        *,
        report_date,
        output_root,
        configuration_hash,
        index_provider,
    ):
        assert index_provider is not None
        assert isinstance(history_provider, MarketDataService)
        fetched = history_provider.fetch(
            "600519",
            end=report_date,
            as_of=report_date,
        )
        observed["provider_name"] = fetched.provider_name
        observed["as_of"] = fetched.quality.as_of
        observed["configuration_hash"] = configuration_hash
        assert output_root == tmp_path
        return artifact_path

    monkeypatch.setattr(cli_module, "run_market_scan", fake_run_market_scan)

    result = cli_module.main(
        [
            "market-scan",
            "--date",
            REPORT_DATE.isoformat(),
            "--output-root",
            str(tmp_path),
        ]
    )

    assert result == 0
    assert observed == {
        "provider_name": "sina",
        "as_of": REPORT_DATE,
        "configuration_hash": _scan_config_hash(_scan_settings(), configured),
    }
    assert capsys.readouterr().out == f"{artifact_path}\n"


def test_market_scan_cli_rejects_invalid_existing_artifact(
    monkeypatch, tmp_path, capsys
):
    artifact_path = tmp_path / "market-scans" / REPORT_DATE.isoformat() / "scan.json"
    artifact_path.parent.mkdir(parents=True)
    artifact_path.write_text("{not-json", encoding="utf-8")

    monkeypatch.setattr(cli_module, "_current_market_date", lambda: REPORT_DATE, raising=False)
    monkeypatch.setattr(cli_module, "load_market_scan_settings", lambda _path: _scan_settings())
    monkeypatch.setattr(
        cli_module,
        "run_market_scan",
        lambda *_args, **_kwargs: pytest.fail("invalid artifact must not be reused"),
    )

    result = cli_module.main(
        [
            "market-scan",
            "--date",
            REPORT_DATE.isoformat(),
            "--output-root",
            str(tmp_path),
        ]
    )

    captured = capsys.readouterr()
    assert result == 1
    assert "must be valid JSON" in captured.err
    assert "Traceback" not in captured.err


def test_market_scan_cli_reuses_valid_backdated_artifact(
    monkeypatch, tmp_path, capsys
):
    settings = _scan_settings()
    data_settings = load_settings(
        Path(__file__).parents[1] / "config" / "settings.yaml"
    )
    artifact = _empty_artifact(
        report_date=date(2026, 9, 10),
        config_hash=_scan_config_hash(settings, data_settings),
    )
    artifact_path = write_scan_artifact(tmp_path, artifact)

    monkeypatch.setattr(cli_module, "_current_market_date", lambda: REPORT_DATE)
    monkeypatch.setattr(cli_module, "load_market_scan_settings", lambda _path: settings)
    monkeypatch.setattr(
        cli_module,
        "load_settings",
        lambda _path: data_settings,
    )
    monkeypatch.setattr(
        cli_module,
        "run_market_scan",
        lambda *_args, **_kwargs: pytest.fail("reuse must not run a live scan"),
    )

    result = cli_module.main(
        [
            "market-scan",
            "--date",
            "2026-09-10",
            "--output-root",
            str(tmp_path),
        ]
    )

    assert result == 0
    assert capsys.readouterr().out == f"{artifact_path}\n"


def test_market_scan_cli_does_not_reuse_preclose_archive(monkeypatch, tmp_path, capsys):
    settings = _scan_settings()
    settings_path = Path(__file__).parents[1] / "config" / "settings.yaml"
    monkeypatch.setattr(cli_module, "load_market_scan_settings", lambda _path: settings)
    artifact = _empty_artifact(
        report_date=REPORT_DATE,
        config_hash=_scan_config_hash(settings, load_settings(settings_path)),
    ).model_copy(update={"generated_at": datetime(2026, 9, 11, 6, tzinfo=UTC)})
    path = write_scan_artifact(tmp_path, artifact)
    original = path.read_bytes()

    assert cli_module.main([
        "market-scan", "--date", str(REPORT_DATE), "--output-root", str(tmp_path),
    ]) == 1
    assert "not a close scan" in capsys.readouterr().err
    assert path.read_bytes() == original


def test_market_scan_cli_rejects_reuse_after_data_settings_change(
    monkeypatch, tmp_path, capsys
):
    settings = _scan_settings()
    baseline = load_settings(Path(__file__).parents[1] / "config" / "settings.yaml")
    artifact = _empty_artifact(
        report_date=REPORT_DATE,
        config_hash=_scan_config_hash(settings, baseline),
    )
    write_scan_artifact(tmp_path, artifact)
    configured = baseline.model_copy(
        update={
            "market_data": baseline.market_data.model_copy(
                update={"fallback_provider": "fixture"}
            )
        }
    )

    monkeypatch.setattr(cli_module, "_current_market_date", lambda: REPORT_DATE)
    monkeypatch.setattr(cli_module, "load_market_scan_settings", lambda _path: settings)
    monkeypatch.setattr(cli_module, "load_settings", lambda _path: configured)
    monkeypatch.setattr(
        cli_module,
        "run_market_scan",
        lambda *_args, **_kwargs: pytest.fail("mismatched artifact must not be reused"),
    )

    result = cli_module.main(
        [
            "market-scan",
            "--date",
            REPORT_DATE.isoformat(),
            "--output-root",
            str(tmp_path),
        ]
    )

    captured = capsys.readouterr()
    assert result == 1
    assert "configuration does not match" in captured.err


@pytest.mark.parametrize("scope", ["market", "watchlist"])
def test_resumable_cli_rebuilds_same_date_artifact_after_config_change(
    monkeypatch, tmp_path, capsys, scope
):
    from stock_daily_report.market_scan import resumable

    settings = _scan_settings()
    data_settings = load_settings(
        Path(__file__).parents[1] / "config" / "settings.yaml"
    )
    directory = "market-scans" if scope == "market" else "watchlist-scans"
    old = _empty_artifact(report_date=REPORT_DATE, config_hash="f" * 64)
    path = write_scan_artifact(tmp_path, old, directory=directory)
    before = path.read_bytes()
    calls = []
    monkeypatch.setattr(cli_module, "_current_market_date", lambda: REPORT_DATE)
    monkeypatch.setattr(cli_module, "load_market_scan_settings", lambda _: settings)
    monkeypatch.setattr(cli_module, "load_settings", lambda _: data_settings)
    monkeypatch.setattr(cli_module, "build_market_data_service", lambda *a, **k: object())

    def rebuild(*args, **kwargs):
        calls.append(kwargs)
        assert path.read_bytes() == before
        return path

    monkeypatch.setattr(resumable, "run_resumable_scan", rebuild)
    result = cli_module.main([
        "market-scan", "--date", REPORT_DATE.isoformat(),
        "--scope", scope, "--resumable", "--output-root", str(tmp_path),
    ])

    assert result == 0
    assert calls[0]["configuration_hash"] == _scan_config_hash(settings, data_settings)
    assert calls[0]["directory"] == directory
    assert "configuration changed" in capsys.readouterr().err


@pytest.mark.parametrize("invalid", ["date", "rule", "json", "identity"])
def test_resumable_does_not_bypass_invalid_artifact_checks(
    monkeypatch, tmp_path, capsys, invalid
):
    from stock_daily_report.market_scan import resumable

    settings = _scan_settings()
    data_settings = load_settings(
        Path(__file__).parents[1] / "config" / "settings.yaml"
    )
    artifact = _empty_artifact(
        report_date=REPORT_DATE, config_hash="f" * 64,
        market_state=_unavailable_market_state() if invalid == "identity" else None,
        market_state_identity="f" * 64 if invalid == "identity" else None,
    )
    document = artifact.model_dump(mode="json")
    if invalid == "date":
        document["report_date"] = "2026-09-10"
    elif invalid == "rule":
        document["rule_version"] = "unrecognized-v2"
    path = tmp_path / "market-scans" / REPORT_DATE.isoformat() / "scan.json"
    path.parent.mkdir(parents=True)
    path.write_text("broken" if invalid == "json" else json.dumps(document))
    before = path.read_bytes()
    monkeypatch.setattr(cli_module, "_current_market_date", lambda: REPORT_DATE)
    monkeypatch.setattr(cli_module, "load_market_scan_settings", lambda _: settings)
    monkeypatch.setattr(cli_module, "load_settings", lambda _: data_settings)
    monkeypatch.setattr(
        resumable, "run_resumable_scan",
        lambda *a, **k: pytest.fail("invalid artifact must stop before rebuilding"),
    )

    assert cli_module.main([
        "market-scan", "--date", REPORT_DATE.isoformat(),
        "--resumable", "--output-root", str(tmp_path),
    ]) == 1
    assert path.read_bytes() == before
    assert "Traceback" not in capsys.readouterr().err


def test_market_scan_cli_rejects_wrong_market_state_identity(
    monkeypatch, tmp_path, capsys
):
    settings = _scan_settings()
    data_settings = load_settings(
        Path(__file__).parents[1] / "config" / "settings.yaml"
    )
    artifact = _empty_artifact(
        report_date=REPORT_DATE,
        config_hash=_scan_config_hash(settings, data_settings),
        market_state=_unavailable_market_state(),
        market_state_identity="f" * 64,
    )
    artifact_path = tmp_path / "market-scans" / REPORT_DATE.isoformat() / "scan.json"
    artifact_path.parent.mkdir(parents=True)
    artifact_path.write_text(artifact.model_dump_json(), encoding="utf-8")

    monkeypatch.setattr(cli_module, "_current_market_date", lambda: REPORT_DATE)
    monkeypatch.setattr(cli_module, "load_market_scan_settings", lambda _path: settings)
    monkeypatch.setattr(cli_module, "load_settings", lambda _path: data_settings)
    monkeypatch.setattr(
        cli_module,
        "run_market_scan",
        lambda *_args, **_kwargs: pytest.fail("mismatched artifact must not be reused"),
    )

    result = cli_module.main(
        [
            "market-scan",
            "--date",
            REPORT_DATE.isoformat(),
            "--output-root",
            str(tmp_path),
        ]
    )

    captured = capsys.readouterr()
    assert result == 1
    assert "Invalid market-state identity" in captured.err
    assert "does not match the canonical" in captured.err
    assert "Traceback" not in captured.err


@pytest.mark.parametrize(
    ("artifact_date", "config_hash", "message"),
    [
        (date(2026, 9, 10), None, "report_date does not match requested date"),
        (REPORT_DATE, "f" * 64, "configuration does not match"),
    ],
)
def test_market_scan_cli_rejects_mismatched_existing_artifact(
    monkeypatch,
    tmp_path,
    capsys,
    artifact_date,
    config_hash,
    message,
):
    settings = _scan_settings()
    artifact = _empty_artifact(
        report_date=artifact_date,
        config_hash=config_hash or _scan_config_hash(settings),
    )
    artifact_path = tmp_path / "market-scans" / REPORT_DATE.isoformat() / "scan.json"
    artifact_path.parent.mkdir(parents=True)
    artifact_path.write_text(artifact.model_dump_json(), encoding="utf-8")

    monkeypatch.setattr(cli_module, "_current_market_date", lambda: REPORT_DATE, raising=False)
    monkeypatch.setattr(cli_module, "load_market_scan_settings", lambda _path: settings)
    monkeypatch.setattr(
        cli_module,
        "run_market_scan",
        lambda *_args, **_kwargs: pytest.fail("mismatched artifact must not be reused"),
    )

    result = cli_module.main(
        [
            "market-scan",
            "--date",
            REPORT_DATE.isoformat(),
            "--output-root",
            str(tmp_path),
        ]
    )

    captured = capsys.readouterr()
    assert result == 1
    assert message in captured.err
    assert "Traceback" not in captured.err


def test_market_scan_cli_reports_invalid_output_root_without_traceback(
    monkeypatch, tmp_path, capsys
):
    settings = _scan_settings()
    data_settings = SimpleNamespace(market_data=MarketDataSettings())
    invalid_root = tmp_path / "not-a-directory"
    invalid_root.write_text("occupied", encoding="utf-8")
    artifact = _empty_artifact(
        report_date=REPORT_DATE,
        config_hash=_scan_config_hash(settings),
    )

    monkeypatch.setattr(cli_module, "_current_market_date", lambda: REPORT_DATE)
    monkeypatch.setattr(cli_module, "load_market_scan_settings", lambda _path: settings)
    monkeypatch.setattr(cli_module, "load_settings", lambda _path: data_settings)
    monkeypatch.setattr(
        cli_module,
        "market_scan_config_hash",
        lambda configured_scan, configured_data: (
            "a" * 64
            if configured_scan is settings and configured_data is data_settings.market_data
            else pytest.fail("unexpected configuration hash inputs")
        ),
    )
    monkeypatch.setattr(cli_module, "AkShareUniverseProvider", lambda **kwargs: object())
    monkeypatch.setattr(
        cli_module,
        "build_market_data_service",
        lambda configured, *, output_root: (
            object()
            if configured is data_settings and output_root == invalid_root
            else pytest.fail("unexpected service configuration")
        ),
    )
    monkeypatch.setattr(
        cli_module,
        "run_market_scan",
        lambda *_args, **_kwargs: write_scan_artifact(invalid_root, artifact),
    )

    result = cli_module.main(
        [
            "market-scan",
            "--date",
            REPORT_DATE.isoformat(),
            "--output-root",
            str(invalid_root),
        ]
    )

    captured = capsys.readouterr()
    assert result == 1
    assert "Could not persist market scan artifact" in captured.err
    assert "Traceback" not in captured.err


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (ConfigurationError("Invalid market scan configuration"), "Invalid market"),
        (
            ProviderAvailabilityError("akshare", "network_error", "offline"),
            "akshare[network_error]: offline",
        ),
    ],
)
def test_market_scan_cli_reports_expected_failures_without_traceback(
    monkeypatch, capsys, error, message
):
    monkeypatch.setattr(
        cli_module,
        "load_market_scan_settings",
        lambda _path: (_ for _ in ()).throw(error),
    )

    result = cli_module.main(["market-scan", "--date", "2026-09-11"])

    captured = capsys.readouterr()
    assert result == 1
    assert message in captured.err
    assert "Traceback" not in captured.err


def test_market_scan_cli_reports_sina_decode_failure_without_traceback(
    monkeypatch, tmp_path, capsys
):
    json_decode_error = pytest.importorskip(
        "akshare.utils.demjson"
    ).JSONDecodeError("rate-limit HTML")
    settings = object()
    data_settings = SimpleNamespace(market_data=MarketDataSettings())
    provider = AkShareUniverseProvider(
        fetcher=lambda: (_ for _ in ()).throw(OSError("eastmoney offline")),
        fallback_fetcher=lambda: (_ for _ in ()).throw(json_decode_error),
    )

    monkeypatch.setattr(cli_module, "_current_market_date", lambda: REPORT_DATE)
    monkeypatch.setattr(
        cli_module, "load_market_scan_settings", lambda _path: settings
    )
    monkeypatch.setattr(cli_module, "load_settings", lambda _path: data_settings)
    monkeypatch.setattr(cli_module, "AkShareUniverseProvider", lambda **kwargs: provider)
    monkeypatch.setattr(
        cli_module,
        "build_market_data_service",
        lambda configured, *, output_root: (
            object()
            if configured is data_settings and output_root == tmp_path
            else pytest.fail("unexpected service configuration")
        ),
    )
    monkeypatch.setattr(
        cli_module,
        "market_scan_config_hash",
        lambda configured_scan, configured_data: (
            "a" * 64
            if configured_scan is settings
            and configured_data is data_settings.market_data
            else pytest.fail("unexpected configuration hash inputs")
        ),
    )
    monkeypatch.setattr(
        cli_module,
        "run_market_scan",
        lambda _settings, universe, _history, **_kwargs: universe.get_quotes(),
    )

    result = cli_module.main(
        [
            "market-scan",
            "--date",
            REPORT_DATE.isoformat(),
            "--output-root",
            str(tmp_path),
        ]
    )

    captured = capsys.readouterr()
    assert result == 1
    assert "all_endpoints_unavailable" in captured.err
    assert "stock_zh_a_spot_em" in captured.err
    assert "eastmoney offline" in captured.err
    assert "stock_zh_a_spot" in captured.err
    assert "invalid_remote_response" in captured.err
    assert "Traceback" not in captured.err
