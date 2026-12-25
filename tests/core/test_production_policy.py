"""Regression tests for Ennui production security policy and fail-closed tool filtering."""

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from fastmcp import FastMCP

from auth.permissions import (
    get_all_permission_scopes,
    parse_permissions_arg,
    set_permissions,
)
from auth.scopes import GMAIL_SEND_SCOPE, set_read_only
from core.tool_registry import filter_server_tools, get_tool_components
from ops import workspace_mcp_watchdog as watchdog


REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_PATH = REPO_ROOT / "docker-compose.yml"


def _load_compose() -> dict:
    return yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))


def _extract_permissions_args(command: list[str]) -> list[str]:
    idx = command.index("--permissions")
    perms: list[str] = []
    for item in command[idx + 1 :]:
        if item.startswith("--"):
            break
        perms.append(item)
    return perms


@pytest.fixture(autouse=True)
def _reset_global_policy_state():
    set_permissions(None)
    set_read_only(False)
    yield
    set_permissions(None)
    set_read_only(False)


class TestProductionComposePolicy:
    """Verify docker-compose.yml preserves draft-only Gmail and two-account isolation."""

    def test_two_account_isolation_and_loopback_bindings(self):
        compose = _load_compose()
        services = compose["services"]
        assert set(services) == {"workspace-business-mcp", "workspace-personal-mcp"}

        biz = services["workspace-business-mcp"]
        pers = services["workspace-personal-mcp"]

        assert biz["ports"] == ["127.0.0.1:8802:8000"]
        assert pers["ports"] == ["127.0.0.1:8803:8000"]
        assert biz["env_file"] == [".env.business"]
        assert pers["env_file"] == [".env.personal"]
        assert "./business/data:/data" in biz["volumes"]
        assert "./personal/data:/data" in pers["volumes"]
        assert (
            biz["environment"]["FASTMCP_STREAMABLE_HTTP_SESSION_IDLE_TIMEOUT"] == "900"
        )
        assert (
            pers["environment"]["FASTMCP_STREAMABLE_HTTP_SESSION_IDLE_TIMEOUT"] == "900"
        )

    def test_both_services_enforce_gmail_drafts_and_single_user(self):
        compose = _load_compose()
        services = compose["services"]

        biz_cmd = services["workspace-business-mcp"]["command"]
        pers_cmd = services["workspace-personal-mcp"]["command"]

        assert "--single-user" in biz_cmd
        assert "--single-user" in pers_cmd

        biz_perms = parse_permissions_arg(_extract_permissions_args(biz_cmd))
        pers_perms = parse_permissions_arg(_extract_permissions_args(pers_cmd))

        assert biz_perms["gmail"] == "drafts"
        assert pers_perms["gmail"] == "drafts"

        # Business must not expose personal-only services
        assert "calendar" not in biz_perms
        assert "tasks" not in biz_perms
        assert "slides" not in biz_perms

        # Personal includes its full expected service set
        assert {"gmail", "drive", "docs", "sheets", "slides", "calendar", "tasks", "contacts"} <= set(pers_perms)

        for perms in (biz_perms, pers_perms):
            set_permissions(perms)
            assert GMAIL_SEND_SCOPE not in get_all_permission_scopes()

    def test_compose_gmail_drafts_filters_out_send_and_filter_tools(self):
        import gmail.gmail_tools as gmail_tools

        compose = _load_compose()
        biz_perms = parse_permissions_arg(
            _extract_permissions_args(compose["services"]["workspace-business-mcp"]["command"])
        )

        test_server = FastMCP("policy-test")
        for fn in (
            gmail_tools.search_gmail_messages,
            gmail_tools.draft_gmail_message,
            gmail_tools.send_gmail_message,
            gmail_tools.list_gmail_filters,
            gmail_tools.manage_gmail_filter,
        ):
            test_server.tool()(fn)

        set_permissions(biz_perms)
        filter_server_tools(test_server)

        remaining = set(get_tool_components(test_server))
        assert "draft_gmail_message" in remaining
        assert "search_gmail_messages" in remaining
        assert "send_gmail_message" not in remaining
        assert "list_gmail_filters" not in remaining
        assert "manage_gmail_filter" not in remaining

    def test_watchdog_targets_align_with_compose_and_forbid_send(self):
        compose = _load_compose()
        assert set(watchdog.TARGETS_BY_NAME) == set(compose["services"])
        for target in watchdog.TARGETS:
            assert "draft_gmail_message" in target.required_tools
            assert "send_gmail_message" in target.forbidden_tools
            assert "list_gmail_filters" in target.forbidden_tools
            assert "manage_gmail_filter" in target.forbidden_tools
        assert "list_calendars" in watchdog.TARGETS_BY_NAME["workspace-business-mcp"].forbidden_tools


class TestFailClosedToolFiltering:
    """Ensure security-restricting tool filtering fails closed on removal/introspection errors."""

    def test_permissions_mode_raises_when_remove_tool_unavailable(self):
        def fake_send():
            return None

        fake_send._required_google_scopes = [GMAIL_SEND_SCOPE]
        broken_provider = SimpleNamespace(
            _components={"tool:send_gmail_message@1": SimpleNamespace(fn=fake_send)}
        )
        fake_server = SimpleNamespace(
            local_provider=broken_provider,
            _tracked_tools=["send_gmail_message"],
        )

        set_permissions({"gmail": "drafts"})
        with pytest.raises(RuntimeError, match="Fail-closed"):
            filter_server_tools(fake_server)

    def test_permissions_mode_raises_when_remove_tool_errors(self):
        def fake_send():
            return None

        fake_send._required_google_scopes = [GMAIL_SEND_SCOPE]

        class BrokenProvider:
            _components = {"tool:send_gmail_message@1": SimpleNamespace(fn=fake_send)}

            def remove_tool(self, _name):
                raise ValueError("simulated removal failure")

        fake_server = SimpleNamespace(
            local_provider=BrokenProvider(),
            _tracked_tools=["send_gmail_message"],
        )

        set_permissions({"gmail": "drafts"})
        with pytest.raises(RuntimeError, match="Fail-closed"):
            filter_server_tools(fake_server)

    def test_permissions_mode_raises_when_components_cannot_be_inspected(self):
        fake_server = SimpleNamespace(
            local_provider=SimpleNamespace(),
            _tracked_tools=["send_gmail_message"],
        )

        set_permissions({"gmail": "drafts"})
        with pytest.raises(RuntimeError, match="Fail-closed"):
            filter_server_tools(fake_server)

    def test_read_only_mode_raises_when_remove_tool_fails(self):
        def fake_send():
            return None

        fake_send._required_google_scopes = [GMAIL_SEND_SCOPE]
        fake_server = SimpleNamespace(
            local_provider=SimpleNamespace(
                _components={"tool:send_gmail_message@1": SimpleNamespace(fn=fake_send)}
            ),
            _tracked_tools=["send_gmail_message"],
        )

        set_read_only(True)
        with pytest.raises(RuntimeError, match="Fail-closed"):
            filter_server_tools(fake_server)
