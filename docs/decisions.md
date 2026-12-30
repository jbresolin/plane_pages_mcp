# Decisions

Non-obvious decisions, newest last. Each entry: date, decision, reason.

## 2026-10-15: Raw HTML in markdown input is text, not tags

**Decision.** markdown-it now runs with `html: False`. Anything tag-shaped in
markdown (`<box>`, `Record<string, X>`, `Array<T>`, a stray `<pre>`) is escaped
and shown literally. This applies wherever markdown is accepted: pages,
work-item descriptions and comments. Callers who really mean HTML pass
`format="html"`, which is unchanged. Autolinks (`<https://…>`) still work
because markdown handles them with a separate rule.

**Reason.** The editor harness (tests/e2e) showed that, with raw HTML enabled:

- inline placeholders that parse as tags (`<box>`, `<T>`, `<img>`, `<iframe>`, …)
  silently vanished from the page;
- a placeholder alone on a line opened a raw HTML block, so a table directly
  below it was stored as literal `| a | b |` text;
- an unclosed `<pre>`, `<script>`, `<textarea>` or `<style>` hid everything
  after it.

When the page is opened, the editor writes its own version back to the
database, so the loss becomes permanent. Agents write placeholders as prose far
more often than they intend raw HTML.

**Cost.** A `<br>` inside a markdown table cell now shows as the text `<br>`
instead of a line break. Use `format="html"` for that.

## 2026-10-15: Escape `|` in table cells when reading pages back as markdown

**Decision.** `html_to_markdown` escapes `|` inside `<td>`/`<th>` as `\|`,
including inside code spans.

**Reason.** Without the escape, a cell reading `a | b` came back as an extra
column. Reading a page and writing it back changed the table.

**Not fixed here.** Plane's editor drops the language of a fenced code block
when it re-serializes the page (it stores `<pre><code>` with no class). The
language therefore cannot round-trip, whatever this server does.

## 2026-10-15: Rebase page updates onto the existing Yjs history

**Decision.** `update_page` no longer stores the converter's Yjs state as is.
It loads the page's current `description_binary`, deletes the content inside
that history, then merges in the converter's fresh state (`yjs_state.py`,
using `pycrdt`). `create_page` is unchanged: a new page has no history.

**Reason.** Plane's editor caches each page's Yjs document in the browser
(IndexedDB). The converter returns a document unrelated to the page's history,
so a browser that had seen the page merged its cached copy with ours on the
next visit. The editor showed old + new content (or only the old), and saved
that mix back to the database for everyone. Reproduced on the dev stack; the
e2e test `test_browser_that_saw_the_old_version_shows_only_the_update` fails
without this change. This is the likely cause of the pages that "broke" after
MCP writes. The editor freeze itself was never reproduced.

**Alternatives.** (1) Write through the live server as a collaborating Yjs
client: also fixes open pages, but much larger and tied to Plane internals.
(2) Leave as is and document it: data loss stays. Chosen with the operator as
"option A".

**Cost.** New dependency `pycrdt` (Rust wheels), pinned to `<0.15` because its
0.x API changes between minors.

## 2026-10-15: Refuse page updates while the page is open in the editor

**Decision.** Before writing, `update_page` asks Plane's live server whether
the page is loaded, and refuses with a clear error if it is. It asks by
publishing a Hocuspocus QueryAwareness message on Redis channel
`hocuspocus:<page id>`; a live server that has the page loaded answers. Any
answer means open, silence (1 s) means closed (`presence.py`). If the check
can't run, the update is **refused** (fail closed). With no Redis configured
at all, the check is skipped and a warning is logged at startup and by
`verify`.

**Reason.** While a page is open the live server's in-memory copy overwrites
the database on its next save, so the update was silently lost (reproduced).
Rebasing doesn't help there. Chosen with the operator as "option B".

**Why this signal.**
- "The channel has a subscriber" is not usable: the Redis extension leaves
  its subscription behind after the page closes (336 stale channels seen on
  the dev stack).
- An answer is only sent while the page is actually loaded. That was
  verified against headless tabs and against a real browser.
- Answers can list zero client states (headless tabs set none), so the
  presence of an answer is what counts, not its contents.

**Config.** Reuses `REDIS_URL` (already Plane's Redis in the standard
deployment; pub/sub ignores the DB number). `PLANE_LIVE_REDIS_URL` overrides.

