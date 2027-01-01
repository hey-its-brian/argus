# Argus Server Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build the Argus container: one web page in the DECK//OS look that polls the home lab's systems and shows their hardware and service health, with history, statuses and alerts.

**Architecture:** One Python process. A poll loop runs each configured system (an instance of a module type) on its own worker and gets back nodes (metrics, checks, display sections). Pure rule code turns checks into statuses and problems with holding times; history goes to SQLite as raw samples and 5-minute rollups; FastAPI serves a JSON API and a plain-JavaScript page that draws its own SVG charts.

**Tech Stack:** Python 3.13, FastAPI, uvicorn, httpx, paramiko, websockets, cryptography, SQLite, pytest, ruff. Web: ES modules, no build step.

**Spec:** `docs/superpowers/specs/2027-01-01-argus-design.md`. Read it first. The Mac menu bar app in the spec gets its own plan after Task 11, when `/api/overview` is settled.

## Global Constraints

- Repository: `~/dev/tools/argus`, branch `main`, package `argus`. Soteria at `~/dev/tools/soteria` is the pattern to copy from and is never modified.
- Python 3.13. Dependencies pinned to the versions in Soteria's `requirements.txt`: cryptography, fastapi, httpx, paramiko, tzdata, uvicorn, websockets. Nothing else at runtime.
- Names: port `8585`; environment `ARGUS_CONFIG_DIR` (default `/config`), `ARGUS_PORT`, `ARGUS_DEMO`; cookie `argus`; request header `X-Argus: 1`; database `argus.db`; container and Unraid template `argus-monitor`; image `ghcr.io/hey-its-brian/argus`.
- Read-only toward every watched system: HTTP GET only, plus the POST or DELETE a system needs to sign in and out; SSH runs only the fixed commands written in the module.
- Connections and sessions (SSH, Pi-hole session, Omada token, Home Assistant socket) are kept in `ctx.state` between polls and rebuilt only on failure.
- Every failure a person will read is a `Problem` with a plain sentence, as in Soteria. Passwords and tokens are sealed with `Box`, registered with `log.hide`, and never returned by the API.
- Page: content security policy `default-src 'self'`, no outside resources, charts as inline SVG.
- Writing: no em dashes in code comments, README or any document. Commits carry no Claude attribution lines.
- Check statuses are `ok`, `notice`, `warn`, `crit`. System states are `off`, `setup`, `waiting`, `ok`, `warn`, `crit`, `down`.
- Standard metric names: `cpu_pct`, `mem_pct`, `disk_pct`, `temp_c`, `net_rx_bps`, `net_tx_bps`, `power_w`, `uptime_s`.
- Defaults from the spec: poll every 30 s; CPU over 90% for 600 s is warn; RAM over 90% for 600 s is warn; disk over 85% warn, over 95% crit; temperature over 80 C for 300 s is warn; container stopped holds 900 s; DOWN after 2 missed polls; raw samples 24 h; rollups 5 min for 30 days; numbers older than 3 poll intervals are stale.

## Review Focus

1. **A system answers in a shape the module does not expect** (newer version, missing field, HTML error page). The person expects that one tile to go DOWN with "the answer was not understood", every other tile to keep updating, and the event log to name the missing field. Test in Task 6.
2. **A counter goes backwards** (reboot, interface reset, 32-bit wrap). The person expects no negative or absurd rate, just a gap. Test in Task 2.
3. **Argus restarts while problems are open.** The person expects no second "opened" alert, and holding timers that do not start over into a false clear. Test in Task 3 and Task 5.
4. **A system hangs instead of refusing.** The person expects that tile to go DOWN after its time limit, no pile-up of workers, and no delay to the others. Test in Task 6.
5. **A secret leaks out of its box**: in the API's copy of a system's settings, in an event line, or in a saved sample. Tests in Task 7 and Task 20.

---

## File Structure

```
argus/
  __init__.py          __version__
  __main__.py          serve | reset-password | sample <system-id>
  db.py                SQLite wrapper and schema
  secrets.py           Box, hash_password, check_password   (copied from Soteria)
  logs.py              Log with levels and redaction         (copied, "argus" as default source)
  notify.py            send() to ntfy, Discord, webhook      (copied, app name changed)
  net.py               Problem, explain, client, ssh, ssh_run, public_key, dns_lookup
  rules.py             standard_checks, Tracker, in_quiet    (pure, no I/O)
  history.py           History: record, series, spark, rollup, prune
  alerts.py            Outbox: queue, flush with retry
  engine.py            App: systems, poll workers, wiring
  server.py            FastAPI app
  modules/
    __init__.py        load() -> dict[type, Module]
    base.py            Field, Check, Section, Node, Context, Module
    unraid.py docker.py pfsense.py pihole.py omada.py frigate.py mac.py homeassistant.py
    demo.py            fake versions of all eight types
  web/
    index.html style.css icons.js fonts/
    app.js             shell, router, sign-in, api()
    ui.js              el(), fmt helpers, status words
    charts.js          spark(), graph()
    dashboard.js systems.js events.js settings.js
tests/
  conftest.py helpers.py samples/<type>/...
  test_db.py test_rules.py test_history.py test_alerts.py test_engine.py test_server.py
  test_<type>.py  (one per module)
unraid/argus-monitor.xml  Dockerfile  docker-compose.yml  .github/workflows/build.yml  README.md
```

Database tables (Task 1 creates all of them):

```sql
settings(key TEXT PRIMARY KEY, value TEXT NOT NULL)
systems(id TEXT PRIMARY KEY, type TEXT NOT NULL, name TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 0,
        interval INTEGER NOT NULL DEFAULT 30, config TEXT NOT NULL DEFAULT '{}', thresholds TEXT NOT NULL DEFAULT '{}',
        power_entity TEXT NOT NULL DEFAULT '', sort INTEGER NOT NULL DEFAULT 100)
nodes(id TEXT PRIMARY KEY, system TEXT NOT NULL, name TEXT NOT NULL, icon TEXT NOT NULL, state TEXT NOT NULL,
      snapshot TEXT NOT NULL, ts REAL NOT NULL)          -- snapshot: metrics, checks, sections, headline, power_source
samples(ts REAL NOT NULL, node TEXT NOT NULL, metric TEXT NOT NULL, value REAL NOT NULL)   -- index (node, metric, ts)
rollups(node TEXT NOT NULL, metric TEXT NOT NULL, ts REAL NOT NULL, avg REAL, min REAL, max REAL, PRIMARY KEY (node, metric, ts))
problems(id INTEGER PRIMARY KEY AUTOINCREMENT, node TEXT NOT NULL, key TEXT NOT NULL, status TEXT NOT NULL, message TEXT NOT NULL,
         first_seen REAL NOT NULL, opened REAL, last_bad REAL NOT NULL, resolved REAL, alerted INTEGER NOT NULL DEFAULT 0)
outbox(id INTEGER PRIMARY KEY AUTOINCREMENT, created REAL NOT NULL, title TEXT NOT NULL, message TEXT NOT NULL,
       level TEXT NOT NULL, tries INTEGER NOT NULL DEFAULT 0, next_try REAL NOT NULL)
logs, sessions, ssh_hosts                                  -- as in Soteria, logs without the run column
```

