# algorithmic-trading-system-test-harness

An offline test harness for a once-a-day ("swing") futures trading system: how do you test a trading bot you are afraid to run?

> Status: engineering exercise. Everything here runs against fakes. No real broker, account or market-data feed was ever connected to this code. Nothing in it is trading advice, and no strategy in it is claimed to have an edge.

## Why this exists

A trading bot fails in boring ways: a duplicate order after a reconnect, a position with no stop, a restart in the middle of a contract roll, a clock that is off by an hour around a daylight-saving change.
You cannot afford to learn about those with real money. This harness makes each failure mode a repeatable, deterministic test.

[YOUR EXPERIENCE: Why did you build this, and what happened (or nearly happened) that made you care about testing the plumbing before any strategy? One or two concrete moments are worth more than a paragraph of motivation.]

## What is in it

The package is `tradingharness/` (Python; it imports only the standard library, numpy, pandas, tzdata and itself). Module map:

| piece | module(s) | what it gives you |
|---|---|---|
| Order model | `orders`, `types`, `bar_types` | order, fill, bracket and event objects shared by every broker implementation; client order ids make submission idempotent |
| Broker interface and fakes | `broker`, `fake_broker`, `simbroker`, `fake_live_broker` | a `Protocol` for a broker; a deterministic in-process fake with pending orders, brackets, partial fills, gap fills and injectable failures such as disconnects |
| Conformance suite | `tests/conformance.py`, `tests/test_conformance.py` | one test suite that any broker implementation must pass, plus mutation tests: deliberately broken brokers that the suite must catch |
| Intent ledger and reconciler | `ledger` | write down what you intend to hold before you act, then reconcile against what the broker reports |
| Stops and guard | `stops`, `guard` | server-side (resting at the broker) stop management that only tightens; loss and drawdown halts; a kill latch that survives a restart |
| Roll and calendar | `roll`, `cme_calendar`, `trading_calendar`, `session_calendar`, `clock`, `timeutil` | a resumable roll scheduler, an exchange calendar (holidays, early closes), injected clocks and integer UTC/Eastern time arithmetic |
| Sizing and fees | `sizing`, `fees`, `friction_model`, `instruments` | small-account position sizing, a fee-profile loader that refuses placeholder numbers in a live configuration, a contract registry |
| End-of-day pipeline and runner | `eod`, `run_swing`, `strategy`, `reference_strategies`, `synth` | decide once per day on a completed bar and place next-session orders; a runner with a `--fake-demo` mode; seeded synthetic bars |
| Broker adapter on a fake transport | `brokers/` | an adapter for a retail broker API written against a small `Protocol` transport and an in-process fake transport; the real client library is NOT included or imported |
| Audit, journal, report, notifier | `audit`, `journal`, `recorder`, `reporting`, `notifier`, `notify/`, `secrets` | secret-redacting audit log, trade journal, equity ledger and daily report, and a notifier that works in dry-run without any webhook |
| Supervision | `live/`, `launcher`, `watchdog`, `state_backup`, `startup` | file-based kill switch and halt marker, an exit-code contract between runner and launcher, restart supervision, atomic state backup and restore, start-up checks |
| Offline ladder | `tests/test_ladder.py` | nine scripted scenarios (gap through the stop, disconnect over the close, hard crash mid-window, roll day, margin squeeze, guard latch, kill switch, stale data, weekend), each with an expected end state written before the run |

Plus a small reference-strategy module (`reference_strategies`). Those three strategies are plumbing test fixtures, not trading edges: they were not selected for performance and none of them may be cited as evidence of an edge.

## Architecture in one picture

```
 strategy (pure function of completed daily bars)
        |
   EOD pipeline ----> intent ledger ----> broker interface ----> fake broker      (tests, demo)
        |                  ^                     |           \--> adapter + fake transport (tests)
     stop manager          |                     |
     guard / kill latch    +---- reconciler <----+
        |
   audit log / journal / report / notifier (dry-run)
```

One day, in order: the pipeline reads the completed bar, asks the strategy for a target position, records the intent in the ledger, submits orders with client ids through the broker interface, makes sure every position has a resting protective stop, then reconciles the ledger against the broker. The guard can block new entries (soft latch) or flatten and halt the process (hard latch).

[YOUR EXPERIENCE: Which design decision in this picture was hardest to get right (for example intent-before-action, server-side stops, or the kill latch), and what did you try first that did not work?]

## Run it

Requires Python 3.11 or newer (the commands below were run on Python 3.14.6). Dependencies, from `pyproject.toml`: `numpy`, `pandas`, `tzdata`; the `dev` extra adds `pytest>=8`.

```
pip install -e ".[dev]"
python -m pytest
python -m tradingharness.run_swing --fake-demo --days 20 --workdir demo_out
```

