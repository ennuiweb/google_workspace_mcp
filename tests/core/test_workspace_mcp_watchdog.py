import io
import json
import logging
import subprocess
from types import SimpleNamespace

from ops import workspace_mcp_watchdog as watchdog


def test_protocol_probe_validates_count_and_sentinels(monkeypatch):
    target = watchdog.Target("test", 2, frozenset({"one", "two"}))
    payload = {
        "ok": True,
        "tool_count": 2,
        "tool_names": ["one", "two"],
        "duration_seconds": 0.1,
    }
    monkeypatch.setattr(
        watchdog,
        "run_command",
        lambda *_args, **_kwargs: SimpleNamespace(
            returncode=0, stdout=json.dumps(payload), stderr=""
        ),
    )

    assert watchdog.protocol_probe(target)[0] is True


def test_validate_probe_payload_rejects_forbidden_tools_and_malformed_types():
    target = watchdog.Target(
        "workspace-business-mcp",
        2,
        frozenset({"draft_gmail_message", "search_gmail_messages"}),
        frozenset({"send_gmail_message", "list_calendars"}),
    )

    exposed_send = json.dumps(
        {
            "ok": True,
            "tool_count": 3,
            "tool_names": [
                "draft_gmail_message",
                "search_gmail_messages",
                "send_gmail_message",
            ],
        }
    )
    result = watchdog.validate_probe_payload(target, exposed_send)
    assert result.ok is False
    assert result.policy_violation is True
    assert "send_gmail_message" in result.detail

    bool_count = json.dumps(
        {
            "ok": True,
            "tool_count": True,
            "tool_names": ["draft_gmail_message", "search_gmail_messages"],
        }
    )
    assert watchdog.validate_probe_payload(target, bool_count).ok is False

    bad_names = json.dumps({"ok": True, "tool_count": 2, "tool_names": None})
    assert watchdog.validate_probe_payload(target, bad_names).ok is False


def test_policy_violation_logs_critical_without_restarting(monkeypatch, caplog):
    target = watchdog.Target(
        "workspace-business-mcp",
        2,
        frozenset({"draft_gmail_message", "search_gmail_messages"}),
        frozenset({"send_gmail_message"}),
    )
    payload = json.dumps(
        {
            "ok": True,
            "tool_count": 3,
            "tool_names": [
                "draft_gmail_message",
                "search_gmail_messages",
                "send_gmail_message",
            ],
        }
    )
    commands = []

    def fake_run(args, timeout):  # noqa: ARG001
        commands.append(args)
        return SimpleNamespace(returncode=0, stdout=payload, stderr="")

    monkeypatch.setattr(watchdog, "run_command", fake_run)
    state = {"version": 1, "targets": {target.name: {"consecutive_failures": 5, "restart_timestamps": []}}}

    with caplog.at_level(logging.CRITICAL):
        assert watchdog.check_target(target, state, now=1000.0) is False

    assert all(cmd[:2] != ["docker", "restart"] for cmd in commands)
    assert any("refusing automatic restart" in rec.message for rec in caplog.records)


def test_restart_timeout_is_caught_and_does_not_crash_watchdog(monkeypatch, caplog):
    target = watchdog.Target("workspace-business-mcp", 2, frozenset({"one", "two"}))
    state = {
        "version": 1,
        "targets": {
            target.name: {"consecutive_failures": 1, "restart_timestamps": []}
        },
    }

    def fake_run(args, timeout):  # noqa: ARG001
        if args[:2] == ["docker", "restart"]:
            raise subprocess.TimeoutExpired(args, timeout)
        if args[:2] == ["docker", "exec"]:
            return SimpleNamespace(returncode=1, stdout="", stderr="probe failed")
        return SimpleNamespace(returncode=0, stdout="diag", stderr="")

    monkeypatch.setattr(watchdog, "run_command", fake_run)

    with caplog.at_level(logging.CRITICAL):
        assert watchdog.check_target(target, state, now=5000.0) is False

    assert any("timed out restarting" in rec.message for rec in caplog.records)


def test_restart_is_bounded_by_cooldown_and_daily_limit():
    now = 100_000.0
    state = {"restart_timestamps": [now - 100]}
    assert watchdog.restart_allowed(state, now) == (False, "restart cooldown active")

    # Unsorted timestamps and corrupt/non-finite entries should still enforce cooldown safely.
    unsorted = {
        "restart_timestamps": [now - 5000, "bad", True, float("inf"), float("nan"), now - 120]
    }
    assert watchdog.restart_allowed(unsorted, now) == (False, "restart cooldown active")
    assert all(isinstance(v, float) and v < now for v in unsorted["restart_timestamps"])

    non_finite_only = {"restart_timestamps": [float("inf"), float("nan")]}
    assert watchdog.restart_allowed(non_finite_only, now) == (True, "allowed")

    state = {"restart_timestamps": [now - 80000, now - 70000, now - 50000]}
    assert watchdog.restart_allowed(state, now) == (
        False,
        "daily restart limit reached",
    )


def test_corrupt_state_fails_safe(tmp_path):
    path = tmp_path / "state.json"
    for raw in ("not-json", "[]", "null", '"string"', '{"version": 99, "targets": {}}'):
        path.write_text(raw)
        assert watchdog.load_state(path) == {"version": 1, "targets": {}}


def test_save_state_writes_owner_only_file(tmp_path):
    path = tmp_path / "state.json"
    watchdog.save_state(path, {"version": 1, "targets": {}})
    assert (path.stat().st_mode & 0o777) == 0o600
    assert watchdog.load_state(path) == {"version": 1, "targets": {}}


def test_validate_list_json_cli_mode(monkeypatch, capsys):
    valid_biz = {
        "ok": True,
        "tool_count": 20,
        "tool_names": [
            "search_gmail_messages",
            "draft_gmail_message",
            "search_drive_files",
            "get_doc_content",
            *(f"extra_tool_{i}" for i in range(16)),
        ],
        "duration_seconds": 0.2,
    }
    monkeypatch.setattr(watchdog.sys, "stdin", io.StringIO(json.dumps(valid_biz)))
    assert watchdog.main(["--validate-list-json", "workspace-business-mcp"]) == 0
    assert "workspace-business-mcp: 20 tools" in capsys.readouterr().out

    bad_biz = dict(valid_biz, tool_names=[*valid_biz["tool_names"], "send_gmail_message"], tool_count=21)
    monkeypatch.setattr(watchdog.sys, "stdin", io.StringIO(json.dumps(bad_biz)))
    assert watchdog.main(["--validate-list-json", "workspace-business-mcp"]) == 1
    assert "send_gmail_message" in capsys.readouterr().err
