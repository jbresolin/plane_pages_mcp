# Runbook: plane_pages_mcp inside the Baja Plane stack on TrueNAS

What is deployed for Bajabot, and the steps to rebuild, re-scope or
upgrade it. Copy-paste, run by hand as root on TrueNAS.

## What is deployed

- **Plane v1.5.1** (pinned by `APP_RELEASE` in the stack's `.env`), in
  `/mnt/Local/bajabot/plane`, compose project `bajabot-plane`. Public
  address `https://plane.bajasaebrasil.net`.
- **plane_pages_mcp v0.4.0 as a service of that same stack**, named
  `pages-mcp-baja`, defined in `docker-compose.baja.yaml` (this folder has
  the deployed file). Plane's own `docker-compose.yaml` is untouched; the
  stack's `.env` sets
  `COMPOSE_FILE=docker-compose.yaml:docker-compose.baja.yaml`, so plain
  `docker compose` in the folder uses both.
- **Reached from outside only through the stack's Cloudflare Tunnel**
  (account that holds bajasaebrasil.net), at
  `https://planemcp.bajasaebrasil.net/mcp`. The tunnel's `cloudflared` sits
  on its own network `bajabot-plane-tunnel` with only Plane's proxy and the
  MCP, and routes `planemcp` to `http://pages-mcp-baja:8300`. No host port.
- **Settings** in `/mnt/Local/bajabot/plane/pages-mcp.env` (mode 600).
  `pages-mcp.env.example` in this folder shows every line, with
  placeholders.
- **Database role `plane_pages`** with the grants below, including the
  read-only grant on `modules` and `module_issues`.
- **One service token, `bajabot`**, for the workspace `baja-sae-brasil`
  only, with the 20 tools listed under "Bajabot's token".

Do not upgrade Plane past **v1.5.1** for now: from v1.5.2 Plane's page
converter requires a secret header that plane_pages_mcp 0.4.0 does not
send, so every page read and write would fail. See `docs/decisions.md`
(2026-12-14) for what to test after any Plane upgrade.

The steps that upgraded Plane, moved it to the new address and created the
tunnel are on the Plane page "Runbook: Baja Plane on TrueNAS — upgrade,
tunnel, MCP (BAJABOT-4)". This file covers the MCP part.

**The one rule: `verify` must pass before anything writes.** Until it ends
with `verify: ALL CHECKS PASSED`, keep the token `read-only` and do not
give it to Bajabot.

## 0. Shell

```bash
sudo -i
cd /mnt/Local/bajabot/plane
export PAGES_MCP_RELEASE=v0.4.0
PSQL() { docker exec -i bajabot-plane-plane-db-1 sh -c 'exec psql -h 127.0.0.1 -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" "$@"' sh "$@"; }
PSQL -At -c "select slug from workspaces where deleted_at is null"
```

Expect: the workspace slugs, `baja-sae-brasil` among them. Run every later
step in this same shell.

## 1. The restricted database role

The server never uses Plane's own database user. Its role reads a few
tables and writes only pages, page links, work-item relations and one
project column.

```bash
export PAGES_DB_PASSWORD="$(openssl rand -hex 24)"
PSQL <<SQL
CREATE ROLE plane_pages LOGIN PASSWORD '$PAGES_DB_PASSWORD';
GRANT SELECT ON pages, project_pages, projects, workspaces, users, issues TO plane_pages;
GRANT INSERT, UPDATE ON pages, project_pages TO plane_pages;
GRANT SELECT, INSERT, DELETE ON issue_relations TO plane_pages;
GRANT UPDATE (network, updated_at) ON projects TO plane_pages;
GRANT SELECT ON modules, module_issues TO plane_pages;
SQL
```

Expect: `CREATE ROLE` and five `GRANT` lines. If the role exists already,
replace the `CREATE ROLE` line with
`ALTER ROLE plane_pages PASSWORD '$PAGES_DB_PASSWORD';`.

**The modules grant** (last line) lets work items report their modules.
Bajabot uses it to decide what an area lead may change; without it a work
item comes back with no `modules` key and Bajabot treats it as in no area.
It is read-only. To add it alone to an existing role:

```bash
PSQL -c 'GRANT SELECT ON modules, module_issues TO plane_pages;'
```

## 2. The service user and its API key

In Plane, the server acts as one ordinary user:

1. Create or choose the user, member of `baja-sae-brasil`. Role **Admin**,
   because Bajabot's token includes `invite_workspace_member` and Plane
   lets only Admins invite.
2. Add that user to every project Bajabot should see (Plane answers 403
   for the others).
3. Signed in as that user: Profile settings, Personal Access Tokens, a
   token with no expiry. Plane shows it once.

```bash
read -r -p 'service user email: ' SERVICE_USER_EMAIL
read -rs -p 'Plane API key: ' PLANE_API_KEY; echo
export SERVICE_USER_ID="$(PSQL -At -c "SELECT id FROM users WHERE email = '$SERVICE_USER_EMAIL'")"
echo "service user id: $SERVICE_USER_ID"
```

Expect: one UUID.

## 3. Bajabot's token

Mint it with exactly the tools Bajabot is allowed, in its one workspace.
`read-only` stands for the 11 read-only tools; the other 9 are named:

```bash
docker run --rm "jbresolin/plane_pages_mcp:$PAGES_MCP_RELEASE" token new bajabot \
  --workspaces baja-sae-brasil \
  --tools read-only,create_work_item,update_work_item,add_comment,create_page,update_page,add_project_member,invite_workspace_member,assign_to_module,unassign_from_module
read -r -p 'paste the whole SERVICE_TOKEN_BAJABOT=... line: ' SERVICE_TOKEN_LINE
```

Expect: a token starting `ppm_` (shown once: save it in the password
manager; it goes into Bajabot's `PLANE_MCP_TOKEN`, never into this server's
settings) and a line
`SERVICE_TOKEN_BAJABOT=sha256:…:workspaces=baja-sae-brasil:tools=…`.

The 20 tools, for checking:

- read-only (`read-only`): `list_pages`, `search_pages`, `read_page`,
  `list_projects`, `list_work_items`, `get_work_item`, `list_states`,
  `list_labels`, `list_comments`, `list_cycles`, `list_modules`;
- write: `create_work_item`, `update_work_item`, `add_comment`,
  `create_page`, `update_page`, `add_project_member`,
  `invite_workspace_member`, `assign_to_module`, `unassign_from_module`.

Not granted, on purpose: `update_comment` and `delete_comment` (comments
are add-only), `link_work_items` and `unlink_work_items`, `create_project`,
`create_cycle`, `delete_cycle`, `assign_to_cycle`, `unassign_from_cycle`,
`create_module`, `delete_module`.

To change the scope of the existing token, edit the `tools=` part of its
line in `pages-mcp.env` and run `docker compose up -d`; the token itself
stays the same. Bajabot notices within 10 minutes (it lists its tools on a
schedule) and hides the capabilities whose tools are gone.

## 4. Settings file and start

```bash
cd /mnt/Local/bajabot/plane
cat > pages-mcp.env <<EOF
DATABASE_URL=postgresql://plane_pages:$PAGES_DB_PASSWORD@plane-db:5432/plane
SERVICE_USER_ID=$SERVICE_USER_ID
LIVE_CONVERT_URL=http://live:3000/live/convert-document/
REDIS_URL=redis://plane-redis:6379/1
PLANE_BASE_URL=http://api:8000
PLANE_API_KEY=$PLANE_API_KEY
PLANE_WEB_URL=https://plane.bajasaebrasil.net
WORKSPACE_SLUG=baja-sae-brasil
$SERVICE_TOKEN_LINE
MCP_TRANSPORT=http
LOG_LEVEL=INFO
EOF
chmod 600 pages-mcp.env
grep -c . pages-mcp.env
grep -q pages-mcp-baja docker-compose.baja.yaml || echo "docker-compose.baja.yaml has no MCP service: copy it from this repository's deploy/baja-truenas/"
docker compose config > /dev/null && echo "config OK"
docker compose up -d
sleep 5
docker compose logs --tail 20 pages-mcp-baja
```

Expect: `11`, `config OK`, and a log line like
`capabilities: pages=on, work_items=on, auth=service-tokens (bajabot)`.

`PLANE_BASE_URL` is Plane's API inside Docker, not the public address, so
REST calls stay off Cloudflare and keep working when the tunnel is down.

## 5. Verify (the gate)

```bash
docker compose exec pages-mcp-baja plane-pages-mcp verify
```

Expect, at the end, `verify: ALL CHECKS PASSED`; in the auth section the
token `bajabot` with workspaces `['baja-sae-brasil']` and 20 tools; in the
pages section `work-item modules — readable`.

If it fails: a grant, a 401 or a 403 names its fix (steps 1 and 2). A
missing table or column, or a converter answer that is not 200, means this
Plane differs from what the server expects: `docker compose stop
pages-mcp-baja`, keep the output and report it. Plane cannot be downgraded
after its migrations, so the fix is a change to this server.

## 6. Check from outside (from the staging VPS)

```bash
read -rs -p 'service token: ' BAJABOT_TOKEN; echo
INIT='{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"runbook-check","version":"1"}}}'
curl -s -o /dev/null -w 'without a token: %{http_code}\n' -X POST https://planemcp.bajasaebrasil.net/mcp \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' -d "$INIT"
curl -s -o /dev/null -w 'with the token: %{http_code}\n' -X POST https://planemcp.bajasaebrasil.net/mcp \
  -H "Authorization: Bearer $BAJABOT_TOKEN" \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' -d "$INIT"
unset BAJABOT_TOKEN
```

Expect: `401`, then `200`. A `403` on both is the zone's Cloudflare bot
challenge: exclude the host in that custom rule with
`and not (http.host eq "planemcp.bajasaebrasil.net")`.

Bajabot's settings are then `PLANE_MCP_URL=https://planemcp.bajasaebrasil.net/mcp`,
`PLANE_MCP_TOKEN=<the ppm_ token>` and `PLANE_WORKSPACE_SLUG=baja-sae-brasil`.
Each call it makes is one line in this server's log:

```bash
docker compose logs -f pages-mcp-baja | grep 'service call'
```

## Optional: GitHub sign-in, for use from Claude chats

Register a GitHub OAuth app (homepage `https://planemcp.bajasaebrasil.net`,
callback `https://planemcp.bajasaebrasil.net/auth/callback`), then:

```bash
cd /mnt/Local/bajabot/plane
read -r -p 'GitHub client id: ' GH_ID
read -rs -p 'GitHub client secret: ' GH_SECRET; echo
read -r -p 'allowed GitHub logins (comma-separated): ' GH_LOGINS
cat >> pages-mcp.env <<EOF
PUBLIC_BASE_URL=https://planemcp.bajasaebrasil.net
GITHUB_CLIENT_ID=$GH_ID
GITHUB_CLIENT_SECRET=$GH_SECRET
ALLOWED_GITHUB_LOGINS=$GH_LOGINS
JWT_SIGNING_KEY=$(openssl rand -hex 32)
STORAGE_ENCRYPTION_KEY=$(openssl rand -hex 32)
EOF
unset GH_ID GH_SECRET GH_LOGINS
docker compose up -d && sleep 5
docker compose exec pages-mcp-baja plane-pages-mcp verify
```

Everyone in the allowed list can use every tool in every workspace of this
instance.

## Later

- **Revoke the token:** delete its `SERVICE_TOKEN_BAJABOT` line,
  `docker compose up -d`. It stops working at once.
- **Rotate it:** step 3 again, replace the line, `docker compose up -d`,
  give Bajabot the new token.
- **Another client:** step 3 with another name and its own tools; never
  share one token between two clients.
- **Upgrade this server:** change the image tag in
  `docker-compose.baja.yaml`, `docker compose up -d`, run verify.
- **Upgrade Plane:** not past v1.5.1 until this server sends the
  converter's secret header. After any Plane upgrade run verify, then the
  checks listed in `docs/decisions.md` (2026-12-14) before Bajabot writes
  again.
