# Runbook: plane_pages_mcp beside the Baja Plane instance (staging VPS)

This puts a second copy of plane_pages_mcp next to the Baja Plane instance.
Bajabot calls it with a service token. Optionally, people use it from Claude
chats through GitHub sign-in.

Nothing in this runbook has been run against the VPS. It was written from
this repository's code and README. Read each step's "Expect" line and stop
if you see something else.

**The one rule: `verify` must pass before anything writes.** Until step 7
ends with `verify: ALL CHECKS PASSED`:

- do not give the service token to Bajabot;
- do not add the server as a connector in Claude;
- keep `tools=read-only` on the service token.

The Baja instance may still be on Plane 1.2.3. This server was verified
against Plane 1.3.1 only. Step 7 says what to do if `verify` fails.

## What you need before starting

- This repository released as `v0.4.0` or later, so that the image
  `jbresolin/plane_pages_mcp:v0.4.0` exists on Docker Hub (README, "Making a
  release").
- The Baja Plane instance running on the VPS under Docker Compose.
- The base stack from jbresolin/baja-vps running (Caddy and the shared
  Docker network).
- A shell on the VPS with rights to run `docker`.

## Step 1: collect the names this runbook uses

Run on the VPS. The first two commands show what exists; then fill in the
block and paste it. **Every later step uses these variables, so run all
steps in the same shell session** (or paste this block again first).

```bash
docker ps --format '{{.Names}}' | sort
docker network ls --format '{{.Name}}' | sort
```

```bash
# --- fill these in ---------------------------------------------------------
export PLANE_DB_CONTAINER=plane-db-1            # Plane's Postgres container (from docker ps)
export PLANE_DB_SUPERUSER=plane                 # POSTGRES_USER in Plane's env file
export PLANE_DB_NAME=plane                      # POSTGRES_DB in Plane's env file
export PLANE_NETWORK=plane_default              # network Plane's containers are on
export SHARED_NETWORK=CHANGE_ME                 # base stack's shared network (baja-vps)
export PLANE_WORKSPACE=baja-sul                 # workspace slug Bajabot works in
export SERVICE_USER_EMAIL=CHANGE_ME@example.com # Plane user this server acts as (step 3)
export PAGES_MCP_RELEASE=v0.4.0                 # image tag to run
export MCP_DIR=/opt/pages-mcp-baja              # where this deployment's files live
# ---------------------------------------------------------------------------
```

Check the Plane version, so you know which case of step 7 you are in:

```bash
docker ps --format '{{.Image}}' | grep -i plane | sort -u
```

Expect: image names whose tag is the Plane version (for example
`makeplane/plane-backend:v1.2.3`).

## Step 2: create the restricted database role

The server never uses Plane's own database user. It gets a role that can
read a few tables and write only pages, relations and one project column.

Generate a password and keep it in the shell for step 5:

```bash
export PAGES_DB_PASSWORD="$(openssl rand -hex 24)"
```

Create the role and its grants:

```bash
docker exec -i "$PLANE_DB_CONTAINER" psql -v ON_ERROR_STOP=1 \
  -U "$PLANE_DB_SUPERUSER" -d "$PLANE_DB_NAME" <<SQL
CREATE ROLE plane_pages LOGIN PASSWORD '$PAGES_DB_PASSWORD';
GRANT SELECT ON pages, project_pages, projects, workspaces, users, issues TO plane_pages;
GRANT INSERT, UPDATE ON pages, project_pages TO plane_pages;
GRANT SELECT, INSERT, DELETE ON issue_relations TO plane_pages;
GRANT UPDATE (network, updated_at) ON projects TO plane_pages;
GRANT SELECT ON modules, module_issues TO plane_pages;
SQL
```

Expect: `CREATE ROLE` and five `GRANT` lines, no `ERROR`.

Why `issues` is not optional here: before a service token may use a page id
or a work-item id, the server looks up which workspace owns it. That lookup
reads `pages` and `issues`.

Why the last grant matters for Bajabot: it lets work items report which
modules (areas) they belong to. Bajabot uses that to decide what an area lead
may change. Without it, work items come back with no `modules` key and
Bajabot cannot make that decision. The grant is read-only.

If the role was created from an older version of this runbook, add just
that grant:

```bash
docker exec -i "$PLANE_DB_CONTAINER" psql -v ON_ERROR_STOP=1 \
  -U "$PLANE_DB_SUPERUSER" -d "$PLANE_DB_NAME" \
  -c 'GRANT SELECT ON modules, module_issues TO plane_pages;'
```

If the role already exists (a second attempt), replace the `CREATE ROLE` line
with `ALTER ROLE plane_pages PASSWORD '$PAGES_DB_PASSWORD';` and run again.

## Step 3: the service user and its API key

The server acts in Plane as one ordinary Plane user. Pages it creates are
owned by that user, and its REST calls use that user's API key.

In the Plane web app:

1. Create (or choose) the user with the email you put in
   `SERVICE_USER_EMAIL`, and make it a member of the workspace.
   - Role **Admin** if Bajabot should be able to invite new people to the
     workspace (`invite_workspace_member`): Plane only lets Admins invite.
   - Role **Member** otherwise.
2. Add that user to every project Bajabot should see. Plane's API returns
   403 for projects the user is not a member of.
3. Signed in as that user: Profile settings, Personal Access Tokens, add a
   token with no expiry. Copy it now; Plane shows it once.

Back on the VPS, put the key in the shell (the leading space keeps it out of
shell history on most setups) and look up the user's id:

```bash
 export PLANE_API_KEY='PASTE_THE_PLANE_API_KEY_HERE'
```

```bash
export SERVICE_USER_ID="$(docker exec -i "$PLANE_DB_CONTAINER" psql -At \
  -U "$PLANE_DB_SUPERUSER" -d "$PLANE_DB_NAME" \
  -c "SELECT id FROM users WHERE email = '$SERVICE_USER_EMAIL'")"
echo "service user id: $SERVICE_USER_ID"
```

Expect: one UUID. An empty line means the email is wrong.

## Step 4: mint Bajabot's service token

This runs the image once, offline. It prints the token (once) and the
configuration line that holds only its hash.

```bash
docker run --rm "jbresolin/plane_pages_mcp:$PAGES_MCP_RELEASE" \
  token new bajabot --workspaces "$PLANE_WORKSPACE" --tools read-only
```

Expect:

```text
Service token (shown only this once; store it in the client's secrets):
  ppm_…

Configuration line for this server's environment (holds only the hash):
  SERVICE_TOKEN_BAJABOT=sha256:…:workspaces=baja-sul:tools=read-only
```

- Save the `ppm_…` token in your password manager. It goes into Bajabot's
  configuration later (step 9), never into this server's.
- Put the configuration line in the shell for step 5:

```bash
export SERVICE_TOKEN_LINE='PASTE_THE_WHOLE_SERVICE_TOKEN_BAJABOT_LINE_HERE'
```

The token starts read-only on purpose. Step 10 widens it.

## Step 5: write the deployment files

```bash
sudo mkdir -p "$MCP_DIR" && sudo chown "$USER" "$MCP_DIR" && cd "$MCP_DIR"
RAW=https://raw.githubusercontent.com/jbresolin/plane_pages_mcp/$PAGES_MCP_RELEASE/deploy/baja-staging
curl -fsSLO "$RAW/compose.yml"

cat > .env <<EOF
PAGES_MCP_RELEASE=$PAGES_MCP_RELEASE
PLANE_NETWORK=$PLANE_NETWORK
SHARED_NETWORK=$SHARED_NETWORK
EOF

export PLANE_PUBLIC_URL=https://CHANGE_ME_PLANE_HOSTNAME   # Plane's public address

cat > pages-mcp.env <<EOF
DATABASE_URL=postgresql://plane_pages:$PAGES_DB_PASSWORD@plane-db:5432/$PLANE_DB_NAME
SERVICE_USER_ID=$SERVICE_USER_ID
LIVE_CONVERT_URL=http://live:3000/live/convert-document/
REDIS_URL=redis://plane-redis:6379/1
PLANE_BASE_URL=$PLANE_PUBLIC_URL
PLANE_API_KEY=$PLANE_API_KEY
PLANE_WEB_URL=$PLANE_PUBLIC_URL
WORKSPACE_SLUG=$PLANE_WORKSPACE
$SERVICE_TOKEN_LINE
MCP_TRANSPORT=http
LOG_LEVEL=INFO
EOF
chmod 600 pages-mcp.env
grep -c . pages-mcp.env
```

Expect: `11`.

The host names `plane-db`, `live` and `plane-redis` are Plane's compose
service names. If `docker ps` in step 1 showed different service names for
the database, the live server or Redis (Valkey), edit `pages-mcp.env`
to match.

This file has no GitHub settings, so the server starts with service tokens
only. Step 8 adds GitHub sign-in.

## Step 6: start it

```bash
cd "$MCP_DIR"
docker compose up -d
sleep 5
docker compose logs --tail 20 pages-mcp-baja
```

Expect a line like:

```text
capabilities: pages=on, work_items=on, auth=service-tokens (bajabot)
```

If the container keeps restarting with `configuration error: …`, the message
names the setting to fix in `pages-mcp.env`; fix it and run
`docker compose up -d` again.

Starting the server writes nothing to Plane. Only tool calls do.

## Step 7: run verify (the gate)

```bash
cd "$MCP_DIR"
docker compose exec pages-mcp-baja plane-pages-mcp verify
```

Expect, at the end:

```text
verify: ALL CHECKS PASSED
```

and, in the auth section, `active auth modes — service-tokens` with
`token 'bajabot' — workspaces ['baja-sul'], 11 tools`. In the pages section,
look for `work-item modules — readable`. If it says `NOT readable`, verify
still passes, but Bajabot's area-lead checks will not work: run the single
grant from step 2 and run verify again.

`verify` only reads, with one exception that touches no Plane data: it sends
`<p>ping</p>` to Plane's converter and looks at the answer.

**If verify passes:** go on to step 8.

**If verify fails:** stop here. Do not do steps 8 to 10.

1. Keep the output. Each `[FAIL]` line names what is wrong and usually the
   fix.
2. Failures you can fix now and re-run:
   - `SELECT grant on '<table>'`: run the `GRANT` it prints (step 2).
   - the live converter or Redis is unreachable: wrong service name in
     `pages-mcp.env` or wrong `PLANE_NETWORK` in `.env`.
   - REST calls answer 403: the service user is not a member of that project
     (step 3).
   - REST calls answer 401: wrong `PLANE_API_KEY`.
3. Failures that mean this Plane version differs from the verified one
   (1.3.1), for example a missing table or column, a required `pages` column
   the server does not fill, or a converter answer that is not 200:
   - do not grant any write tool and do not connect people (step 8);
   - stop the container so nothing can call it: `docker compose down`;
   - upgrade the Baja Plane instance to 1.3.1, then repeat from step 6;
   - if upgrading is not possible now, send the full verify output to
     whoever maintains this repository. Supporting an older Plane is a code
     change, not a configuration change.

A read-only token cannot change Plane even on a failing instance, but its
answers may be wrong or errors, so Bajabot stays disconnected too.

## Step 8 (optional): GitHub sign-in, for use from Claude chats

Skip this step to keep the server reachable by Bajabot only.

### 8a. Public address through Caddy

People reach the server at a public HTTPS address. Choose a host name and
point its DNS at the VPS, then add a site to the base stack's Caddyfile
(its location is in jbresolin/baja-vps):

```caddy
planemcp-baja.CHANGE_ME_DOMAIN {
    reverse_proxy pages-mcp-baja:8300
}
```

Reload Caddy the way the base stack documents. Then:

```bash
export MCP_PUBLIC_URL=https://planemcp-baja.CHANGE_ME_DOMAIN
curl -fsS "$MCP_PUBLIC_URL/healthz"; echo
```

Expect: `ok`.

### 8b. Register the GitHub OAuth app

In a browser, signed in to GitHub:

1. github.com, your avatar, Settings, Developer settings, OAuth Apps,
   **New OAuth App**.
2. Application name: `Plane MCP (Baja)`.
3. Homepage URL: the value of `MCP_PUBLIC_URL`.
4. Authorization callback URL: the value of `MCP_PUBLIC_URL` followed by
   `/auth/callback`. It must match exactly.
5. Register, then **Generate a new client secret**. Copy the Client ID and
   the secret.

### 8c. Add the settings and restart

```bash
cd "$MCP_DIR"
 export GITHUB_CLIENT_ID='PASTE_CLIENT_ID'
 export GITHUB_CLIENT_SECRET='PASTE_CLIENT_SECRET'
export ALLOWED_GITHUB_LOGINS='CHANGE_ME_YOUR_GITHUB_LOGIN'   # comma-separated

cat >> pages-mcp.env <<EOF
PUBLIC_BASE_URL=$MCP_PUBLIC_URL
GITHUB_CLIENT_ID=$GITHUB_CLIENT_ID
GITHUB_CLIENT_SECRET=$GITHUB_CLIENT_SECRET
ALLOWED_GITHUB_LOGINS=$ALLOWED_GITHUB_LOGINS
JWT_SIGNING_KEY=$(openssl rand -hex 32)
STORAGE_ENCRYPTION_KEY=$(openssl rand -hex 32)
EOF

docker compose up -d
sleep 5
docker compose logs --tail 5 pages-mcp-baja
docker compose exec pages-mcp-baja plane-pages-mcp verify
```

Expect: the capabilities line now ends
`auth=github-oauth (1 allowed logins) + service-tokens (bajabot)`, and verify
again ends `ALL CHECKS PASSED`, now including the GitHub OAuth checks
(discovery documents reachable at the public address, Redis storage
encrypted).

Everyone in `ALLOWED_GITHUB_LOGINS` can use **every** tool in **every**
workspace of this Plane instance. Only list people who should have that.

### 8d. Add the connector in Claude

In claude.ai: Settings, Connectors, Add custom connector. Paste
`MCP_PUBLIC_URL` followed by `/mcp`. Leave the client id and secret fields
empty. Complete the GitHub sign-in and the consent screen.

## Step 9: check the service token from Bajabot's side

Bajabot reaches the server inside Docker at `http://pages-mcp-baja:8300/mcp`
(shared network), with the header `Authorization: Bearer <the ppm_ token>`.

This check runs a throwaway container on the shared network. Paste the
token when asked; it is not echoed and not stored.

```bash
read -rs -p 'service token: ' BAJABOT_TOKEN; echo
INIT='{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"runbook-check","version":"1"}}}'

echo "without a token (expect 401):"
docker run --rm --network "$SHARED_NETWORK" curlimages/curl -s -o /dev/null -w '%{http_code}\n' \
  -X POST http://pages-mcp-baja:8300/mcp \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' -d "$INIT"

echo "with the token (expect 200):"
docker run --rm --network "$SHARED_NETWORK" curlimages/curl -s -o /dev/null -w '%{http_code}\n' \
  -X POST http://pages-mcp-baja:8300/mcp \
  -H "Authorization: Bearer $BAJABOT_TOKEN" \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' -d "$INIT"
unset BAJABOT_TOKEN
```

Expect: `401`, then `200`.

Then give Bajabot its two settings: the URL above and the token. Each call
Bajabot makes shows up in this server's log as one line:

```bash
docker compose -f "$MCP_DIR/compose.yml" logs -f pages-mcp-baja | grep 'service call'
```

```text
service call: token=bajabot tool=list_projects workspace=baja-sul decision=allowed reason=ok
```

## Step 10: widen the token when Bajabot needs to write

Only after step 7 passed. Change what the existing token may do by editing
its line in `pages-mcp.env`; the token itself stays the same.

Tool names are in `docs/tool-contract.md`. Example: everything read-only,
plus comments and work-item changes:

```text
SERVICE_TOKEN_BAJABOT=sha256:…:workspaces=baja-sul:tools=read-only,add_comment,create_work_item,update_work_item
```

```bash
cd "$MCP_DIR" && docker compose up -d && sleep 5 && docker compose logs --tail 5 pages-mcp-baja
```

A misspelt tool name stops the server with a message naming it.

## Later: rotate or revoke a token, upgrade

- **Revoke:** delete its `SERVICE_TOKEN_…` line, `docker compose up -d`.
  The token stops working at once.
- **Rotate:** run step 4 again, replace the line, restart, give Bajabot the
  new token.
- **Another client:** step 4 with another name (for example
  `token new video_pipeline`), add its line. Never share one token between
  two clients: the log could not tell them apart, and the server refuses two
  lines with the same hash.
- **Upgrade this server:** change `PAGES_MCP_RELEASE` in `.env`,
  `docker compose up -d`, run verify.
- **After every Plane upgrade:** run verify before the next write.
