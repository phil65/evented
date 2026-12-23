# AGENTS.md

## Overview

`evented` is a small asyncio library of event sources (file changes, webhooks, IMAP email,
cron schedules) that turn external happenings into typed pydantic `EventData` objects, plus an
`EventManager` that runs sources and fans events out to callbacks. It was built to feed events
to LLM agents (every event has `to_prompt()`), and its configs are used by agentpool.
Two import packages ship in one distribution: `evented` (runtime) and `evented_config`
(config models only, so importing them is cheap).

## Architecture

- `src/evented_config/configs.py`: pydantic/schemez config models. `EventSourceConfig` base,
  subclasses `FileWatchConfig` (`type="file"`), `WebhookConfig` (`"webhook"`), `EmailConfig`
  (`"email"`), `TimeEventConfig` (`"time"`). `EventConfig` is the discriminated union on `type`.
  Each config's `get_event_source()` lazily imports and builds its source.
- `src/evented/base.py`: `EventSource` ABC (async context manager + `events()` async generator)
  and `EventSource.from_config()` factory (`match` on config type, rejects disabled configs).
- Sources (one per file, heavy deps imported lazily inside methods):
  - `file_watcher.py`: `FileSystemEventSource` (watchfiles `awatch`), `ExtensionFilter`.
  - `webhook_watcher.py`: `WebhookEventSource` (FastAPI app + uvicorn server run as a
    background task between `__aenter__`/`__aexit__`; events via an `asyncio.Queue` of
    `max_queue`, 503 when full).
  - `email_watcher.py`: `EmailEventSource` (aioimaplib polling, `filters` -> IMAP criteria);
    `email_state.py`: handled UIDs in `EmailConfig.state_file`, saved after the consumer took the
    next event (at-least-once), valid for one UIDVALIDITY.
  - `timed_watcher.py`: `TimeEventSource` (croniter schedule, optional timezone/skip_missed).
