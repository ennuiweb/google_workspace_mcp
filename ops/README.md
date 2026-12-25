# Oskar deployment operations

This fork is the canonical source for the two fixed-account services on `hetzner-ennui-vps-01`. Production runs from `/opt/google-workspace-mcp` and exposes only loopback ports `8802` (business) and `8803` (personal); nginx and `mcp-auth-proxy` own the public OAuth edge.

## Reliability and security policy model

Both services run in `--single-user` mode with explicit `--permissions` enforcing **`gmail:drafts`** (draft-only Gmail: `draft_gmail_message` is exposed, while `send_gmail_message`, `list_gmail_filters`, and `manage_gmail_filter` are removed). Business (`127.0.0.1:8802`) is additionally restricted to Gmail/Drive/Docs/Sheets/Contacts (no Calendar, Tasks, or Slides), and each container mounts an isolated data directory (`./business/data:/data` vs `./personal/data:/data`) and distinct env file (`.env.business` vs `.env.personal`). `core/tool_registry.py` fails closed at startup if permission-based tool removal or introspection fails.

The incident fixed in July 2026 had two contributing lifecycle gaps: requests rejected before a fully initialized MCP session could leave response streams open, and stateful sessions had no idle expiry. The pinned Ennui MCP SDK closes request-owned streams on every early response. The pinned FastMCP fork exposes the SDK idle timeout, configured to 900 seconds in Compose.

`workspace-mcp-watchdog.timer` runs every five minutes. Its probe performs a real MCP initialize and `tools/list` from inside each container, validates a minimum tool count, sentinel tools (including `draft_gmail_message`), and the **absence of forbidden tools** (`send_gmail_message`, Gmail filter tools, and personal-only tools on business), and closes the client normally. Two consecutive transient failures trigger diagnostics and a restart of only the affected container. Recovery is limited to one restart per hour and three per rolling day. Policy violations (forbidden tools exposed), persistent failures, and suppressed restarts are emitted at critical priority in the service journal; policy violations do not trigger automatic restarts.

The shallow `/health` endpoint remains a Docker readiness check. It is intentionally not treated as proof that MCP handshaking works.

## Deploy

Before production rollout, run the unit suite and build the image. The deploy script refuses to build unless the root filesystem has at least 5 GiB free (`MIN_ROOT_FREE_BYTES` can override this for isolated test hosts), and takes a nonblocking host lock so concurrent rollouts fail safely. Preserve the current revision and image ID for rollback. Roll out personal first, verify its protocol probe (validated via `ops/workspace_mcp_watchdog.py --validate-list-json`, including `gmail:drafts` and forbidden-tool checks) and a read-only Google tool, then repeat for business. Start the host rollout through the transient systemd wrapper so an SSH disconnect cannot leave a recreated container stopped.

After both services pass health, protocol/policy, and tool smokes, the script retains exactly the rollback generation captured for that rollout per service, removes older `workspace-mcp-rollback` tags, runs `docker builder prune --force`, and installs/refreshes the watchdog via `./ops/install-watchdog.sh`. It never prunes volumes or unrelated images. No cleanup occurs if validation fails; the active service is recreated from its captured image instead.

```bash
uv sync --locked --extra dev
uv run pytest -m "not integration"
docker compose config --quiet
docker compose build

# Start async rollout in a transient systemd unit (disconnect-safe):
sudo EXPECTED_REV=$(git rev-parse HEAD) ./ops/start-deploy-hetzner.sh /opt/google-workspace-mcp
```

The deploy wrapper prints a transient unit name. **Wait for the unit to finish** before running manual post-deploy checks (`deploy-hetzner.sh` already runs `install-watchdog.sh` upon completion):

```bash
journalctl -fu <unit>
systemctl show <unit> -p Result -p ExecMainStatus
# Require Result=success and ExecMainStatus=0, then optionally run an immediate check:
sudo /usr/local/sbin/workspace-mcp-watchdog
```

Useful production checks:

```bash
docker compose ps
docker exec workspace-business-mcp .venv/bin/workspace-cli --url http://127.0.0.1:8000/mcp --no-auth --timeout 30 --json list
docker exec workspace-personal-mcp .venv/bin/workspace-cli --url http://127.0.0.1:8000/mcp --no-auth --timeout 30 --json list
docker exec workspace-business-mcp .venv/bin/workspace-cli --url http://127.0.0.1:8000/mcp --no-auth --timeout 30 call list_gmail_labels
docker exec workspace-personal-mcp .venv/bin/workspace-cli --url http://127.0.0.1:8000/mcp --no-auth --timeout 30 call list_calendars
systemctl status workspace-mcp-watchdog.timer
journalctl -u workspace-mcp-watchdog.service --since today
```

## External attachment downloads

Temporary Drive and Gmail downloads for remote MCP clients use short-lived signed URLs. Set these host-only values in both `.env.business` and `.env.personal` (never commit them):

```dotenv
WORKSPACE_EXTERNAL_URL=https://<account-public-origin>
WORKSPACE_ATTACHMENT_SIGNING_SECRET=<independent high-entropy secret>
```

Nginx must route `^~ /attachments/` directly to that account's loopback backend, rather than through `mcp-auth-proxy`; the application validates the signed URL before serving a file. Preserve HTTPS, set `access_log off` for this bearer-token route, and do not use a shared signing secret between the business and personal services. Attachment links expire after five minutes, while stored files remain temporary and expire independently.

## Rollback

If a health, protocol, or tool smoke fails, the deploy script automatically retags the captured image and recreates the affected service; cleanup is skipped. For a manual rollback, use the retained `workspace-mcp-rollback:<timestamp>-<service>` tag as the service image, then recreate only that service. Checkout the recorded pre-deploy revision, restore its Compose file if necessary, rebuild, and recreate only the affected service. Do not delete or replace `business/data`, `personal/data`, `.env.business`, `.env.personal`, or `client_secret.json`; those are host-owned state and secrets.

The watchdog state is diagnostic only. A corrupt state file fails safe to an empty state, and deleting it is not required for application rollback.
