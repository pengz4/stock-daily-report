# Stock Daily Report

An auditable, rule-first A-share daily research report. The pipeline validates
market data, writes immutable input snapshots, computes deterministic technical
and simplified Chan-structure observations, and publishes JSON, Markdown, and
HTML artifacts. It does not place orders or provide investment advice.

## 本地持仓版日报

在 `config/holdings.yaml` 手工维护股数（不连接券商）。示例仅演示格式：

```yaml
holdings:
  - {code: "000001", quantity: 100, name: 平安银行}
  - {code: "600519", quantity: 0}
```

代码必须为加引号的六位字符串，股数为非负整数，名称选填。清仓填 0 或删除该行；
全部空仓写 `holdings: []`。重复代码或无效配置会终止生成。收盘后在项目目录执行：

```bash
PYTHONPATH=src python3 -m stock_daily_report.cli daily \
  --date "$(TZ=Asia/Shanghai date +%F)" --holdings config/holdings.yaml
```

命令打印 HTML 路径。持仓自动纳入深度分析，包括自选池外股票；不会修改自选配置。
只对持仓提示卖点，只对未持仓提示买点。未传 `--holdings` 时不读取清单、不按持仓过滤。
私有输出在 `.private/`，包含持仓代码但不保存数量，不发通知，不发布到 Pages。
请勿分享该目录。回测使用 `.private/reports`，复盘输出也请保存在 `.private/` 下。
清单是当前状态，勿用今天的持仓覆盖历史日报。

## 收盘计划与复盘（next-open-v1）

北京时间报告日 15:30 后，只用当日收盘后取到且通过质量检查的深度分析日线。
扫描前 20 名之外，需持续观察的持仓请在 `config/watchlist.yaml` 标 `priority: core`。
没有持仓数据，卖点是已有持仓的复核提示，不是做空或止损指令。

- 偏强、无风险标记且收盘 > MA20 > MA60：买点为 MA20 到 min(收盘, MA20 × 1.01)。
- 偏弱或风险升高且收盘 < MA20：卖点为收盘到 min(MA20, 收盘 × 1.01)。
  上下界向区间内取整至分，只判断下个交易日开盘，不用盘中高低价猜成交。
- 板块使用自选池主题白名单（`report/closing.py` 的 `THEMES`），不是全市场行业。
  全池和主题行情覆盖均须至少 70%，每组至少 3 只。优先展示上涨占比 ≥60%、
  涨跌幅中位数在 (0,3%] 且高于全池中位数至少 0.5 个百分点的分组。

`reports/YYYY-MM-DD/report.json` 的 `closing_plan` 随日报存档。复盘只读取
已保存的提示，不拿新规则重算旧报告。准备完整交易所日历（每行一个 YYYY-MM-DD，
升序，包含信号日到最后已收盘日，不要用可能缺日的报告目录代替）以及同口径
`bars/六位代码.csv`（列见 `fixtures/bars/600519.csv`，包括信号日）。

```bash
PYTHONPATH=src python -m stock_daily_report.backtest.closing reports sessions.txt bars > review.json
```

按买卖方向分别统计信号数、触发数与可评分样本命中率。T+1 开盘落入区间后，
T+5 收盘相对该开盘上涨算买点命中、下跌算卖点命中，走平不命中。停牌及一字日、
区间外、未到期、缺数据、复权基准变化分开列出，不计入命中率；无可评分样本为 null。
这是重叠信号的方向统计，不代表可成交收益，不计费用、仓位和滑点，不评估板块收益。
阈值是待验证假设，不是经优化的参数。旧版无信号报告跳过。

## Local run

```bash
python -m pip install -r requirements.lock
python -m pip install --no-deps -e .
stock-daily-report daily --date 2026-09-04 --output-root .
```

The production configuration uses AkShare/Eastmoney with an AkShare/Sina fallback.
Use `--fixture-directory` for an offline run with fixture CSV files.

History requests are spaced at least one second apart per provider, shared
across processes using the same cache directory. An availability failure pauses
new history requests to that provider for 15 seconds; the independent fallback
is still available. Invalid data is not silently replaced with fallback data.
Resumable scans back off for 2 and 4 seconds before retrying availability
failures, rather than immediately repeating requests. Provider timeouts and
schema errors are retained for diagnosis instead of immediately retried.

The scanner uses four history workers. Queued symbols do not consume their
per-symbol fetch timeout. Resumable scans checkpoint every 100 candidates by
default (or fewer when the candidate batch limit is smaller), so runner
interruption does not discard an entire full-market scan.
Successful responses are cached for six hours, and a
valid cached fallback is reused before making another primary-provider request.
The daily and scan workflows share same-date response caches through Actions
cache; locks, request cooldown state, and publication recovery journals are not
uploaded. Existing history-writer concurrency groups serialize these jobs.
History writers and the daily Pages lifecycle use `queue: max`, retaining up to
100 pending jobs or runs per group instead of replacing an older pending request.
When a group reaches that limit, GitHub cancels additional requests.
Cache reuse is best effort, subject to Actions cache availability and TTL.

