#!/usr/bin/env python3
"""Protocol-level health check and bounded recovery for Workspace MCP containers."""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

LOG = logging.getLogger("workspace-mcp-watchdog")
STATE_VERSION = 1
FAILURES_BEFORE_RESTART = 2
RESTART_COOLDOWN_SECONDS = 3600
RESTART_WINDOW_SECONDS = 86400
MAX_RESTARTS_PER_WINDOW = 3


@dataclass(frozen=True)
class Target:
    name: str
    minimum_tools: int
    required_tools: frozenset[str]
    forbidden_tools: frozenset[str] = frozenset()


class ProbeResult(NamedTuple):
    ok: bool
    detail: str
    policy_violation: bool = False


GMAIL_FORBIDDEN_TOOLS = frozenset(
    {
        "send_gmail_message",
        "list_gmail_filters",
        "manage_gmail_filter",
    }
)

TARGETS = (
    Target(
        "workspace-business-mcp",
        20,
        frozenset(
            {
                "search_gmail_messages",
                "draft_gmail_message",
                "search_drive_files",
                "get_doc_content",
            }
        ),
        GMAIL_FORBIDDEN_TOOLS
        | frozenset({"list_calendars", "list_tasks", "get_presentation"}),
    ),
    Target(
        "workspace-personal-mcp",
        30,
        frozenset(
            {
                "search_gmail_messages",
                "draft_gmail_message",
                "search_drive_files",
                "get_doc_content",
                "list_calendars",
            }
        ),
        GMAIL_FORBIDDEN_TOOLS,
    ),
)

TARGETS_BY_NAME = {target.name: target for target in TARGETS}