The demo needs no data, no credentials and no network. It simulates 20 trading days against the fake world, including two planned restarts, writes its audit log, journal, equity rows and daily reports under the work directory, prints a one-line JSON summary with `"ok": true`, and exits 0.

## Testing

- `python -m pytest` collects the suite from `tests/` (`testpaths` and `pythonpath` are set in `pyproject.toml`). Measured in a clean temporary copy outside the source tree, with an isolated interpreter (`python -I -m pytest`): 324 tests passed in about 4.6 minutes, exit status 0. Some tests spawn subprocesses and a tiny temporary git repository, which is why it is not instant. The count is whatever pytest prints; it is not a quality score.
- The suite needs no data folder and no environment variables. `tests/test_self_contained.py` checks that the package imports nothing beyond the standard library, numpy, pandas and tzdata, and no broker or network library.
- Coverage by theme: broker conformance and mutation tests (`test_conformance`, `test_fake_broker`, `test_order_v2`); intent ledger and idempotent fills (`test_ledger`); stop tightening (`test_stops`); guard and latch persistence, including that deleting the kill files or editing the state file does not clear a latch (`test_guard`); crash-at-each-step recovery (`test_eod`, `test_ladder`); the adapter against the fake transport (`test_ibkr_adapter`, `test_real_broker_wiring`); roll, calendar, launcher, watchdog, state backup, fee policy, config and start-up checks.

## Design decisions

- Intent before action. The bot writes what it intends to hold to a durable ledger first and reconciles against the broker afterwards, so a restart can tell "I never sent it" from "I sent it and lost the answer".
- Idempotent order submission. Every order carries a client id; resubmitting after a reconnect or restart adopts the existing order instead of creating a duplicate (`test_restart_adopts_tagged_orders_and_keeps_submit_idempotent`).
- Server-side stops. Protection rests at the broker, not in the bot's memory, so it survives the process being off. The stop manager only tightens a stop and never cancels the old stop before its replacement is accepted.
- Crash at each step. `test_crash_between_orders_resumes_without_duplicates` is parametrised over the point at which a hard crash happens, and the ladder repeats the idea at the decision, window start and window end; the resumed run must reach the same final state as the uninterrupted one.
- A conformance suite that is itself tested. One suite defines what a broker must do; mutation tests feed it deliberately broken brokers and require it to fail them, so a pass means something.
- A kill latch that survives restarts. The latch state is persisted, restoring an older guard over a hard latch is refused, and a latched process ends flat with a distinct exit code and a halt marker.
- No ambient time. Clocks are injected and time arithmetic is integer UTC/Eastern; nothing reads the machine clock or time zone.
- Secrets stay out of logs. A registry of secret strings and patterns is applied to log lines, audit rows, notifier messages and exception text. The notifier is off by default and works in dry-run mode.

## Limitations

- Everything broker-facing ran only against fakes. The broker adapter, roll manager, stop manager and calendar rules have never run against a real broker, a real contract roll or a real exchange holiday. IBKR behaviours (error codes, partial-fill sequences, reconnect semantics, order-id handling) are unverified assumptions encoded in a fake. A fake that is wrong in the same way as the code under test hides the bug; that is the main limit of this approach.
- Calendar rules (holidays, early closes, session windows) come from a documented rules table and have not been checked against a live exchange page.
- All data is synthetic and seeded. No market data is included or needed. Research that used licensed futures data is described in the companion research repository; that data is licensed and is not included.
- The reference strategies are plumbing fixtures, not edges.
- The fee profile `config/fee_profiles/example_fee_profile.toml` is an obviously fake example (broker `EXAMPLE_ONLY`, invented numbers). The fee policy refuses to use any profile that still contains unverified values in a live configuration. Contract specifications and margin numbers are illustrative placeholders.
- Some docstrings still read as if a funded-account ("prop-firm") rule set were the context: the code grew out of a project with such rules in mind. They are generic, configurable parameters here, not any firm's rules.
- Single-author engineering project; the code is readable, not production-hardened. Deterministic fakes find bugs in your logic, not in your assumptions about a real venue.

[YOUR EXPERIENCE: What would you tell someone about to connect a bot like this to a real paper account for the first time? What would you check first, and what are you least sure the fakes got right?]

## What this is not

Not trading advice, not something to point at real money, and not evidence of any edge. No claim is made about profitability, and no tradable edge was found in the related research (see the research repository).

## Related projects

- `futures-bot-backtester`: a daily-bar backtester with a causality gate. It carries its own copy of the same order model and fake broker for its replay checks.
- `preregistered-trading-research`: the method and the trial log of the research behind both engineering projects.

## License

MIT, see `LICENSE`. Names of brokers or exchanges are descriptive only; see `NOTICE.md`.