- `src/evented/event_data.py`: `EventData` (abstract `to_prompt()`, frozen, Jinja `format()`
  via jinjarope using the config's `template`) and subclasses `FileEventData`, `EmailEventData`,
  `TimeEventData`, `WebhookEventData`, `FunctionResultEventData`.
- `src/evented/event_manager.py`: `EventManager`. `add_source(config)` enters the source and
  spawns a task that pulls `events()` and calls `emit_event()` -> all callbacks (sync or async).
  Convenience adders: `add_file_watch`, `add_webhook`, `add_timed_event`, `add_email_watch`.
  Decorators: `track()` (emits a `FunctionResultEventData` per call, success or error) and
  `poll()`. Usable as `async with EventManager(configs) as m:`.
- Helpers: `helpers.py` (`execute` sync/async callables, `run_background`), `log.py`
  (`get_logger`, prefixes `evented.`), `now.py` (`get_now`, UTC by default).

Flow: config -> `EventSource.from_config` -> `async with source` -> `events()` ->
`EventManager._process_events` -> `emit_event` -> callbacks.

## Where to look

| Task | Location |
| --- | --- |
| Add a new event source | new `src/evented/<x>_watcher.py`, config in `src/evented_config/configs.py` (add to `EventConfig` union), `base.py` factory, exports in both `__init__.py` |
| Change config fields / JSON schema | `src/evented_config/configs.py` |
| Event payload types / prompt text | `src/evented/event_data.py` |
| Callback dispatch, decorators | `src/evented/event_manager.py` |
| Public API | `src/evented/__init__.py`, `src/evented_config/__init__.py` |
| Tests | `tests/` (one file per source: `test_file_watcher.py`, `test_webhook_*.py`, `test_email_watcher.py`, `test_time_events.py`; manager: `test_manager*.py`; `test_events_and_helpers.py`) |
| CI | `.github/workflows/build.yml`, `.github/workflows/documentation.yml` |
| Task shortcuts | `duties.py` |

## Commands

```bash
uv sync --all-extras                 # setup (default groups: dev, lint, docs)
uv run pytest -n auto                # tests (asyncio_mode = "auto", pytest-xdist)
uv run ruff check . && uv run ruff format --check .
uv run ty check                      # type check, checks src/ only; warnings fail CI
uv run deptry src                    # declared vs imported dependencies
uv run mknodes build          # docs (or: uv run duty build / duty serve)
uv run duty lint                     # ruff fix + format + ty
uv build
```

CI (`build.yml`): one lint job (ruff check + format, `ty check`), then `pytest -n auto` on
Linux/macOS/Windows for 3.14 and 3.15, plus 3.16 (pre-release) and free-threaded 3.14t, both
allowed to fail. Branch pushes run a core matrix (Linux 3.14, 3.15, 3.14t; Windows 3.14); tags, PRs
and the weekly run the full one. Coverage only in the Linux 3.14 job.

## Conventions

- Python >= 3.14, no `from __future__ import annotations` (PEP 649; banned via ruff TID251), PEP 695 generics/`type`.
- Typing-only imports go under `TYPE_CHECKING`. Optional deps (`watchfiles`, `fastapi`,
  `uvicorn`, `aioimaplib`, `croniter`) are imported inside functions so `import evented`
  works without the `all` extra.
- Config models subclass `schemez.Schema` (`extra="forbid"`, attribute docstrings become field
  descriptions), so unknown kwargs raise. Keep the field docstrings.
- Google-style docstrings, ruff line length 100, preview formatting.
- Tests: plain pytest functions, async tests need no marker.

## Specs

| Spec | URL | Targets | Code | Update check |
|---|---|---|---|---|
| IMAP4rev1 (via aioimaplib); messages parsed as RFC 5322 | https://www.rfc-editor.org/rfc/rfc3501 | IMAP4rev1 (RFC 3501) | `src/evented/email_watcher.py` | https://github.com/bamthomas/aioimaplib/releases |
| Cron expressions (croniter syntax) | https://github.com/pallets-eco/croniter | croniter >= 8 (7.0 and 8.0 changed what some expressions mean) | `src/evented/timed_watcher.py` | same URL |
| Webhook HMAC signature | https://docs.github.com/en/webhooks/using-webhooks/validating-webhook-deliveries | GitHub scheme: `X-Hub-Signature-256: sha256=<hex>` (preferred), legacy `X-Hub-Signature: sha1=<hex>`, bare SHA-256 hex accepted; invalid -> HTTP 401 | `src/evented/webhook_watcher.py` (`_verify_signature`) | n/a |

## Pitfalls

- Copier-managed project (`.copier-answers.yml`, template `copier-phil65`): don't hand-edit
  template-owned files (workflows, `duties.py`, `.pre-commit-config.yaml`, most of
  `pyproject.toml`); add dependencies below the `# Only add below (Copier)` markers.
- Source backends need the `all` extra (`uv sync --all-extras`); tests rely on it.
- `EventData` is abstract: build events from a concrete subclass, never `EventData.create()`.
- FastAPI resolves handler annotations at runtime; with postponed annotations a
  `TYPE_CHECKING`-only type breaks routes (see the annotation fix in `webhook_watcher.py`).
- `WebhookEventSource` binds `WebhookConfig.host` (default `127.0.0.1`; warns when a non-loopback
  host has no secret); `EmailEventSource` talks to a real IMAP server (tests use aioimaplib's
  `MockImapServer`).
  Unit tests must not start them against real services.
- `EventManager.poll()` registers observers in `_observers`, but nothing dispatches to them yet.
- `EventManager` keeps one processing task per source (`_tasks`); `remove_source()` cancels
  and awaits it before exiting the source.
- Hooks (prek): ruff and ty on every commit, the full pytest suite on push (`prek install`
  sets up the pre-push hook).
- Sources must let `CancelledError` propagate out of `events()` (don't catch it to end the
  generator): `EventManager.remove_source()` and callers' timeouts rely on it.
- `FileWatchConfig.ignore_paths` are absolute path prefixes (watchfiles `DefaultFilter`), not
  glob patterns. watchfiles' default ignores (`.git`, `__pycache__`, ...) always apply.
- Schedules: croniter < 7 computes wrong times around DST changes, hence the `>=8` floor. Compute
  delays from timestamps (`_seconds_between`), never by subtracting datetimes of one timezone.
- uvicorn calls `sys.exit()` when it cannot bind; `WebhookEventSource._serve` turns that into
  `RuntimeError` (SystemExit in a task would stop the caller's event loop).
