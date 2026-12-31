"""Safe, validated loaders for version-controlled YAML configuration."""

from pathlib import Path
from typing import TypeVar

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from stock_daily_report.models import (
    BacktestSettings,
    MarketScanSettings,
    NonEmptyString,
    Settings,
    Watchlist,
    WatchlistStock,
)

ConfigModel = TypeVar("ConfigModel", bound=BaseModel)


class ConfigurationError(ValueError):
    """Raised when a configuration document cannot be safely validated."""


def _read_yaml_mapping(path: str | Path) -> dict[str, object]:
    config_path = Path(path)
    try:
        document = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise ConfigurationError(f"Configuration file not found: {config_path}") from error
    except UnicodeDecodeError as error:
        raise ConfigurationError(
            f"Configuration file must be valid UTF-8: {config_path}"
        ) from error
    except OSError as error:
        raise ConfigurationError(
            f"Could not read configuration file: {config_path}"
        ) from error
    except yaml.YAMLError as error:
        raise ConfigurationError(f"Invalid YAML in configuration file: {config_path}") from error

    if document is None:
        raise ConfigurationError(f"Configuration file is empty: {config_path}")
    if not isinstance(document, dict):
        raise ConfigurationError(
            f"Configuration top-level YAML value must be a mapping: {config_path}"
        )
    return document


def _load_model(path: str | Path, model: type[ConfigModel], label: str) -> ConfigModel:
    document = _read_yaml_mapping(path)
    try:
        return model.model_validate(document)
    except ValidationError as error:
        raise ConfigurationError(
            f"Invalid {label} configuration: {error}"
        ) from error


def load_watchlist(path: str | Path) -> Watchlist:
    """Load and validate a YAML watchlist from a UTF-8 file."""

    return _load_model(path, Watchlist, "watchlist")


class _Holding(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    code: str
    quantity: int = Field(strict=True, ge=0)
    name: NonEmptyString | None = None


def apply_holdings(
    path: str | Path, watchlist: Watchlist
) -> tuple[Watchlist, frozenset[str]]:
    document = _read_yaml_mapping(path)
    if set(document) != {"holdings"} or not isinstance(document["holdings"], list):
        raise ConfigurationError("Expected a holdings list (use holdings: [] for cash)")
    active = {}
    seen = set()
    for index, raw in enumerate(document["holdings"], 1):
        try:
            row = _Holding.model_validate(raw)
            stock = WatchlistStock(code=row.code, name=row.name or row.code)
        except ValidationError:
            raise ConfigurationError(
                f"Invalid holdings row {index}: check code, name and quantity"
            ) from None
        if row.code in seen:
            raise ConfigurationError(f"Duplicate code in holdings row {index}")
        seen.add(row.code)
        if row.quantity:
            active[row.code] = stock
    stocks = {stock.code: stock for stock in watchlist.stocks}
    for code, stock in active.items():
        stocks.setdefault(code, stock)
    return Watchlist(stocks=list(stocks.values())), frozenset(active)


def load_settings(path: str | Path) -> Settings:
    """Load and validate YAML settings from a UTF-8 file."""

    return _load_model(path, Settings, "settings")


def load_backtest_settings(path: str | Path) -> BacktestSettings:
    """Load and validate execution-aware backtest assumptions."""

    return _load_model(path, BacktestSettings, "backtest")


def load_market_scan_settings(path: str | Path) -> MarketScanSettings:
    """Load and validate versioned full-market scan settings."""

    return _load_model(path, MarketScanSettings, "market scan")