**Known gap.** A tab opened in the sub-second window between the check and the
commit loads the old state, and its copy wins. Accepted: it needs a person
opening the page at that exact moment.

## 2026-10-15: create_project enforces the web UI's identifier rule

**Decision.** `create_project` accepts an identifier only if, after trimming
and uppercasing, it is 1–10 characters from `A-Z`, `0-9` and `ÇŞĞIİÖÜ`. It
also rejects names containing Plane's forbidden characters
(`& + , : ; $ ^ } { * = ? @ # | ' < > . ( ) % ! -`) or longer than 255
characters. All of this is checked before calling Plane.

**Reason.** Plane v1.3.1 has two rules. The API/model allows 12 characters
and anything except the forbidden set (so spaces, `_`, any Unicode letter).
The web UI's create form allows 1–10 of `[ÇŞĞIİÖÜA-Z0-9]`. A project created
with an API-only identifier works, but the UI's settings form then rejects it
when someone edits the project. Chosen with the operator. The name check
mirrors the serializer, which applies the forbidden set to names too.

## 2026-10-15: Explain Plane's ambiguous 409 on project create

**Decision.** On HTTP 409 from project create, list the workspace's projects
and report whether the **identifier** (compared uppercase) or the **name**
(compared exactly) is taken. If no visible project matches, say "name or
identifier in use, possibly by an archived project or one this key can't
see". There is no pre-check, so a normal create is a single request.

**Reason.** Plane v1.3.1 answers `409 {"name": "The project name is already
taken"}` for a duplicate identifier too (verified on the dev stack), which
sends the caller to change the wrong field. Names are unique
case-sensitively ("ZZ PROBE" and "zz probe" coexist); identifiers are stored
uppercase, so they clash regardless of case. A deleted project's identifier
can be reused.

## 2026-10-15: Never send `project_lead` to Plane

**Decision.** `create_project` never sends Plane's `project_lead` field, on
create or by PATCH. The lead is added as a project member through
`POST …/projects/<id>/members/` after the project exists.

**Reason.** In Plane v1.3.1, `POST /api/v1/workspaces/<slug>/projects/` with
`project_lead` set is broken:

- After saving the project, the view runs
  `ProjectMember.objects.create(member_id=serializer.instance.project_lead, …)`.
  That passes a `User` object where Django expects a UUID, which raises
  `ValidationError: "<username> <email>" is not a valid UUID`.
- The API returns `400 {"error": "Please provide valid detail"}`.
- Nothing is wrapped in a transaction, so the project **already exists**: the
  API key's user is Admin, there is no lead and **no default states**. That's
  a half-created project.
- Reproduced on the dev stack with both another member and the key's own
  user as lead. (The view's "lead is the caller" check also compares
  `str(User)` to an id, so it never matches.)

Do not "fix" this by sending `project_lead` until Plane is upgraded and the
bug is confirmed gone. The UI's "lead" label is cosmetic; membership is what
makes the project visible.

## 2026-10-15: Project lead = project Admin; workspace Guests can't join

**Decision.**
- `create_project(lead=…)`, or `DEFAULT_PROJECT_LEAD` when no lead is given,
  adds that person as project **Admin** (role 20).
- The lead is matched exactly: email ignoring case, or display name as
  written. No match, or several matches, is an error that lists the
  candidates.
- Workspace **Guests** are refused, before anything is created.
- If adding the lead fails after the project exists, the project is kept and
  the result's `notes` say the lead was NOT added, why, and give the exact
  `add_project_member(...)` call that fixes it.
- `add_project_member` uses the same lookup and Guest rule, and allows roles
  `admin`/`member` only.
- If the lead is the API key's own user, nothing more is sent: they're
  already Admin, and adding them again would fail.

**Reason.** Projects created by the MCP had only the service user as a
member, so the person who asked couldn't see them. Plane itself would make a
workspace Guest a project Admin if asked, so the rule is ours. Chosen with the
operator.

## 2026-10-15: New projects are private by default (direct DB write)

**Decision.** `create_project(visibility="private")` is the default.
`network` is always sent explicitly (0 private, 2 public). Because Plane
v1.3.1 ignores it, a private project is then made private with
`UPDATE projects SET network = 0` (`db.set_project_network`). That needs
`DATABASE_URL` and `GRANT UPDATE (network, updated_at) ON projects`.

