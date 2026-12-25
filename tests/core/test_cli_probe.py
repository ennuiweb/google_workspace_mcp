from types import SimpleNamespace

import pytest

from core import cli


class FakeClient:
    auth = "unset"

    def __init__(self, _url, auth=None):
        FakeClient.auth = auth

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def list_tools(self):
        return [
            SimpleNamespace(name="z_tool", description="Z"),
            SimpleNamespace(name="a_tool", description="A"),
        ]

    async def call_tool(self, name, arguments):
        assert name == "read_tool"
        assert arguments == {"limit": 2}
        return SimpleNamespace(
            is_error=False,
            content=[SimpleNamespace(text='{"result": "ok"}')],
        )


@pytest.mark.asyncio
async def test_internal_json_probe_skips_oauth(monkeypatch, capsys):
    monkeypatch.setattr(cli, "Client", FakeClient)
    monkeypatch.setattr(
        cli, "_build_oauth", lambda: pytest.fail("OAuth should not be initialized")
    )

    await cli._list_tools("http://localhost/mcp", use_auth=False, json_output=True)

    assert FakeClient.auth is None
    payload = cli.json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["tool_count"] == 2
    assert payload["tool_names"] == ["a_tool", "z_tool"]


@pytest.mark.asyncio
async def test_probe_failure_is_machine_readable(monkeypatch, capsys):
    class BrokenClient(FakeClient):
        async def __aenter__(self):
            raise RuntimeError("secret detail must not be emitted")

    monkeypatch.setattr(cli, "Client", BrokenClient)

    with pytest.raises(SystemExit):
        await cli._list_tools("http://localhost/mcp", use_auth=False, json_output=True)

    payload = cli.json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["error_type"] == "RuntimeError"
    assert "secret detail" not in str(payload)


@pytest.mark.asyncio
async def test_internal_call_skips_oauth(monkeypatch, capsys):
    monkeypatch.setattr(cli, "Client", FakeClient)
    monkeypatch.setattr(
        cli, "_build_oauth", lambda: pytest.fail("OAuth should not be initialized")
    )

    await cli._call_tool(
        "http://localhost/mcp",
        "read_tool",
        ["limit=2"],
        use_auth=False,
    )

    assert cli.json.loads(capsys.readouterr().out) == {"result": "ok"}


def test_cli_rejects_non_positive_timeout(monkeypatch):
    monkeypatch.setattr(cli.sys, "argv", ["workspace-cli", "--timeout", "0", "list"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2


def test_token_storage_creates_restricted_token_dir(monkeypatch, tmp_path):
    cli_home = tmp_path / "home"
    token_dir = cli_home / "cli-tokens"
    key_path = cli_home / ".cli-encryption-key"
    monkeypatch.setattr(cli, "CLI_HOME", str(cli_home))
    monkeypatch.setattr(cli, "TOKEN_DIR", str(token_dir))
    monkeypatch.setattr(cli, "KEY_PATH", str(key_path))

    cli._get_token_storage()

    assert (token_dir.stat().st_mode & 0o777) == 0o700
    assert (key_path.stat().st_mode & 0o777) == 0o600