def run_command(args: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def validate_probe_payload(target: Target, raw_stdout: str) -> ProbeResult:
    try:
        payload = json.loads(raw_stdout.strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError):
        return ProbeResult(False, "protocol probe returned invalid JSON")
    if not isinstance(payload, dict):
        return ProbeResult(False, "protocol probe returned non-object JSON")
    if payload.get("ok") is not True:
        return ProbeResult(False, f"protocol probe reported failure: {payload}")
    raw_names = payload.get("tool_names")
    if not isinstance(raw_names, list) or not all(
        isinstance(name, str) for name in raw_names
    ):
        return ProbeResult(False, "protocol probe returned invalid tool_names")
    names = set(raw_names)
    count = payload.get("tool_count")
    if isinstance(count, bool) or not isinstance(count, int):
        return ProbeResult(False, f"tool count {count!r} is not an integer")
    if count < target.minimum_tools or len(names) < target.minimum_tools:
        return ProbeResult(
            False,
            f"tool count {count!r} (unique {len(names)}) is below {target.minimum_tools}",
        )
    forbidden = sorted(target.forbidden_tools & names)
    if forbidden:
        return ProbeResult(
            False,
            f"forbidden tools exposed: {', '.join(forbidden)}",
            policy_violation=True,
        )
    missing = sorted(target.required_tools - names)
    if missing:
        return ProbeResult(False, f"required tools missing: {', '.join(missing)}")
    return ProbeResult(
        True, f"{count} tools in {payload.get('duration_seconds', '?')}s"
    )


def protocol_probe_result(target: Target) -> ProbeResult:
    command = [
        "docker",
        "exec",
        target.name,
        ".venv/bin/workspace-cli",
        "--url",
        "http://127.0.0.1:8000/mcp",
        "--no-auth",
        "--timeout",
        "30",
        "--json",
        "list",
    ]
    try:
        result = run_command(command, timeout=40)
    except subprocess.TimeoutExpired:
        return ProbeResult(False, "protocol probe exceeded 40 seconds")
    except OSError as exc:
        return ProbeResult(False, f"protocol probe command failed: {exc}")
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()[-500:]
        return ProbeResult(False, f"protocol probe exited {result.returncode}: {detail}")
    return validate_probe_payload(target, result.stdout)


def protocol_probe(target: Target) -> tuple[bool, str]:
    probe = protocol_probe_result(target)
    return probe.ok, probe.detail


def load_state(path: Path) -> dict[str, Any]:
    try:
        state = json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {"version": STATE_VERSION, "targets": {}}
    if (
        not isinstance(state, dict)
        or state.get("version") != STATE_VERSION
        or not isinstance(state.get("targets"), dict)
    ):
        return {"version": STATE_VERSION, "targets": {}}
    return state


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    payload = (json.dumps(state, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(payload)
    temporary.chmod(0o600)
    temporary.replace(path)


def capture_diagnostics(target: Target) -> None:
    for command in (
        [
            "docker",
            "inspect",
            "--format",
            "{{json .State}}",
            target.name,
        ],
        ["docker", "logs", "--tail", "150", target.name],
    ):
        try:
            result = run_command(command, timeout=20)
        except (subprocess.TimeoutExpired, OSError) as exc:
            LOG.error(
                "diagnostic command failed (%s): %s",
                type(exc).__name__,
                " ".join(command),
            )
            continue
        output = (result.stdout + result.stderr).strip()
        LOG.error(
            "diagnostics for %s (%s):\n%s",
            target.name,
            " ".join(command),
            output[-12000:],
        )


def restart_allowed(target_state: dict[str, Any], now: float) -> tuple[bool, str]:
    raw_timestamps = target_state.get("restart_timestamps", [])
    if not isinstance(raw_timestamps, list):
        raw_timestamps = []
    restarts: list[float] = []
    for value in raw_timestamps:
        if isinstance(value, bool):
            continue
        try:
            ts = float(value)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(ts):
            continue
        if now - ts < RESTART_WINDOW_SECONDS:
            restarts.append(ts)
    restarts.sort()
    target_state["restart_timestamps"] = restarts
    if restarts and now - restarts[-1] < RESTART_COOLDOWN_SECONDS:
        return False, "restart cooldown active"
    if len(restarts) >= MAX_RESTARTS_PER_WINDOW:
        return False, "daily restart limit reached"
    return True, "allowed"


def check_target(target: Target, state: dict[str, Any], now: float) -> bool:
    existing = state["targets"].get(target.name)
    if not isinstance(existing, dict):
        existing = {"consecutive_failures": 0, "restart_timestamps": []}
        state["targets"][target.name] = existing
    target_state = existing
    probe = protocol_probe_result(target)
    target_state["last_check"] = now
    target_state["last_detail"] = probe.detail
    if probe.ok:
        target_state["consecutive_failures"] = 0
        target_state["last_success"] = now
        LOG.info("%s healthy: %s", target.name, probe.detail)
        return True

    try:
        prev_failures = int(target_state.get("consecutive_failures", 0))
    except (TypeError, ValueError):
        prev_failures = 0
    failures = prev_failures + 1
    target_state["consecutive_failures"] = failures

    if probe.policy_violation:
        LOG.critical(
            "%s failed security/policy validation; refusing automatic restart: %s",
            target.name,
            probe.detail,
        )
        return False

    LOG.error(
        "%s failed protocol probe (%s/%s): %s",
        target.name,
        failures,
        FAILURES_BEFORE_RESTART,
        probe.detail,
    )
    if failures < FAILURES_BEFORE_RESTART:
        return False

    allowed, reason = restart_allowed(target_state, now)
    if not allowed:
        LOG.critical(
            "%s remains unhealthy; automatic recovery suppressed: %s",
            target.name,
            reason,
        )
        return False

    capture_diagnostics(target)
    try:
        result = run_command(
            ["docker", "restart", "--time", "30", target.name], timeout=60
        )
    except subprocess.TimeoutExpired:
        LOG.critical("timed out restarting %s after 60 seconds", target.name)
        return False
    except OSError as exc:
        LOG.critical("failed to invoke docker restart for %s: %s", target.name, exc)
        return False
    if result.returncode != 0:
        LOG.critical(
            "failed to restart %s: %s",
            target.name,
            (result.stderr or result.stdout).strip(),
        )
        return False
    target_state.setdefault("restart_timestamps", []).append(now)
    target_state["last_restart"] = now
    time.sleep(15)
    recovery = protocol_probe_result(target)
    target_state["last_detail"] = recovery.detail
    if recovery.ok:
        target_state["consecutive_failures"] = 0
        target_state["last_success"] = time.time()
        LOG.warning(
            "%s recovered after bounded restart: %s", target.name, recovery.detail
        )
        return True
    LOG.critical(
        "%s restart did not restore protocol health: %s",
        target.name,
        recovery.detail,
    )
    return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--state-file",
        type=Path,
        default=Path("/var/lib/workspace-mcp-watchdog/state.json"),
    )
    parser.add_argument(
        "--target", choices=[target.name for target in TARGETS], action="append"
    )
    parser.add_argument(
        "--validate-list-json",
        choices=[target.name for target in TARGETS],
        help="Validate a `workspace-cli --json list` payload from stdin for the given target and exit",
    )
    args = parser.parse_args(argv)
    if args.validate_list_json:
        target = TARGETS_BY_NAME[args.validate_list_json]
        result = validate_probe_payload(target, sys.stdin.read())
        if result.ok:
            print(f"{target.name}: {result.detail}")
            return 0
        print(f"{target.name}: {result.detail}", file=sys.stderr)
        return 1

    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(name)s: %(message)s"
    )
    state = load_state(args.state_file)
    selected = [
        target for target in TARGETS if not args.target or target.name in args.target
    ]
    now = time.time()
    healthy = True
    for target in selected:
        if not check_target(target, state, now):
            healthy = False
        save_state(args.state_file, state)
    return 0 if healthy else 1


if __name__ == "__main__":
    raise SystemExit(main())