Completed market scans emit one `[market-scan] provider_metrics=<JSON>` summary
to the workflow log. It reports stock-history network attempts, cache hits,
fallback and resumable-fetch retries, failures/failure rate, and
average/maximum request latency by provider. Retry counts exclude retries
internal to a provider client. A timed-out or forcibly terminated request may
not return per-provider timing telemetry.

Both scan scopes also share a full-universe snapshot after 15:30 Shanghai time.
The snapshot is cached only after the provider's existing completeness checks,
before watchlist filtering, and is validated for schema, digest, count, unique
codes, market identifiers, and quote date when reused. Intraday snapshots and
previous-day snapshots are not reused. Universe availability failures get at
most three attempts, with 5- and 10-second backoff; schema and completeness
errors fail immediately. If both upstreams stay unavailable and no valid
snapshot exists, the scan fails explicitly rather than publishing stale quotes.

This does not append yesterday's forward-adjusted prices to today's history:
each uncached request still retrieves a consistent adjusted series. Cross-day
incremental history requires separate raw-price and corporate-action storage.
These controls reduce avoidable traffic; they cannot guarantee that an upstream
service will accept requests from every network or runner.

## Full-market scan

```bash
stock-daily-report market-scan \
  --date "$(TZ=Asia/Shanghai date +%F)" \
  --settings config/market_scan.yaml \
  --data-settings config/settings.yaml \
  --output-root .
```

Live universe quotes are current-only. Both scan scopes require the current
Asia/Shanghai trading date at or after 15:00, and rank only histories ending
on that date. Backdated requests cannot create an artifact. The exchange
calendar in `market_scan/session.py` records the published 2026 and 2027
closures; extend it when the next official schedule is published.
Existing artifacts are validated before reuse or display. A same-day
resumable run can replace an invalid closing scan after rebuilding both
rankings, with the original saved under `scan-archive/`.

The full-market Actions job stops the scanner after 100 minutes to leave time
within its 120-minute limit to persist the last completed batch. Its summary
distinguishes usable closing rankings from incomplete or unusable output.
Same-day resumable runs can pick up the saved checkpoint.

When an Actions run restores `scan.json` from `reports-history`, an artifact
created with old data or scan settings cannot be reused as current output.
Without `--resumable`, this deliberately fails with
`Existing market scan artifact configuration does not match`.
For a current-date `--resumable` run, a configuration-hash change instead logs
the old/new hashes and rebuilds the scan. The old artifact stays in place until
the replacement is successfully published; invalid schema, embedded dates,
rule versions, and market-state identities still fail validation.
Checkpoints are also bound to the full configuration hash when supplied, so
changes to data-provider or quality settings archive old progress rather than
relabeling its results. The first run after this checkpoint-identity update
rebuilds legacy progress once. This fixes the pre-fetch failure in Actions run
`39273289224`; it is separate from upstream connection/response failures.

Index market-state history uses a dedicated Sina HTTPS daily-price source for
the five configured indices, with explicit exchange-qualified index symbols,
one transport retry, a 20-second read timeout, and validated same-date
after-close caching for six hours. Eastmoney/AkShare remains the availability
fallback. Index calculations only need dated closing prices: the price-only
index model does not fabricate missing amount/turnover fields or relax the
stock-history quality contract. Empty, duplicate, non-finite, and stale index
responses fail explicitly.

Unpublished checkpoints retry incomplete index observations on resumption.
Published observations remain immutable by default. To repair a published
incomplete market state, dispatch the market-scan workflow with
`refresh_market_state=true` (CLI: `--resumable --refresh-market-state`).
The repair must produce a fully available market state with unchanged scan
configuration and valid canonical identities; the original `scan.json` is
archived under the date's `scan-archive/` before atomic replacement. Failed
repairs leave the published artifact unchanged. Healthy published observations
are not silently refreshed. Actions summaries list actual index availability
and latest dates rather than treating a green workflow as proof of complete
index coverage.

## CSI300 ETF tracker

The daily report's market panel includes **沪深300 ETF市值占比**, a
national-team observation **proxy, not attributed national-team holdings**.
The fixed basket is `510300`, `510310`, `510330`, and `159919`; it does not
silently reselect today's largest funds.

```bash
stock-daily-report etf-tracker --date "$(TZ=Asia/Shanghai date +%F)" --output-root .
# Then run the normal daily command to include the saved observation.
```