**Checked before creating (added 2026-10-15, at the operator's request).** For
a private project, `create_project` first confirms the write can happen, and
**refuses without creating anything** if there is no database access or the
role lacks the grant. The error gives the fix: set `DATABASE_URL`, run the
`GRANT`, or pass `visibility="public"` if a public project is really wanted.
The grant check is the same `has_column_privilege` query `verify` uses
(`db.PROJECT_NETWORK_GRANT_SQL`), and if the check itself errors, that is a
refusal too. Only a failure of the write itself, after the create, leaves a
public project; it is kept and reported as `"visibility": "public"` with a
note. When no lead ends up a member, the notes say only the service user is a
member, and that nobody else can see a private project, naming
`add_project_member` as the fix.

**Reason.** Plane stores visibility in `projects.network` (`NETWORK_CHOICES`:
0 "Secret", 2 "Public"; model default 2). The v1.3.1 REST create and update
serializers don't include `network`. POST and PATCH with `network: 0` both
succeed and the project stays public (verified on the dev stack). A private
default can only be reached by writing the column. The relations tools set
the precedent for narrow DB writes where the API falls short. Chosen with the
operator.

**Checked.** On the dev stack, a private project is absent from a
non-member's project list in the web app (direct GET returns 403) and appears
once they are added.

## 2026-10-15: Bounded retry on HTTP 429 (replaces "never retry a 429")

**Previous decision (v0.1–v0.3, in `rest.py` and the README).** A 429 from
Plane's REST API surfaced at once as a clear error. The server deliberately
never retried, to avoid a silent retry loop.

**Decision.** On 429, `rest.py` retries requests that are safe to repeat,
within fixed bounds (`ratelimit.py`):

- **Which requests** (by HTTP method, RFC 9110):
  - retried: GET, HEAD, OPTIONS (safe) and PUT, DELETE (idempotent);
  - **never retried**: POST (creates) and PATCH (partial updates).
- **How long:** wait what `Retry-After` says (seconds or an HTTP date).
  Without it, back off 1 s, 2 s, 4 s × a random factor in [0.5, 1.5).
- **Bounds:** at most **3 retries** and at most **65 s** of total waiting per
  request. If Plane asks for more than the remaining budget, stop at once
  rather than wait and fail anyway.
- **Logging:** each retry logs a warning with the method, path, attempt and
  wait.
- **When it stops:** it raises the same `RateLimitError`, with the original
  message plus the reason it stopped.

**Reason.** Batches of normal reads (e.g. listing a dozen projects, each tool
call fanning out into several REST calls) hit the 60/minute limit and failed
halfway, so the "never retry" rule cost more than it protected.

**Why 65 s and not ~30 s (agreed with the operator).** Plane throttles with
DRF's `SimpleRateThrottle`. After a burst, nothing frees up until the oldest
request in the 60 s window expires. On the dev stack the limit hit at request
61 after 3.6 s, with `Retry-After: 57`, and 429s don't count against the
window. Any retry sooner just gets another 429, so a 30 s cap would have
failed in exactly the case this change is for. With 65 s, a 70-read burst
against the dev stack succeeded after one logged 57 s wait.

**Why POST is still not retried.** DRF checks throttles before the view
runs, so a POST that got 429 from Plane did nothing, and repeating it would
be safe. We still don't retry it, because the brief says never to retry a
create blindly, and a 429 could come from a proxy in front of Plane instead.
This could be relaxed later for 429s that carry Plane's own body
(`"error_code": 5900`).

**Cost.** A tool call can now block for up to ~1 minute per throttled request
while it waits.

## 2026-10-15: Release pipeline (GitHub Actions, tag → Docker Hub)

**Decision.**
- **One workflow** (`.github/workflows/ci.yml`). It runs the unit tests on
  every PR and every push to `master`. (The brief said `main`; this repo's
  default branch is `master`.)
- **On a tag `v*.*.*`** it re-runs the tests, then:
  1. refuses if the tag isn't exactly `v` + `pyproject.toml`'s version
     (`scripts/check_release_version.py`, unit-tested);
  2. builds a `linux/amd64` image;
  3. smoke-tests it: the code inside must report that version, and both
     labels must be set;
  4. only then pushes.
- **Image tags:** `jbresolin/plane_pages_mcp:vX.Y.Z` and `:latest`. They
  **keep the `v`**, like every earlier tag (v0.1.0 … v0.2.3) and the one
  production pins. Agreed with the operator; the brief's `:<version>` was
  ambiguous.
- **Labels:**
  - `org.opencontainers.image.version` is the plain package version
    (`0.3.0`, matching `__version__`);
  - `org.opencontainers.image.revision` is the full commit SHA.

  Both are set in the Dockerfile from build args, so a manual build can be
  stamped the same way.
- **`__version__`** is read from the installed package metadata. A test pins
  it to `pyproject.toml`.

**Reason.** `__init__.py` said 0.1.0 while v0.2.3 ran in production, and
nothing tied a running image to a commit. The tag check, the smoke test and
the metadata-based `__version__` make the tag, the label and the code agree
by construction.

**Not done.** Actions are pinned to their current major versions (`checkout@v7`, `build-push-action@v7`, …), not commit SHAs.

## 2026-12-06: Service tokens for machine clients, beside GitHub OAuth

**Decision.** The http transport accepts two kinds of caller.

- **People** sign in through GitHub OAuth, exactly as before: login on the
  allowlist, then every tool in every workspace.
- **Programs** send a static bearer token. Each token is one environment
  variable, `SERVICE_TOKEN_<NAME>=sha256:<hash>:workspaces=<a,b>:tools=<x,y>`.
  It carries a name, the workspaces it may touch and the tools it may use
  (`read-only` stands for every read-only tool).

The server starts with GitHub only, tokens only, or both. Composition uses
FastMCP's `MultiAuth` (present in the pinned 3.4.x line since 3.4.4, so the
pin did not move).

