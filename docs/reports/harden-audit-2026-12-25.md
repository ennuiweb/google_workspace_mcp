# Hardening Audit — `google-workspace-mcp` (2026-12-25)

Scope: Ennui-fork code (`ops/`, `docker-compose.yml`, `core/attachment_storage.py`, `core/server.py`, `auth/oauth_callback_server.py`, `core/cli.py`, `core/tool_registry.py`) and Ennui-owned documentation (`AGENTS.md`, `.aimemory/memory.md`, `ops/README.md`). Upstream code was kept untouched except for minimal, surgical fail-closed fixes.

Security invariants verified:
- `gmail:drafts` draft-only Gmail policy (`send_gmail_message`, `list_gmail_filters`, `manage_gmail_filter` disabled; `draft_gmail_message` enabled).
- Strict two-account isolation (`workspace-business-mcp` on `127.0.0.1:8802` with `.env.business` + `./business/data:/data` and no Calendar/Tasks/Slides; `workspace-personal-mcp` on `127.0.0.1:8803` with `.env.personal` + `./personal/data:/data`).
- Signed short-lived HTTP attachment downloads (`WORKSPACE_ATTACHMENT_SIGNING_SECRET` >= 32 bytes, 5-minute HMAC expiry).

---

## Prioritized Findings

### P0 — Implemented

1. **Fail-open tool filtering on FastMCP removal/introspection errors (`core/tool_registry.py`)**
   - **Risk:** `filter_server_tools()` caught `AttributeError`/`Exception` from `server.local_provider.remove_tool()` with a warning and continued. Similarly, if FastMCP internal `_components` layout changed while tools were tracked, `get_tool_components()` silently returned `{}`. Under `--permissions gmail:drafts` or `--read-only`, either failure would leave `send_gmail_message` registered and callable.
   - **Fix:** Fail closed (`raise RuntimeError`) when `--permissions` or `--read-only` is active and either component introspection returns empty for tracked tools or `remove_tool()` fails.
   - **Verification:** `tests/core/test_production_policy.py` (`TestFailClosedToolFiltering`).

2. **Deploy rollout & watchdog did not validate `gmail:drafts` or cross-account boundaries (`ops/deploy-hetzner.sh`, `ops/workspace_mcp_watchdog.py`)**
   - **Risk:** `ops/deploy-hetzner.sh` invoked `workspace-cli ... --json list` without inspecting its JSON output (zero tools or an exposed `send_gmail_message` still exited 0 and skipped rollback). `ops/workspace_mcp_watchdog.py` checked only `minimum_tools` and `required_tools`, not `forbidden_tools` (`send_gmail_message`, Gmail filter tools, or personal-only tools on business).
   - **Fix:** Added `forbidden_tools` and `draft_gmail_message` sentinel checks to `TARGETS` in `ops/workspace_mcp_watchdog.py`, added `--validate-list-json <service>` CLI mode, and wired `ops/deploy-hetzner.sh` to validate `workspace-cli --json list` output via `--validate-list-json` (triggering automatic rollback on failure). Watchdog logs `CRITICAL` on policy violations without restart-looping.
   - **Verification:** `tests/core/test_workspace_mcp_watchdog.py`, `tests/core/test_production_policy.py`.

3. **Watchdog crash & state-loss failure modes (`ops/workspace_mcp_watchdog.py`, `ops/systemd/workspace-mcp-watchdog.service`)**
   - **Risk:**
     - `docker restart` did not catch `subprocess.TimeoutExpired` or `OSError`, crashing the entire run before checking the second container or calling `save_state()`.
     - `load_state()` crashed with `AttributeError` on valid non-dict JSON (`[]`, `null`, `"str"`), contradicting `ops/README.md`.
     - `restart_allowed()` assumed `restart_timestamps` was pre-sorted and numeric.
     - `validate_probe_payload()` accepted `bool` as `int` and raised `TypeError` on non-list `tool_names`.
     - `TimeoutStartSec=180` was shorter than a single-target worst-case probe + diagnostics + restart + recovery cycle (~195s), risking systemd SIGTERM before `save_state()`.
   - **Fix:** Caught `(TimeoutExpired, OSError)` on restart/probe/diagnostics, hardened `load_state()`/`restart_allowed()`/`validate_probe_payload()`, created temp state file with `0o600` directly, persisted state after each target, and raised `TimeoutStartSec` to `300`.
   - **Verification:** `tests/core/test_workspace_mcp_watchdog.py`.

### P1 — Implemented