The numerator is the sum of **closing price × latest quoted fund shares**,
in CNY. This is a market-value size proxy, **not NAV-based assets under
management**. The denominator is the sum of the 300 constituents' circulating
market capitalizations, **not CSI's adjusted free-float capitalization**.
Neither the ratio nor changes in the quoted shares identify the owner,
prove primary-market subscriptions, or imply national-team buying/selling.
Quote vendors may update share counts later than prices. Distributions,
share conversions, premiums/discounts, index rebalances, and circulating-share
changes can all affect comparisons.

Sources and gates:

- [CSI official constituent file](https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/file/autofile/cons/000300cons.xls):
  exactly 300 distinct securities with one shared effective date no later than
  the report date. CSI constituent files are effective on rebalance dates, not
  republished every trading day; both dates are retained separately.
- Eastmoney `https://push2.eastmoney.com/api/qt/ulist.np/get`: `f2` price in
  CNY, `f38` latest shares in units, `f21` circulating market value in CNY,
  and `f124` quote timestamp. No inferred shares from turnover or trading volume.
- New live captures require the current Asia/Shanghai weekday after 15:10.
  All 304 quote timestamps must be same-date, at/after 15:00, and no later than
  capture time. Missing/suspended/stale quotes or a late constituent file
  suppress the entire ratio rather than produce a partial denominator.
  A later manual rerun can collect data once all sources are ready.
- Requests have 15-second timeouts and at most three attempts with 1- and
  2-second backoff. Connection/response-read failures and HTTP 408, 500, 502,
  503, and 504 are retried; permanent client errors fail immediately.
  Failures identify the source and host without logging query parameters.
  Live source availability and update times are not guaranteed.

Validated inputs are stored immutably with a SHA-256 digest under
`etf-tracker/YYYY-MM-DD/input.json`. Existing valid captures can be reused
offline, including past dates; current quotes are never relabeled as history.
History begins with the first successful capture, not a synthetic backfill.
The scheduled workflow restores and persists these inputs on `reports-history`
**before** generating the stock report, so a later stock-provider outage does
not discard a valid observation. Raw inputs are not published to Pages.
Capture failure does not block the daily stock report, which shows an explicit
unavailable state.

JSON/HTML embed up to 252 valid observations; Markdown shows the latest 20.
All daily input files remain retained. Ratio changes are in **percentage points**,
and per-fund share changes compare with the **previous valid observation date**,
not necessarily the previous trading day. The report flags changed constituent
membership and skipped corrupt historical inputs. A same-date report is
regenerated if its tracker payload no longer matches the persisted inputs.

## Notifications

Enable one or both channels in `config/settings.yaml`:

```yaml
notifications:
  enabled_channels: [wecom, feishu]
  timeout_seconds: 10
  max_attempts: 3
```

Webhook URLs are runtime secrets, not configuration values:

| Name | Type | Required when |
| --- | --- | --- |
| `WECOM_WEBHOOK_URL` | Actions secret | `wecom` is enabled |
| `FEISHU_WEBHOOK_URL` | Actions secret | `feishu` is enabled |
| `FEISHU_WEBHOOK_SECRET` | Actions secret | `feishu` has signature verification enabled |
| `REPORT_BASE_URL` | Actions variable | notifications are enabled |

The scheduled workflow generates the report, deploys GitHub Pages, and sends
the summary only after deployment succeeds. Reports and input snapshots are
also retained on the `reports-history` branch, while snapshots are excluded
from the Pages artifact. Run `stock-daily-report notify` locally to send an
already published `report.json`.

## Structural backtest

Run the versioned, execution-aware comparison offline with the committed
fixture data:

```bash
stock-daily-report backtest \
  --settings config/backtest.yaml \
  --watchlist config/watchlist.yaml \
  --fixture-directory fixtures/bars \
  --output-root .
```

The backtest replays both `simplified-v1` and `strict-v1` one bar at a time,
then records structural agreement and long-only execution metrics under
`reports/backtests/YYYY-MM-DD/report.json`. It models commission, slippage,
daily price limits, suspensions, fixed holding horizons, and a configured
out-of-sample split. Results below the configured minimum sample count are
marked `not_enough_evidence`; they are research diagnostics, not return
guarantees or trading instructions. GitHub Actions runs this separately from
the daily report workflow and uploads the report as an artifact.

## GitHub Actions

Pull requests targeting `master` run Ruff and the full pytest suite.
The workflow runs at 16:30 China Standard Time on Monday-Friday and supports
`workflow_dispatch` with an optional `report_date`. Configure GitHub Pages
with the Actions deployment source before the first scheduled run.
CI development tools are pinned in `requirements-dev.lock`; local CI-equivalent
checks are `ruff check .` and `pytest -q`.