**How a token is stored and compared.**
- Only the SHA-256 of the token is configured. `plane-pages-mcp token new
  NAME` prints the token once and the line holding its hash.
- A plain SHA-256 is enough because the token is 256 random bits, not a
  password; there is nothing to brute-force, so a slow hash would add cost
  per request and no protection.
- A presented token is hashed and compared against every configured hash
  with `hmac.compare_digest`, without stopping at the first match.
- The access token FastMCP keeps for the request holds the token's *name*,
  not the token.

**How a call is authorised** (`authorization.py`, one middleware in front of
every tool list and call; `tool_policy.py`, one table saying where each
tool's workspace comes from).
- The tool list is filtered to the token's tools; calling another is refused.
- Tools with a `workspace` argument: the argument, or the server default when
  it is omitted, must be one of the token's workspaces.
- `read_page` / `update_page`: the page's owning workspace is looked up in
  the database first.
- Work items passed as a UUID (`item`, `related_item`, `parent`, `items`):
  the owning workspace is looked up and must equal the call's workspace.
  References such as `TEST-42` need no lookup, because the tools resolve
  them inside the call's workspace and project.
- A work-item argument that is neither a plain reference nor a plain UUID
  (letters, digits, `-`, `_`) is refused, so an id cannot slip past the
  lookup wrapped in other text or a nested list.
- `comment_id` must be a UUID. It is placed in a REST URL unchanged, and
  text like `../..` there could address another workspace.
- Fail closed: unknown caller kind, token name no longer configured, tool
  without a policy entry, lookup error, no database for a lookup: refused.
- A page or work item in another workspace gets the same refusal text as one
  that does not exist, so a token cannot probe for ids.
- One INFO log line per service call: token name, tool, workspace, decision,
  reason.

**Choices made along the way.**
- *Which mode is on.* Service tokens: when at least one `SERVICE_TOKEN_*` is
  set. GitHub: when any of `GITHUB_CLIENT_ID`, `GITHUB_CLIENT_SECRET`,
  `ALLOWED_GITHUB_LOGINS`, `JWT_SIGNING_KEY`, `STORAGE_ENCRYPTION_KEY` is
  set, or when there is no service token (the old behaviour). A mode that is
  on must be complete, so a half-configured GitHub setup still refuses to
  start instead of silently becoming tokens-only. `REDIS_URL` and
  `PUBLIC_BASE_URL` do not count as intent: Redis also serves the open-page
  check.
- *No "all workspaces" value.* A token lists its workspaces by name. A
  wildcard would silently cover workspaces created later.
- *Unknown tool names in `tools=` stop the server.* A typo would otherwise
  grant less than intended without anyone noticing.
- *`:` and `,` as separators.* Neither needs quoting in a shell, an env file
  or compose.
- *GitHub callers are not limited by workspace or tool.* Unchanged, as the
  brief required.
- *Projects, cycles, modules, states, labels are not looked up in the
  database.* The tools resolve them from Plane's listing for the call's
  workspace and project, so a foreign id never matches.

**Limits to know.**
- Without the database subsystem, service tokens cannot use the two
  page-id tools or pass work-item UUIDs (there is nothing to look the owner
  up in). The refusal says to use a reference such as `TEST-42`.
- Comment ids are not looked up: the role has no grant on Plane's comments
  table. The comment is addressed under a work item that *was* checked, and
  Plane scopes the URL by workspace, project and work item. Not verified
  against a running Plane.
- A service token is as powerful, inside its workspaces and tools, as the
  server's own Plane user. Plane's per-project permissions for that user
  still apply; there is no per-project limit on a token.

## 2026-12-06: The tool contract is a versioned document, guarded by a lock

**Decision.** `docs/tool-contract.md` lists every tool with its signature,
result shape and error cases, and has its own version (1.0.0), separate from
the server's release version. `docs/tool-contract.lock.json` stores each
tool's signature next to that version. Tests fail when the code's signatures
differ from the lock, when the document's printed signatures differ from the
code, or when a tool has no section. The lock is only rewritten by
`scripts/tool_contract_lock.py --write`, which refuses while the version is
unchanged.

**Reason.** Bajabot pins the contract. A signature change that kept the
version would break it without warning.

**What it does not catch.** A changed *result shape* leaves signatures
untouched, because every tool is declared to return `dict`. Tools advertise
the output schema `{"type": "object", "additionalProperties": true}`:
results do reach clients as structured content, but the keys are fixed by
the document, not by a schema. Declaring typed results per tool would close
this gap; it changes every tool and was out of scope.

## 2026-12-06: Inviting a new person to a workspace goes through the REST API

**Decision.** New tool `invite_workspace_member(workspace, email, role)`,
calling `POST /api/v1/workspaces/<slug>/invitations/` with
`{"email", "role"}`. It lowercases the address, refuses an address that is
already a workspace member, and returns `notes` saying that no email was
sent and what the person must do. Nothing is written to Plane's database.

**What was found, and how.** By reading Plane's source at tags v1.1.0,
v1.2.0, v1.2.3 and v1.3.1 on GitHub. **Not run against a Plane instance**
(the build environment had none).

- The endpoint exists in the public API (`plane/api/urls/invite.py`,
  `WorkspaceInvitationsViewset`) at v1.2.0, v1.2.3 and v1.3.1. It does not
  exist at v1.1.0. It offers list, get, create, partial update and delete.
- Permission is `WorkspaceOwnerPermission`: the API key's user must have
  workspace role Admin (20). Otherwise 403.
- Accepted roles: 20, 15, 5. Body fields: `email`, `role`.
- A second invitation for the same address is a validation error
  ("Email already invited").
- **No email is sent.** `create` only saves the row. The web app's own
  endpoint (`plane/app/views/workspace/invite.py`) is the one that builds a
  signed token and queues the invitation email; the public endpoint does
  neither, so the stored `token` is empty and the emailed-link flow cannot
  be used for these invitations.
- How the person joins: Plane's web app lists, for a signed-in user, the
  invitations whose `email` equals the account's email
  (`UserWorkspaceInvitationsViewSet`) and lets them accept. An address with
  an invitation may also sign up when instance sign-up is disabled
  (`authentication/adapter/base.py`).
- The public endpoint stores the address as sent and does not check for an
  existing member; the web app's endpoint lowercases and checks. Hence the
  tool does both itself.

**What is not possible through the API.** Sending the invitation email, or
adding a brand-new person to a *project* in one step: `add_project_member`
works only once they have accepted and are a workspace member.

**To confirm on a real instance** before relying on it: that the invitation
appears to the invited user after sign-in and can be accepted; the exact
HTTP status and body for a repeated invitation.

## 2026-12-06: Work-item dates over REST; modules of a work item from the database

**Decision (dates).** `start_date` and `target_date` are returned by
`get_work_item` / `list_work_items` and accepted by `create_work_item` /
`update_work_item`, all through the REST API. On update, a date sets the
field, `null` clears it and an omitted argument keeps it. To tell "omitted"
from `null`, the two update arguments default to the word `unchanged`
instead of `None`. Dates must be written `YYYY-MM-DD` and are checked before
any request is sent.

**Decision (overdue).** `list_work_items` gained `due_before` (target date
strictly earlier than the given day) and `open_only` (state group not
`completed` or `cancelled`). Overdue is both together, with the client
supplying today's date, so the server needs no time zone. The filtering is
done here: Plane's list endpoint takes `order_by`, `fields`, `expand`,
`per_page` and `cursor`, and no date or state filter. With either new
argument the listing is read through all its pages (at most 5 requests) and
the result's `truncated` says whether that was everything. Without them the
listing is read as before (first page), so existing calls are unchanged.

**Decision (modules).** A work item's modules are read from Plane's database
(`module_issues` joined to `modules`, one query for a whole listing), behind
`GRANT SELECT ON modules, module_issues`. When there is no database, no
grant, or the query fails, the `modules` key is left out of the result. An
empty list is only ever returned for "in no module". Nothing is written.

**Why not REST for modules.** Plane's work-item serializer in the public API
has no module field (the model's own columns, plus assignees and labels).
The only REST route is `…/modules/<id>/module-issues/`, the items of one
module: one request per module per lookup, against a limit of 60 requests a
minute. The existing role had no grant on the module tables, so a new,
optional, read-only grant is needed. `verify` reports its presence as
information and does not fail without it, so existing deployments keep
passing.

**How it was checked.** Plane's behaviour: by reading its source at v1.3.1
(`api/serializers/issue.py`, `api/views/issue.py`, `utils/paginator.py`,
`db/models/module.py`); not run against a Plane instance. The SQL: executed
against a throwaway Postgres 16 with a minimal stand-in schema (not Plane's
real one), with and without the grant.

**Known limits.**
- Archived modules are included; modules or memberships that were deleted
  are not.
- A start date after the target date is refused here only when both are
  sent in the same call, which is also all Plane checks.
- Whether Plane 1.2.3 has the same columns and list behaviour is unknown.

**Noticed, not acted on.** Plane v1.3.1's public API now has a work-item
relations endpoint. This server still writes relations to the database
(decided when the API had none). Moving them to REST would remove a
database write and is worth a separate look.

## 2026-12-14: The Baja instance runs Plane 1.5.1, newer than the 1.3.1 this server was checked against

**Fact.** The Baja Plane instance on TrueNAS runs Plane **v1.5.1**, with
this server (v0.4.0) as a service of the same compose stack
(`deploy/baja-truenas/`). Everything in this repository that says
"verified against v1.3.1" was read from, or run against, 1.3.1 only.
`verify` passed against 1.5.1 on 2026-12-14 (João), including the
work-item modules grant; that covers the schema facts verify checks, not
every tool's behaviour.

**Pinned at 1.5.1.** From v1.5.2 Plane's page converter
(`/live/convert-document/`) requires a secret header that this server does
not send, so page reads and writes would fail. Supporting it is a code
change (a new setting and header), to be made before the Baja instance
moves past 1.5.1.

**What to test after any Plane upgrade**, on the instance, after `verify`
passes and before Bajabot writes again (each from Bajabot or a Claude
chat, on a scratch project):

- **a page write:** `create_page`, then `update_page` in append mode, then
  `read_page`; the text is there, and the page still opens and edits in
  the web editor (the Yjs history was rebased, not replaced);
- **a work-item date change:** `update_work_item` setting a
  `target_date`, then clearing it with `null`; `get_work_item` shows each
  state, and so does the web app;
- **module assignment:** `assign_to_module` and `unassign_from_module`;
  `get_work_item` lists the module and then no longer does (this also
  proves the `modules`/`module_issues` grant still reads the right
  tables);
- **an invitation:** `invite_workspace_member` for a test address; the
  invitation appears in the workspace's member settings and, after that
  address signs up, can be accepted.

Also worth a look: `add_comment` (Bajabot's comments are add-only, so
nothing deletes a test comment; use a scratch work item) and
`create_project` from a Claude chat (its visibility is written straight to
the database, which depends on Plane's schema).

## 2026-12-29: Reads survive a dropped connection to Plane

**What happened.** On the Baja instance one `GET .../issues/` failed with
"Connection reset by peer", seconds after the same call had worked, and the
whole tool call failed with it. The likely cause, not proven: Plane's API
closes idle connections after a short while, and this server reused one at
that moment.

**Decision** (`rest.py`).
- **No connection is reused**: each request opens its own. Inside one Docker
  network that costs next to nothing, and it protects writes too.
- **A read (GET, HEAD, OPTIONS) is repeated up to twice** when the connection
  fails, after 0.5 s and 1.5 s. A timeout is not repeated.
- **A write is never repeated** after a network error: Plane may already have
  done it.