4. **No automated regression test for `docker-compose.yml` production policy (`tests/core/test_production_policy.py`)**
   - **Risk:** An upstream rebase or accidental compose edit could drop `--permissions gmail:drafts`, open `0.0.0.0` ports, share `/data` volumes, or drop `FASTMCP_STREAMABLE_HTTP_SESSION_IDLE_TIMEOUT: "900"` without failing `pytest`.
   - **Fix:** Added deterministic tests parsing `docker-compose.yml` and verifying loopback bindings, isolated env/data mounts, `--single-user`, `gmail:drafts` end-to-end tool filtering against `gmail.gmail_tools`, and alignment with `ops/workspace_mcp_watchdog.py`.

5. **Unbounded expired attachment accumulation & overlong filenames (`core/attachment_storage.py`)**
   - **Risk:** `AttachmentStorage.cleanup_expired()` was never called anywhere; unretrieved or post-expiry attachments accumulated on disk and in `_metadata` until container restart. Very long filenames (>255 bytes) could raise `ENAMETOOLONG`.
   - **Fix:** Invoked `self.cleanup_expired()` in `save_attachment()` and bounded saved filename byte length to `<= 240` bytes while preserving UUID uniqueness and extension.
   - **Verification:** `tests/core/test_attachment_storage.py`.

6. **Missing hardening headers on `/attachments/{file_id}` (`core/server.py`, `auth/oauth_callback_server.py`)**
   - **Risk:** Served untrusted email/Drive attachments with `Cache-Control: private, no-store` only, omitting `X-Content-Type-Options: nosniff` and `Referrer-Policy: no-referrer` (risk of MIME sniffing or signed-URL leakage in `Referer` headers).
   - **Fix:** Added both headers to `cache_headers` on all attachment responses (success and error).
   - **Verification:** `tests/core/test_attachment_route.py`, `tests/auth/test_oauth_callback_server.py`.

7. **Deploy script rollback exit-code & lock-dir guards (`ops/deploy-hetzner.sh`)**
   - **Risk:** Missing lock parent directory failed before acquiring `flock`; empty `docker inspect` metadata would tag an empty ref; `rollback_active()` did not capture/preserve `$?` explicitly and `trap - ERR` remained active during post-rollout rollback-tag cleanup.
   - **Fix:** Added `mkdir -p` for lock parent dir, non-empty image-metadata guard, explicit `$?` preservation in `rollback_active()`, and moved `trap - ERR` immediately after the service rollout loop.

### P2 — Implemented

8. **CLI probe token-dir permissions & timeout validation (`core/cli.py`)**
   - **Risk:** `_get_token_storage()` created `TOKEN_DIR` with default umask (`0o755`), and `--timeout <= 0` or `NaN` was accepted.
   - **Fix:** Enforce `0o700` on `TOKEN_DIR` and reject non-positive/non-finite `--timeout` via `parser.error()`.
   - **Verification:** `tests/core/test_cli_probe.py`.

9. **Documentation drift (`ops/README.md`, `.aimemory/memory.md`)**
   - **Risk:** Neither doc recorded `--permissions gmail:drafts` (added in `0c2d4a7a`); `ops/README.md` listed `install-watchdog.sh` and `workspace-mcp-watchdog` immediately after async `start-deploy-hetzner.sh` without waiting for the transient systemd unit to finish.
   - **Fix:** Updated `.aimemory/memory.md` and `ops/README.md` to match current compose permissions, deploy validation, and safe post-unit sequencing. Verified `AGENTS.md` passes `oskar-agents-lint` with no changes needed.

---

## Intentionally Deferred (Upstream Divergence / Out of Scope)

- **Unsigned localhost fallback in `core/attachment_storage.py:get_attachment_url()` when `WORKSPACE_EXTERNAL_URL` is unset:** Existing upstream test `tests/gmail/test_get_gmail_attachment_content.py` exercises `get_transport_mode() == "http"` without `WORKSPACE_ATTACHMENT_SIGNING_SECRET`. Production (`WORKSPACE_EXTERNAL_URL` set) and `core/server.py:serve_attachment()` already fail closed (raising `RuntimeError` / returning HTTP 403), so altering the local fallback would break upstream parity for no production gain.
- **Upstream `README.md` / `README_NEW.md` / `SECURITY.md`:** Left untouched to minimize upstream merge conflicts; Ennui-specific operational docs live cleanly in `AGENTS.md`, `.aimemory/memory.md`, and `ops/README.md`.
- **Full end-to-end Bash 4+ stub test of `ops/deploy-hetzner.sh` on macOS:** `ops/deploy-hetzner.sh` uses `declare -A` (Bash 4+, present on Hetzner Ubuntu), whereas macOS ships Bash 3.2. Syntax (`bash -n` on bash 4+ / visual + static audit) and Python validator (`--validate-list-json`) are verified locally; live deploy testing stays out of scope under the no-live-deploy boundary.