A node id is the system id for a system's own node, and `<system id>:<key>` for a sub-device.

---

### Task 1: Repository and foundations

**Files:**
- Create: `pyproject.toml`, `requirements.txt`, `.gitignore`, `.dockerignore`, `LICENSE` (MIT, as Soteria), `argus/__init__.py`, `argus/db.py`, `argus/secrets.py`, `argus/logs.py`, `argus/notify.py`, `argus/net.py`
- Test: `tests/conftest.py`, `tests/test_db.py`

**Interfaces:**
- Produces: `DB(path)` with `all`, `one`, `run`, `update`, `get`, `set`, `close` (Soteria's signatures); `Box(path).seal/open`; `hash_password`, `check_password`; `Log(db)` with `hide`, `redact`, `debug/info/notice/warning(message, system=None)`, `trim()`; `notify.send(cfg, token, title, message, level)`; `net.Problem`, `net.explain`, `net.client(ctx, base_url, verify, **kw)`, `net.ssh(ctx, host, port, user, password)`, `net.ssh_run(ctx, c, command, timeout)`, `net.public_key(db, box)`.
- Fixture `app_dir` in `conftest.py`: a temp config folder; fixture `db`.

- [ ] **Step 1:** `git init -b main` in `~/dev/tools/argus`. Copy `secrets.py`, `logs.py`, `notify.py`, `net.py` from Soteria and adapt: drop `download`, rename "soteria" to "argus" in the SSH key comment, log source and webhook body, change the ntfy tag to `eye`, drop the `run` argument from `Log`.
- [ ] **Step 2:** Write `tests/test_db.py`: `test_schema_creates_every_table` (all ten table names exist), `test_settings_roundtrip` (`db.set("k", {"a": 1})` then `db.get("k") == {"a": 1}`), `test_box_roundtrip_and_key_mode` (key file mode is `0o600`), `test_log_hides_registered_secret` (`log.hide("hunter22")`, a logged line contains `[hidden]` and not the secret).
- [ ] **Step 3:** Run `pytest tests/test_db.py -v`. Expected: FAIL, `argus.db` has no `DB`.
- [ ] **Step 4:** Write `argus/db.py` with the schema above (WAL, `synchronous=NORMAL`, file mode `0o600`).
- [ ] **Step 5:** Run `pytest -v && ruff check .`. Expected: 4 passed, no lint errors.
- [ ] **Step 6:** Commit: `Start Argus with storage, secrets and logging`.

### Task 2: The module contract

**Files:**
- Create: `argus/modules/__init__.py`, `argus/modules/base.py`
- Test: `tests/test_modules_base.py`, `tests/helpers.py`

**Interfaces:**
- Produces, in `base.py`:

```python
@dataclass
class Field: key: str; label: str; type: str = "text"; default: object = ""; help: str = ""
             required: bool = False; options: list = []; when: dict = {}      # type: text password number bool select lines
@dataclass
class Check: key: str; status: str; message: str; hold: int | None = None    # hold in seconds; None means 0
@dataclass
class Section: title: str; kind: str; columns: list[str] = []; rows: list[list] = []   # kind: kv table bars
@dataclass
class Node: key: str = ""; name: str = ""; icon: str = ""; headline: str = ""
            metrics: dict[str, float] = {}; checks: list[Check] = []; sections: list[Section] = []; power_source: str = ""

class Context:
    app; system: str; cfg: dict; db; box; state: dict     # state lives as long as the worker; connections go here
    def debug(self, message): ...
    def notice(self, message): ...
    def rate(self, key: str, value: float, now: float) -> float | None

class Module:
    type = ""; name = ""; icon = "server"; hotkey = ""; order = 100; about = ""; interval = 30
    fields: list[Field] = []; connect = ""     # connect: Markdown for the HOW TO CONNECT tab
    def missing(self, cfg) -> list[str]
    def test(self, ctx) -> str
    def collect(self, ctx) -> list[Node]
    def close(self, ctx) -> None               # drop connections; default does nothing
```

- `modules.load(demo: bool = False) -> dict[str, Module]`, sorted by `order`; with `demo=True` only classes from `demo.py`.
- `tests/helpers.py`: `fake_ctx(cfg=None, state=None)` returning a `Context` over a temp `DB` whose `debug` and `notice` collect into lists.

- [ ] **Step 1:** Write tests. `test_rate_needs_two_readings` (first call returns `None`); `test_rate_is_per_second` (`rate("rx", 1000, 10.0)` then `rate("rx", 4000, 40.0) == 100.0`); `test_rate_ignores_counter_going_backwards` (4000 then 50 returns `None`, and the next reading rates from 50); `test_rate_ignores_zero_elapsed`; `test_missing_lists_required_empty_fields`; `test_load_rejects_duplicate_type`.
- [ ] **Step 2:** Run `pytest tests/test_modules_base.py -v`. Expected: FAIL on import.
- [ ] **Step 3:** Implement `base.py` and the loader (Soteria's `modules/__init__.py` with `type` in place of `id`).
- [ ] **Step 4:** Run the tests. Expected: 6 passed.
- [ ] **Step 5:** Commit: `Add the module contract`.

### Task 3: Rules: thresholds, holding times, problems

**Files:**
- Create: `argus/rules.py`
- Test: `tests/test_rules.py`

**Interfaces:**
- Produces:

```python
DEFAULTS = {"cpu_warn": 90, "cpu_hold": 600, "mem_warn": 90, "mem_hold": 600,
            "disk_warn": 85, "disk_crit": 95, "temp_warn": 80, "temp_hold": 300}
def standard_checks(metrics: dict, thresholds: dict) -> list[Check]     # keys "cpu", "mem", "disk", "temp"; only for metrics present
RANK = {"ok": 0, "notice": 1, "warn": 2, "crit": 3}

class Tracker:
    def __init__(self, db)                                              # loads unresolved rows from problems
    def update(self, node: str, checks: list[Check], now: float) -> tuple[str, list[dict], list[dict]]
        # returns (state, opened, resolved); state is "ok" | "warn" | "crit"
    def missed(self, node: str, now: float, message: str) -> tuple[str, list[dict], list[dict]]
        # a failed poll; after the second in a row: state "down" and a problem with key "reachable", status "crit"
    def open(self) -> list[dict]                                        # rows with opened set and resolved null
    def forget(self, system: str) -> None                               # drops every problem of a removed system
def in_quiet(windows: list[dict], when: datetime) -> bool               # window: {"days": [0..6], "start": "02:30", "end": "04:30"}
```

- Rules `update` must follow: a failing check (`warn` or `crit`) gets a row at first sight with `first_seen`; it becomes open (`opened = now`) once `now - first_seen >= hold`. An open problem resolves only after its check has passed for `hold` seconds since `last_bad` (minimum one poll). A check that stops failing before it opened deletes its row. `notice` checks never open a problem. A check key that disappears from the list counts as passing. A status change from `warn` to `crit` on an open problem updates the row and is returned in `opened` again.

- [ ] **Step 1:** Write tests: `test_disk_over_95_is_crit_with_no_hold`; `test_cpu_needs_ten_minutes` (91% at t=0 and t=300 gives state `ok`, at t=600 gives `warn` and one opened); `test_short_spike_never_opens`; `test_open_problem_clears_only_after_hold` (passes at t=700 still `warn`, at t=1300 `ok` and one resolved); `test_flapping_check_alerts_once` (alternating fail and pass every 30 s for an hour with hold 600 yields at most one opened and no resolved until it stays good); `test_down_after_two_misses`; `test_reachable_resolves_on_first_good_poll`; `test_restart_keeps_open_problems_and_timers` (a second `Tracker` on the same db reports the problem in `open()` and does not return it in `opened` again); `test_notice_never_opens`; `test_in_quiet_handles_window_over_midnight`.
- [ ] **Step 2:** Run `pytest tests/test_rules.py -v`. Expected: FAIL on import.
- [ ] **Step 3:** Implement `rules.py`. It does no network or clock calls; `now` always comes in.
- [ ] **Step 4:** Run the tests. Expected: 10 passed.
- [ ] **Step 5:** Commit: `Add status rules with holding times`.

### Task 4: History

**Files:**
- Create: `argus/history.py`
- Test: `tests/test_history.py`

**Interfaces:**
- Produces:

```python
class History:
    def __init__(self, db)
    def record(self, node: str, metrics: dict[str, float], ts: float) -> None
    def series(self, node: str, metric: str, since: float, until: float) -> list[list[float]]   # [ts, avg, min, max]
    def spark(self, node: str, metric: str, now: float, minutes: int = 60, points: int = 30) -> list[float | None]
    def rollup(self, now: float) -> None      # fills finished 5-minute buckets not yet rolled up
    def prune(self, now: float, raw_hours: int = 24, rollup_days: int = 30) -> None
    def forget(self, system: str) -> None
```

- `series` reads raw samples when `since` is within the raw window and rollups otherwise; raw rows come back as `[ts, v, v, v]`. `spark` buckets the last hour into `points` averages with `None` for empty buckets.

- [ ] **Step 1:** Write tests: `test_record_skips_none_and_nan`; `test_rollup_averages_one_bucket` (values 10, 20, 30 inside one bucket give avg 20, min 10, max 30); `test_rollup_is_idempotent`; `test_rollup_leaves_the_current_bucket`; `test_series_switches_to_rollups_past_24_hours`; `test_spark_marks_gaps_as_none`; `test_prune_drops_old_rows_only`.
- [ ] **Step 2:** Run `pytest tests/test_history.py -v`. Expected: FAIL on import.
- [ ] **Step 3:** Implement with plain SQL (`GROUP BY CAST(ts / 300 AS INTEGER)`).
- [ ] **Step 4:** Run the tests. Expected: 7 passed.
- [ ] **Step 5:** Commit: `Add metric history with rollups`.

### Task 5: Alerts

**Files:**
- Create: `argus/alerts.py`
- Test: `tests/test_alerts.py`

**Interfaces:**
- Consumes: `notify.send`, `rules.in_quiet`.
- Produces:

```python
class Outbox:
    def __init__(self, db, log, send=notify.send)
    def problem_opened(self, problem: dict, name: str, now: datetime) -> None
    def problem_resolved(self, problem: dict, name: str, now: datetime) -> None
    def flush(self, now: float) -> None       # sends due rows; on failure tries += 1 and next_try backs off 30 s, 60 s, ... capped at 15 min
    def window_closed(self, open_problems: list[dict], names: dict, now: datetime) -> None
```

- Settings read through `db.get`: `alerts` = `{"kind", "url", "min_level"}` with `min_level` `warn` or `crit`; `alert_token` sealed; `quiet` = list of windows. Title format `"<NAME>: <message>"` for opened and `"<NAME> is back to normal"` with the message as body for resolved. Inside a quiet window nothing is queued; `window_closed` queues every still-open problem whose `alerted` is 0. Rows older than 24 hours are dropped unsent with one warning in the log.

- [ ] **Step 1:** Write tests: `test_opened_queues_one_alert_and_marks_alerted`; `test_resolved_only_alerts_if_opening_was_alerted`; `test_below_min_level_is_not_sent`; `test_quiet_window_holds_alert_until_it_ends`; `test_problem_that_ends_inside_the_window_never_alerts`; `test_failed_send_is_retried_with_backoff` (a `send` that raises twice then works delivers once, after the third flush); `test_restart_does_not_resend` (a new `Outbox` on the same db does not queue for `alerted = 1`).
- [ ] **Step 2:** Run. Expected: FAIL on import.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run. Expected: 7 passed.
- [ ] **Step 5:** Commit: `Add alerts with quiet windows and retries`.

### Task 6: The engine

**Files:**
- Create: `argus/engine.py`
- Test: `tests/test_engine.py`

**Interfaces:**
- Consumes: everything above.
- Produces:

```python
class App:
    def __init__(self, config_dir: Path, demo: bool = False, clock=time.time)
    db; box; log; modules: dict[str, Module]; history; tracker; outbox
    power_sensors: dict[str, tuple[float, float]]      # Home Assistant entity id -> (watts, ts); Task 19 fills it
    def start(self) -> None; def stop(self) -> None
    def systems(self) -> list[dict]
    def system(self, sid: str) -> dict                  # raises KeyError
    def config(self, sid: str) -> dict                  # defaults merged, secrets opened
    def add(self, type_: str, name: str | None = None) -> str       # id is the type, then type-2, type-3
    def save(self, sid: str, *, name=None, enabled=None, interval=None, config=None, thresholds=None, power_entity=None) -> None
    def remove(self, sid: str) -> None                  # also nodes, samples, rollups, problems
    def test(self, sid: str, cfg: dict | None = None) -> str
    def poll(self, sid: str) -> None                    # one poll, in the caller's thread; the workers call this
    def nodes(self, sid: str) -> list[dict]
    def state(self, sid: str) -> str
    def overview(self) -> dict                          # shape fixed in Task 7
```

- Behavior:
  - First start seeds one disabled system per module type.
  - One worker thread per enabled system, started by `start` and by `save(enabled=True)`; a system never has two polls running. A poll that exceeds `max(20, interval)` seconds is treated as a miss, and the worker waits for the stuck call to return before polling again.
  - `poll`: build `Context` (with the worker's `state` dict), call `collect`, add `standard_checks` for each node, apply the power override (`power_entity` set and that sensor newer than 300 s replaces `power_w`, `power_source = "wall"`), run `tracker.update`, store the node row, `history.record`, send opened and resolved to the outbox.
  - Any exception from `collect` is a miss: `Problem` text is used as written; anything else becomes `"The answer from <NAME> was not understood: <ExceptionType>: <text>"` and is logged as a warning once per distinct message. After a miss the module's `close` is called so connections are rebuilt. While down, the worker polls every `min(300, interval * 4)` seconds.
  - Node rows a system no longer returns are removed after 24 hours (an unplugged AP stays visible as DOWN for a day).
  - A maintenance thread every 60 s: `history.rollup`, `outbox.flush`, quiet window end detection; hourly `history.prune` and `log.trim`.

- [ ] **Step 1:** Write tests with a `FakeModule` in `tests/helpers.py` (settable `result` or `error`, counts calls): `test_first_start_seeds_one_disabled_system_per_type`; `test_add_gives_second_instance_its_own_id` (`docker` then `docker-2`); `test_poll_stores_node_and_history`; `test_secret_fields_are_sealed_at_rest` (raw `systems.config` does not contain the password); `test_unexpected_answer_marks_down_and_names_the_error` (module raises `KeyError("cpuUtil")`; after two polls state is `down` and the message contains `cpuUtil`); `test_one_broken_system_does_not_stop_another`; `test_hung_poll_is_not_started_twice` (a `collect` blocked on an event: two worker ticks, one call); `test_power_sensor_replaces_component_power`; `test_stale_power_sensor_is_ignored`; `test_remove_clears_history_and_problems`; `test_vanished_subdevice_goes_down_then_disappears`.
- [ ] **Step 2:** Run. Expected: FAIL on import.
- [ ] **Step 3:** Implement `engine.py`.
- [ ] **Step 4:** Run `pytest -v`. Expected: all pass.
- [ ] **Step 5:** Commit: `Add the poll engine`.

### Task 7: The API

**Files:**
- Create: `argus/server.py`, `argus/__main__.py`
- Test: `tests/test_server.py`

**Interfaces:**
- Consumes: `App`.
- Produces `create(app: App) -> FastAPI` with Soteria's sign-in, session, lockout and header guard (renamed), and:

| Route | Answer |
| --- | --- |
| `GET /api/health` | `{"status": "ok"}`, no sign-in |
| `GET /api/overview` | see below |
| `GET /api/types` | `[{type, name, icon, about}]` |
| `POST /api/systems` body `{type}` | `{id}` |
| `GET /api/systems/{id}` | `{id, type, name, icon, enabled, interval, state, fields, config, thresholds, power_entity, connect, missing, nodes: [{id, name, icon, state, headline, ts, metrics, power_source, checks, sections, graphs: [metric names]}]}` |
| `PUT /api/systems/{id}` | saves any of `name, enabled, interval, config, thresholds, power_entity` |
| `POST /api/systems/{id}/test` body `{config}` | `{message}` or 400 with the `Problem` text |
| `DELETE /api/systems/{id}` | `{ok}` |
| `GET /api/nodes/{id}/history?metric=&range=` | `{points: [[ts, avg, min, max]]}`; range `1h`, `24h`, `7d`, `30d` |
| `GET /api/log?level=&system=&before=` | as Soteria |
| `GET /api/settings`, `PUT /api/settings` | alerts, quiet windows, accent, effects, raw hours, rollup days, debug logging |
| `POST /api/settings/test-alert` | sends one test alert now |
| `GET /api/ssh`, `DELETE /api/ssh/{host}` | Argus's public key and remembered hosts |
| `GET /api/power-sensors` | `[{entity, name, watts}]` from `app.power_sensors` |
| `POST /api/password` | change the password |

- `GET /api/overview`:

```json
{"now": 0, "version": "", "status": "ok", "demo": false,
 "problems": [{"id": 1, "system": "", "node": "", "name": "", "key": "", "status": "", "message": "", "opened": 0}],
 "systems": [{"id": "", "type": "", "name": "", "icon": "", "hotkey": "", "enabled": true, "state": "",
              "nodes": [{"id": "", "name": "", "icon": "", "state": "", "headline": "", "ts": 0, "stale": false,
                         "metrics": {}, "power_source": "", "spark": {"cpu_pct": []}}]}],
 "internet": {"latency_ms": 0, "loss_pct": 0, "rx_bps": 0, "tx_bps": 0},
 "power": {"watts": 0, "parts": [{"name": "", "watts": 0, "source": ""}]},
 "recent": [{"ts": 0, "level": "", "system": "", "message": ""}]}
```

  `status` is the worst state among enabled systems. `internet` is `null` unless some node has `gw_loss_pct`. `spark` covers `cpu_pct`, `mem_pct`, `temp_c`, `net_rx_bps`, `net_tx_bps`, `power_w`. Password-type fields are returned as `""` with a sibling `"<key>__set": true` when a value is stored; saving `""` for a password keeps the stored one.

- [ ] **Step 1:** Write tests (FastAPI `TestClient`): `test_everything_but_health_and_session_needs_sign_in`; `test_posts_without_header_are_refused`; `test_five_wrong_passwords_lock_out`; `test_overview_shape` (keys above present, `internet` null without pfSense); `test_system_detail_never_returns_secrets` (save a config with `password: "hunter22"`; the JSON text of `GET /api/systems/{id}`, `GET /api/overview` and `GET /api/log` never contains `hunter22`); `test_empty_password_keeps_saved_one`; `test_test_endpoint_returns_problem_text`; `test_history_rejects_unknown_range`; `test_add_and_delete_system`.
- [ ] **Step 2:** Run. Expected: FAIL on import.
- [ ] **Step 3:** Implement `server.py` and `__main__.py` (`serve`, `reset-password`; `sample` arrives in Task 20).
- [ ] **Step 4:** Run `pytest -v`. Expected: all pass.
- [ ] **Step 5:** Commit: `Add the JSON API`.

### Task 8: Demo mode

**Files:**
- Create: `argus/modules/demo.py`
- Test: `tests/test_demo.py`

**Interfaces:**
- Produces: eight `Module` subclasses with the real type ids and names, no required fields, whose `collect` returns moving values derived from `time.time()` with sine waves and a seeded random walk. The lab it fakes: UNRAID (6 disks, one parity check at 40%), DOCKER (22 containers, one stopped), PFSENSE (gateway 11 ms), PI-HOLE, OMADA (controller, `SWITCH` with 8 ports and PoE, `AP OFFICE`), FRIGATE (4 cameras, one at 0 FPS so a problem is visible), MAC MINI, HOME ASSISTANT. `App(demo=True)` enables all eight on first start and backfills 24 hours of samples and rollups.

- [ ] **Step 1:** Write tests: `test_demo_app_has_eight_enabled_systems`; `test_demo_poll_gives_every_standard_metric_somewhere`; `test_demo_backfill_gives_24_hours_of_history`; `test_demo_shows_at_least_one_open_problem_after_hold`.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run `ARGUS_DEMO=1 ARGUS_CONFIG_DIR=./config python -m argus` and `curl -s localhost:8585/api/health`. Expected: `{"status":"ok"}`.
- [ ] **Step 5:** Commit: `Add demo mode`.

### Task 9: The page: shell, dashboard, charts

**Files:**
- Create: `argus/web/index.html`, `style.css`, `icons.js`, `app.js`, `ui.js`, `charts.js`, `dashboard.js`, `fonts/` (copied from Soteria with both license files), `icon.svg`

**Interfaces:**
- Consumes: the API of Task 7.
- Produces: `api(path, opts)` (adds `X-Argus`, sends to sign-in on 401); `el(tag, attrs, ...children)`; `fmt.pct`, `fmt.bytes`, `fmt.rate` (bits per second shown as KB or MB per second), `fmt.watts`, `fmt.ago`, `fmt.uptime`; `spark(values, {width, height}) -> SVGElement` (breaks the line at `null`); `graph(points, {unit, range}) -> SVGElement` (line with min and max band, y axis labels, time labels, hover readout).

- [ ] **Step 1:** Copy Soteria's `style.css`, `icons.js`, `index.html` and the sign-in and shell parts of `app.js`; rename to Argus; brand `ARGUS//`. Add icons for the new types (switch, access point, controller, laptop, gauge) from Material Design Icons.
- [ ] **Step 2:** Build DASHBOARD per the spec: left card (clock, date, STATUS with `ALL NOMINAL` or `N PROBLEMS` and names, INTERNET, POWER with total watts and its parts, OPEN PROBLEMS with age); right table with one row per node, columns `System, Status, CPU, RAM, Disk, Temp, Net in/out, Power, Up`, a sparkline behind each of CPU, RAM, Temp, Net and Power, a dash for a missing metric, the headline spanning the metric columns when a node has none of CPU, RAM and Disk, dimmed numbers and an age when `stale`. Sub-devices are indented under their system. RECENT NOTICES AND WARNINGS below. The red ticker shows the newest open problem. Refresh every 5 s, paused while the tab is hidden.
- [ ] **Step 3:** Run demo mode and open `http://localhost:8585` in the browser pane. Check against the spec: every row present, sparklines drawn, the Frigate camera problem in the ticker and the left card, no console errors, no request blocked by the content security policy. Check at 1440 and 900 pixels wide.
- [ ] **Step 4:** Commit: `Add the page shell and dashboard`.

### Task 10: The page: systems

**Files:**
- Create: `argus/web/systems.js`

- [ ] **Step 1:** Tile grid with hotkeys, status color, headline, and a last tile `ADD A SYSTEM` that lists `/api/types`. Opening a tile shows STATUS, SETUP, HOW TO CONNECT.
- [ ] **Step 2:** STATUS: one block per node. Range buttons `1H 24H 7D 30D`; one graph per metric in the node's `graphs`; the checks list with status words; then each section drawn by kind: `kv` as label and value rows, `table` as a table with right-aligned numbers, `bars` as labeled fill bars (row is `[label, percent, text]`).
- [ ] **Step 3:** SETUP: name, ON switch, form built from `fields` (honoring `when`), SAVE AND TEST showing the returned sentence or problem, poll interval, thresholds (the eight numbers in `DEFAULTS`), power sensor picker from `/api/power-sensors`, REMOVE with a confirm step. HOW TO CONNECT renders `connect` (Soteria's small Markdown renderer).
- [ ] **Step 4:** Verify in the browser against demo mode: open each of the eight tiles, switch ranges, save a threshold and see it stick, add a second Docker system and remove it. No console errors.
- [ ] **Step 5:** Commit: `Add the systems pages`.

### Task 11: The page: events and settings

**Files:**
- Create: `argus/web/events.js`, `argus/web/settings.js`

- [ ] **Step 1:** EVENTS as Soteria's LOG, with level and system filters and load-more.
- [ ] **Step 2:** SETTINGS: password; alerts (kind, address, token, minimum level, SEND A TEST); quiet windows (add and remove rows of days, start, end); appearance (accent, effects); history (raw hours, rollup days); SSH (public key with copy, remembered hosts with forget); debug logging.
- [ ] **Step 3:** Verify in the browser: add a quiet window and reload, set the alert kind to webhook with the address of a ten-line local catcher script (an `http.server` handler that prints each POST body), press SEND A TEST and see the body printed.
- [ ] **Step 4:** Commit: `Add events and settings`.

---

## Module tasks (12 to 19)

Every module task has the same five steps. They are written once here, and each task below gives only what differs.

- [ ] **Step 1:** Read the system's current documentation for the endpoints or commands named in the task, and correct the task's field names if they have changed. Note the version the docs describe at the top of the module.
- [ ] **Step 2:** Write sample answers under `tests/samples/<type>/` and the tests listed in the task. Each module keeps its parsing in pure functions that take text or JSON and return values, so the tests need no network.
- [ ] **Step 3:** Run `pytest tests/test_<type>.py -v`. Expected: FAIL on import.
- [ ] **Step 4:** Implement the module, with its `fields`, its `connect` help, `test`, `collect` and `close`. Run the tests. Expected: all pass. Run `ruff check .`.
- [ ] **Step 5:** Commit: `Add the <NAME> module`.

Every module also gets these two tests: `test_missing_fields_do_not_crash` (the sample with its optional parts removed still yields a node, with those metrics absent) and `test_refused_login_is_a_problem` (a 401 or an SSH refusal raises `Problem` with a sentence that says what to fix).

### Task 12: UNRAID (`unraid.py`)

- **Connects by:** folders. Fields: `proc` (default `/host/proc`), `sys` (`/host/sys`), `emhttp` (`/host/emhttp`).
- **Reads:** `proc/stat`, `proc/meminfo`, `proc/loadavg`, `proc/uptime`, `proc/1/net/dev` (pid 1 gives the host's network; plain `proc/net/dev` shows the container's own), `sys/class/hwmon/*/name` and `temp*_input`, `sys/class/powercap/intel-rapl:0/energy_uj`, `emhttp/var.ini`, `emhttp/disks.ini`, and `nvidia-smi --query-gpu=utilization.gpu,temperature.gpu,power.draw,fan.speed,memory.used,memory.total --format=csv,noheader,nounits` when the binary exists.
- **Pure functions:** `cpu_busy_total(text) -> tuple[int, int]`; `meminfo(text) -> dict[str, int]`; `net_counters(text) -> dict[str, tuple[int, int]]`; `ini(text) -> dict[str, dict[str, str]]`; `disks(ini) -> list[dict]`; `gpu(csv) -> dict`.
- **Metrics:** the eight standard ones; `mem_pct` from `MemTotal - MemAvailable`; network is the sum over interfaces that have a `sys/class/net/<name>/device` entry; `temp_c` is the hottest CPU sensor (`coretemp` or `k10temp`); `disk_pct` is used space over all data disks; `power_w` is RAPL plus GPU watts with `power_source` `"cpu"` or `"cpu+gpu"`; plus `load1`, `gpu_pct`, `gpu_temp_c`.
- **Checks:** `array` crit when `mdState` is not `STARTED`; `disk:<name>` crit when status is not `DISK_OK` (ignoring `DISK_NP` empty slots), warn when `numErrors > 0`; `disktemp:<name>` warn at 50 C, crit at 60 C, hold 300; `parity` warn when `sbSyncErrs > 0`; `paritycheck` notice with percent while a check runs.
- **Sections:** ARRAY (kv), DISKS (table: Disk, Device, Temp, State, Errors, Used), POOLS (bars), GPU (kv, when present).
- **Tests:** `test_cpu_percent_from_two_stat_readings`; `test_mem_uses_memavailable`; `test_net_sums_physical_interfaces_only`; `test_ini_parses_quoted_sections`; `test_disabled_disk_is_crit`; `test_empty_slot_is_ignored`; `test_spun_down_disk_has_no_temperature_and_no_check` (temp `*`); `test_parity_check_progress_is_a_notice`; `test_unreadable_rapl_gives_no_power`.

### Task 13: DOCKER (`docker.py`)

- **Connects by:** Fields: `source` (`socket` or `address`), `socket` (default `/var/run/docker.sock`), `url`, `expected_stopped` (lines). Socket through `httpx.HTTPTransport(uds=...)`.
- **Reads:** `GET /containers/json?all=1`, and for each running container `GET /containers/{id}/stats?stream=false&one-shot=true`, at most 8 at a time.
- **Pure functions:** `container_row(listing: dict, stats: dict | None, cpu_rate: float | None, ncpu: int) -> dict`; `stopped_checks(rows, known_running: set, expected: set) -> list[Check]`.
- **Metrics:** `cpu_pct` (all containers, as percent of the whole machine, from `ctx.rate` on each `cpu_usage.total_usage`), `mem_used` bytes, `running`, `total`. Headline `"21 of 22 running"`.
- **Checks:** `stopped:<name>` warn, hold 900, when a container seen running on an earlier poll is now `exited` or `dead` (the set of names seen running is kept in `settings` under `docker_running:<system id>`); `health:<name>` warn when health is `unhealthy`; `restarts:<name>` warn when the restart count rose by 3 or more within 600 s. Names in `expected_stopped` never produce checks.
- **Sections:** CONTAINERS (table: Name, State, CPU, RAM, Restarts, Up, Image), sorted with problems first.
- **Tests:** `test_container_never_seen_running_does_not_alert`; `test_stopped_container_is_warn_with_900_hold`; `test_expected_stopped_is_silent`; `test_unhealthy_is_warn`; `test_restart_loop_is_warn`; `test_only_get_requests_are_sent` (the mock transport fails the test on any other method).

### Task 14: PFSENSE (`pfsense.py`)

- **Connects by:** SSH, connection kept in `ctx.state`. Fields: `host`, `port` (22), `user` (`admin`), `password` (empty means Argus's key), `wan` (empty means the default route's interface).
- **Reads:** one `exec` of a script whose parts are separated by `echo @@<name>` lines: `sysctl -n kern.cp_time`; `sysctl -n hw.physmem hw.pagesize vm.stats.vm.v_free_count vm.stats.vm.v_inactive_count vm.stats.vm.v_cache_count`; `sysctl -n kern.boottime`; `sysctl -a | grep -E 'temperature:'`; `df -k /`; `netstat -ibn -f link`; `route -n get default`; `pfctl -si`; `pfctl -sm`; `for s in /var/run/dpinger_*.sock; do nc -U "$s"; echo; done`; `pgrep -lf 'unbound|dpinger|dhcpd|kea-dhcp4|openvpn|ntpd'`; `wg show all latest-handshakes`. Each part ends with `2>&1 || true` so one refused command does not lose the rest.
- **Pure functions:** `split(output) -> dict[str, str]`; `cp_time(text) -> tuple[int, int]`; `memory(text) -> float`; `boottime(text) -> float`; `temperature(text) -> float | None`; `interfaces(text) -> dict[str, tuple[int, int]]`; `pf_states(si, sm) -> tuple[int, int]`; `gateways(text) -> list[dict]` (dpinger prints name, latency in microseconds, deviation, loss percent); `services(text) -> set[str]`.
- **Metrics:** standard ones with network taken from the WAN interface; `gw_latency_ms`, `gw_loss_pct` (worst gateway), `pf_states`.
- **Checks:** `gateway:<name>` warn over 5% loss, crit over 50% ("WAN is down"), hold 120; `states` warn over 80% of the limit; `service:unbound` and `service:dpinger` warn when not running.
- **Sections:** GATEWAYS (table), INTERFACES (table: Interface, In, Out), SERVICES (kv), VPN (table, when any).
- **Tests:** one per pure function on a saved sample; `test_refused_pfctl_leaves_the_rest_working`; `test_ipv6_and_ipv4_netstat_rows_are_not_double_counted`; `test_ssh_connection_is_reused_between_polls` (fake `ssh` counts connects: two polls, one connect); `test_dropped_connection_reconnects_once`.

### Task 15: PI-HOLE (`pihole.py`)

- **Connects by:** Pi-hole 6 web API. Fields: `url`, `password`, `verify` (off), `lookup` (on).
- **Reads:** `POST /api/auth` once, `sid` kept in `ctx.state` and sent as `X-FTL-SID`; on a 401 sign in again once; `close` sends `DELETE /api/auth`. Then `GET /api/stats/summary`, `/api/info/system`, `/api/info/sensors`, `/api/info/version`, `/api/dns/blocking`. Every 300 s, a DNS lookup sent straight to the Pi-hole's address on UDP 53 for `argus-<8 random hex>.example.com` (a fresh name, so the answer cannot come from the cache and proves the upstream resolver works).
- **Adds to `net.py`:** `dns_lookup(server: str, name: str, timeout: float = 3) -> tuple[int, float]` returning the response code and milliseconds, hand-written with `struct` and `socket`. `NXDOMAIN` (3) and `NOERROR` (0) are both healthy; `SERVFAIL` or a timeout is not.
- **Metrics:** `cpu_pct`, `mem_pct`, `temp_c`, `uptime_s`, `dns_queries`, `blocked_pct`, `clients`, `dns_ms`. Headline `"31.2% blocked"`.
- **Checks:** `dns` crit, hold 120, "Pi-hole is not answering DNS lookups"; `blocking` warn when turned off; `gravity` notice when the lists are older than 14 days; `update` notice.
- **Tests:** `test_session_is_reused` (two polls, one `POST /api/auth`); `test_expired_session_signs_in_again_once`; `test_429_is_a_problem_about_sessions`; `test_servfail_is_crit`; `test_nxdomain_is_healthy`; `test_lookup_runs_every_five_minutes_not_every_poll`; `test_dns_packet_roundtrip` (build a query, parse a hand-made answer).

### Task 16: OMADA (`omada.py`)

- **Connects by:** controller Open API (controller 5.15.24.21 in the lab). Fields: `url`, `client_id`, `client_secret`, `site` (empty means the first site), `verify` (off). The `connect` help walks through creating the app under Settings > Platform Integration in client credentials mode with a viewer role.
- **Reads:** `GET /api/info` for `omadacId` and version (no sign-in); `POST /openapi/authorize/token?grant_type=client_credentials`; then with `Authorization: AccessToken=<token>`: sites, the site's devices, its clients, and for each switch its ports. The token and its expiry live in `ctx.state`; refresh 60 s before expiry and once on an auth error code.
- **Pure functions:** `device_node(device: dict, ports: list | None, clients: list) -> Node`; `controller_node(info, devices, clients) -> Node`.
- **Nodes:** the controller (key `""`, headline `"3 devices, 27 clients"`), and one per device keyed by MAC with `name` from the controller, icon `switch` or `ap`. Device metrics: `cpu_pct`, `mem_pct`, `uptime_s`, `net_rx_bps`, `net_tx_bps` (from the byte counters through `ctx.rate`), `clients`, and `power_w` with `power_source = "poe"`: for a switch the sum of its ports' PoE watts, for an AP the watts of the switch port it is plugged into when that can be matched by MAC.
- **Checks:** `connected` crit when a device is not connected, hold 120; `firmware` notice when an upgrade is offered.
- **Sections:** switch PORTS (table: Port, Name, Link, PoE W, In, Out); AP RADIOS (table: Band, Channel, Clients, Load); controller DEVICES (table).
- **Tests:** `test_token_is_reused_until_near_expiry`; `test_each_device_becomes_a_node_keyed_by_mac`; `test_disconnected_device_is_crit`; `test_switch_without_poe_has_no_power`; `test_ap_power_comes_from_its_switch_port`; `test_nonzero_error_code_is_a_problem` (Omada answers HTTP 200 with `errorCode` set).

### Task 17: FRIGATE (`frigate.py`)

- **Connects by:** Fields: `url`, `user`, `password`, `verify` (off). Signs in with `POST /api/login` only when `user` is set, cookie kept on the client in `ctx.state`.
- **Reads:** `GET /api/stats`, `GET /api/version`, `GET /api/config` (every 10 minutes, for which cameras are enabled).
- **Pure function:** `read(stats: dict, version: str, enabled: set[str] | None) -> Node`.
- **Metrics:** `cpu_pct` and `mem_pct` (the `frigate.full_system` entry of `cpu_usages`), `gpu_pct`, `disk_pct` (recordings storage), `uptime_s`, `inference_ms` (slowest detector), `cameras_ok`. Headline `"4 of 4 cameras"`.
- **Checks:** `camera:<name>` crit, hold 120, when an enabled camera's `camera_fps` is 0; `detector:<name>` warn when inference is over 100 ms, hold 300; `update` notice when `latest_version` is known and differs.
- **Sections:** CAMERAS (table: Camera, Camera FPS, Detect FPS, Process FPS, Skipped), DETECTORS (kv), STORAGE (bars).
- **Tests:** `test_camera_at_zero_fps_is_crit`; `test_disabled_camera_is_ignored`; `test_percent_strings_are_parsed` (`"12.5%"` and `"12.5"`); `test_unknown_latest_version_is_not_an_update`; `test_stats_without_gpu`.

### Task 18: MAC MINI (`mac.py`)

- **Connects by:** SSH, connection kept. Fields: `host`, `port` (22), `user`, `password` (empty means the key), `power` (off; "Read chip power, needs a sudo rule"). The `connect` help covers Remote Login, adding Argus's key, and the one sudoers line for `powermetrics`.
- **Reads:** one `exec` with `@@` separators: `sysctl -n hw.ncpu hw.memsize kern.boottime`; `top -l 2 -n 0 -s 1 | grep 'CPU usage'`; `memory_pressure | tail -1`; `df -k /System/Volumes/Data`; `netstat -ibn`; `pmset -g therm`; `ps -Aceo pcpu,pmem,comm -r | head -6`; and when `power` is on, `sudo -n powermetrics --samplers cpu_power -n 1 -i 1000 | grep 'Combined Power'`.
- **Pure functions:** `cpu(text) -> float` (100 minus idle of the second line); `memory(text) -> float`; `disk(text) -> float`; `interfaces(text) -> dict`; `thermal(text) -> int` (`CPU_Speed_Limit`); `processes(text) -> list[list]`; `power(text) -> float | None` (milliwatts to watts).
- **Metrics:** standard ones except `temp_c`; `power_w` with `power_source = "chip"` when available.
- **Checks:** `thermal` warn when the speed limit is under 100, hold 120.
- **Sections:** SYSTEM (kv), TOP PROCESSES (table).
- **Tests:** one per pure function, using output captured from this Mac by running the same commands locally; `test_sudo_refusal_gives_no_power_and_one_notice`.

### Task 19: HOME ASSISTANT (`homeassistant.py`)

- **Connects by:** Fields: `url`, `token`, `verify` (off). The `connect` help covers making a long-lived token for an administrator and adding the System Monitor integration with the processor temperature sensor enabled.
- **Reads:** `GET /api/config`, `GET /api/states`, and over a WebSocket kept in `ctx.state` (Soteria's `_Socket` pattern) the command `supervisor/api` with endpoints `/host/info`, `/core/stats`, `/addons`, `/resolution/info`. Without a Supervisor (a container install) those are skipped with one notice.
- **Pure functions:** `power_sensors(states) -> dict[str, float]` (sensors with `device_class` `power` and a numeric state, `kW` converted to W); `system_monitor(states) -> dict` (matches `sensor.system_monitor_processor_use`, `_memory_usage`, `_processor_temperature`, `_last_boot`, and the same names without the prefix for older installs); `summary(config, states, host, core, addons, resolution) -> Node`.
- **Side effect:** every poll replaces `ctx.app.power_sensors` entries with `(watts, now)`.
- **Metrics:** `cpu_pct`, `mem_pct`, `temp_c`, `disk_pct`, `uptime_s`, `unavailable` (entity count), `updates`. Headline `"3 updates, 12 unavailable"` or `"All entities available"`.
- **Checks:** `core` warn when the state in `/api/config` is not `RUNNING`; `health` warn when the resolution center reports unhealthy or issues; `addon:<name>` warn when an add-on set to start on boot is not started; `update` notice with the count.
- **Sections:** ADD-ONS (table: Name, State, Version, Update), UPDATES (table), UNAVAILABLE (table, first 20).
- **Tests:** `test_power_sensor_in_kw_is_converted`; `test_unavailable_power_sensor_is_skipped`; `test_system_monitor_old_and_new_entity_names`; `test_container_install_skips_supervisor_with_one_notice`; `test_stopped_boot_addon_is_warn`; `test_socket_is_reused`.

---

### Task 20: Samples, container and README

**Files:**
- Modify: `argus/__main__.py`, `argus/net.py`
- Create: `Dockerfile`, `docker-compose.yml`, `unraid/argus-monitor.xml`, `unraid/icon.png`, `.github/workflows/build.yml`, `README.md`
- Test: `tests/test_sample.py`

**Interfaces:**
- Produces: `python -m argus sample <system-id>` writes every raw answer of one poll to `<config>/samples/<system-id>/<n>-<name>.txt` through a recording hook in `net.client` and `net.ssh_run`, passing each through `redact(text, secrets) -> str`, which removes the system's stored secrets, anything matching a token, cookie or password header, MAC addresses (kept as `AA:BB:CC:00:00:NN` so relations survive) and serial numbers.

- [ ] **Step 1:** Write `tests/test_sample.py`: `test_redact_removes_stored_secrets`; `test_redact_removes_auth_headers_and_cookies`; `test_redact_keeps_mac_relations` (the same MAC maps to the same stand-in twice). Run. Expected: FAIL.
- [ ] **Step 2:** Implement the recorder and the `sample` command. Run. Expected: pass.
- [ ] **Step 3:** Write the `Dockerfile` (Soteria's, without git; `EXPOSE 8585`; health check on `/api/health`), `docker-compose.yml` and the Unraid template with: port 8585; `/config` at `/mnt/user/appdata/argus`; read-only `/proc` to `/host/proc`, `/sys` to `/host/sys`, `/var/local/emhttp` to `/host/emhttp`; optional Docker socket; `TZ`. The README explains adding `--runtime=nvidia` under Extra Parameters for the GPU numbers. Copy Soteria's workflow with the image name changed.
- [ ] **Step 4:** Run `docker build -t argus-monitor .` then `docker run --rm -e ARGUS_DEMO=1 -p 8585:8585 argus-monitor` and open the page. Expected: the demo dashboard, and `docker ps` shows the container healthy after a minute.
- [ ] **Step 5:** Write `README.md` in Soteria's voice: what it watches (the table from the spec), install, how it works, the known limits from the spec word for word, the Docker socket warning with the socket proxy alternative, adding a system, development, credits. Screenshots from demo mode. Run `grep -rn $'\\u2014' . --include='*.md' --include='*.py' --include='*.js' --include='*.css'` (the em dash character). Expected: no output.
- [ ] **Step 6:** Commit: `Add the container, the sample command and the README`.

### Task 21: The real lab

Needs Brian at the keyboard for the logins. Argus runs on the Mac mini with `ARGUS_CONFIG_DIR=./config python -m argus`.

- [ ] **Step 1:** For each of PI-HOLE, HOME ASSISTANT, OMADA, PFSENSE, MAC MINI, FRIGATE: Brian fills in SETUP and presses SAVE AND TEST. On a problem, read the event log, fix the module, add the failing answer as a sample and a test, and repeat until the tile is OK and its numbers match the system's own page.
- [ ] **Step 2:** Run `python -m argus sample <id>` for each, review the files for anything private, and replace the hand-written samples with them. Run `pytest -v`. Expected: all pass.
- [ ] **Step 3:** Install on Unraid from the template (Brian's step), turn on UNRAID and DOCKER, and compare array, disk temperatures and container states with Unraid's own pages. Confirm the `var.ini` and `disks.ini` field names used in Task 12 against the real files.
- [ ] **Step 4:** Leave it running for 24 hours, then check: no alert was sent that Brian would call noise, the database is under 100 MB, and a deliberately stopped test container alerts after 15 minutes and again when started.
- [ ] **Step 5:** Commit the fixes; ask Brian before creating the GitHub repository and pushing.
