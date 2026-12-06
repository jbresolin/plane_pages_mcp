# Tool contract

**Contract version:** 1.1.0

This is the contract between plane_pages_mcp and the programs that call it
(Bajabot first). It lists every tool, its arguments, the exact shape of its
result, and how it fails. A client pins a contract version and can rely on
everything written here for that version.

- Server release that introduced this version: 0.4.0 (1.0.0 was never released on its own).
- Guarded by tests: `tests/test_tool_contract.py` fails when a tool's
  signature changes while this version stays the same, when a tool is missing
  from this document, or when a signature printed here differs from the code.
  How to make a change: see "Changing the contract" at the end.

## Versioning

The contract version is separate from the server's release version, because
most releases do not change the tools.

- **Major** (2.0.0): a client written for the old version can break. A tool
  or argument removed or renamed, an argument made required, a result key
  removed or given a different type or meaning, a different default.
- **Minor** (1.1.0): additions an old client does not notice. A new tool, a
  new optional argument, a new result key.
- **Patch** (1.0.1): wording only.

Error *messages* are for people and language models and may change in any
version. Clients must not match on their text. What is fixed is the *way*
each kind of failure is reported, described next.

## How results and failures reach the client

### Success

Every tool returns one JSON object. Over MCP it arrives twice in the same
`tools/call` result:

- `structuredContent`: the object itself. **Read this.**
- `content[0].text`: the same object serialised as JSON text, for clients
  that only handle text.

`isError` is `false`.

Each tool advertises an `outputSchema` of
`{"type": "object", "additionalProperties": true}`. So a client library can
confirm that it received an object, but the keys inside are not described by
a machine-readable schema; they are fixed by this document. A client that
wants strict validation should define its own models from the result shapes
below (confirmed by `tests/test_tool_contract.py::
test_tool_results_reach_an_mcp_client_as_structured_data`).

Inputs, in contrast, are fully described: each tool's `inputSchema` lists its
arguments and types with `additionalProperties: false`.

### Tool error: the tool ran and could not do what was asked

A normal result (`isError` is `false`) whose object has exactly one key:

```json
{"error": "project 'RACEX' not found in workspace 'baja-sul'; available: ['RACE']"}
```

No successful result of any tool has a top-level `error` key, so the check is
unambiguous: **if `structuredContent` has an `error` key, the call failed and
nothing else is in the object.** Each tool below lists its tool errors.

### Refusal and protocol errors: the tool did not run

`isError` is `true`, there is no `structuredContent`, and `content[0].text`
holds a message. This happens when:

- the caller is not allowed (see "Authorisation");
- the arguments do not fit the tool's `inputSchema`: a required argument is
  missing, a value has the wrong type, or an argument is not one the tool has;
- the tool name does not exist;
- something unexpected failed inside the tool (for example the database was
  unreachable, or `page_id` was not a UUID). A write tool that fails this way
  may or may not have taken effect; read the object back before retrying.

### HTTP 401: the request was not authenticated

A missing, unknown or malformed bearer token is answered `401 Unauthorized`
at the HTTP level, before MCP is involved.

## Authentication and authorisation

There are two kinds of caller on the http transport.

**People** sign in with GitHub OAuth. A person whose GitHub login is on the
server's allowlist can list and call every tool in every workspace. Anyone
else is refused on every list and call.

**Programs** send a service token: `Authorization: Bearer ppm_…`. Each token
is configured with a name, a set of workspaces and a set of tools.

- `tools/list` returns only the token's tools.
- Calling any other tool is a refusal.
- Every call is checked against the token's workspaces before the tool runs:
  - a tool with a `workspace` argument: the argument is checked or, when it is
    omitted or empty, the server's default workspace is. With neither, the
    call is refused;
  - `read_page` and `update_page`: the page's owning workspace is looked up
    first. The refusal for a page in another workspace is word for word the
    refusal for a page that does not exist;
  - a work item given as a **UUID** (in `item`, `related_item`, `parent`, or
    inside `items`): its owning workspace is looked up and must be the
    workspace of the call. Work items given as references (`"RACE-42"`) are
    resolved inside the call's workspace and project by the tool itself.
    On a server without the database subsystem this lookup is impossible, so
    work-item UUIDs (and both page tools) are refused there: use references;
  - a work-item argument must be plain text made of letters, digits, `-` and
    `_` (a reference or a UUID). Anything else is refused;
  - `comment_id` must be a UUID.
- Anything that cannot be decided is refused: an unknown kind of caller, a
  token name that is no longer configured, a failed lookup.

The server logs one line per service call with the token's name, the tool,
the workspace and the decision. The token itself is never logged.

The **read-only tools**, which is what `tools=read-only` grants, are:
`get_work_item`, `list_comments`, `list_cycles`, `list_labels`,
`list_modules`, `list_pages`, `list_projects`, `list_states`,
`list_work_items`, `read_page`, `search_pages`.

## Which tools exist on a given server

Tools are registered per subsystem. A server without the database has no
page or relation tools; one without the REST settings has no project,
work-item, comment, cycle or module tools. `tools/list` is the truth for a
given server (and, for a service token, for that token).

## Conventions used below

- `Signature` is the Python signature of the tool: argument names, types and
  defaults, in order. `str | None = None` means the argument is optional.
- Result blocks are JSON with `//` comments. Values are examples; the keys,
  nesting and types are the contract. "or null" marks a value that can be
  `null`.
- `PageSummary` is this object:

```jsonc
{
  "id": "uuid",
  "name": "Race plan",
  "project_identifiers": ["RACE"],
  "archived": false,
  "access": "public",              // or "private"
  "updated_at": "2026-12-06T12:00:00+00:00"   // or null
}
```

- **The `modules` key of a work item** lists the modules the item belongs to,
  as `[{"id": "uuid", "name": "Engine"}, ...]` sorted by name. `[]` means the
  item is in no module. **The key is absent when the server cannot read
  modules** (no database subsystem, the database role lacks
  `SELECT` on `modules` and `module_issues`, or the lookup failed). Absent
  means *unknown*: a client that decides anything from an item's modules
  must treat a missing key as "cannot tell", never as "none". Within one
  result the key is on every work item or on none.
- Dates (`start_date`, `target_date`, `due_before`) are calendar days written
  `YYYY-MM-DD`, with no time and no time zone.
- Timestamps written `"…"` are passed through from Plane as it sent them
  (ISO 8601 text), or `null`.
- Markdown sent to any tool treats tag-like text as text, not HTML (see
  docs/decisions.md, 2026-10-15). Send `format="html"` for real HTML.

## Pages (database subsystem)

### `list_pages`

Read-only. Pages of a workspace, newest first.

Signature:

```text
list_pages(workspace: str | None = None, project: str | None = None, include_archived: bool = False, limit: int = 50) -> dict
```

Arguments:

- `workspace`: workspace slug. Omitted or empty: the server's `WORKSPACE_SLUG` default.
- `project`: project identifier or UUID; omit for the whole workspace.
- `include_archived`: include archived pages.
- `limit`: 1 to 200 (values outside are clamped).

Result:

```jsonc
{
  "pages": [PageSummary, ...],
  "count": 2
}
```

Tool errors (`{"error": "…"}`):

- no workspace given and no server default; unknown workspace
- project not found in the workspace

### `search_pages`

Read-only. Case-insensitive search of page names and body text in one workspace.

Signature:

```text
search_pages(query: str, workspace: str | None = None, limit: int = 20) -> dict
```

Arguments:

- `query`: text to find; must not be blank.
- `workspace`: workspace slug. Omitted or empty: the server's `WORKSPACE_SLUG` default.
- `limit`: 1 to 100 (clamped).

Result:

```jsonc
{
  "pages": [PageSummary + {"snippet": "…text around the first match…"}, ...],
  "count": 1
}
```

Tool errors (`{"error": "…"}`):

- blank query
- no workspace given and no server default; unknown workspace

### `read_page`

Read-only. One page's metadata and content.

Signature:

```text
read_page(page_id: str, format: str = 'markdown') -> dict
```

Arguments:

- `page_id`: page UUID (globally unique, so there is no workspace argument).
- `format`: `"markdown"` or `"html"`.

Result:

```jsonc
{
  "id": "uuid",
  "name": "Race plan",
  "workspace": "baja-sul",
  "project_identifiers": ["RACE"],
  "access": "public",            // or "private"
  "is_locked": false,
  "archived": false,
  "created_at": "2026-12-06T12:00:00+00:00",   // or null
  "updated_at": "2026-12-06T12:00:00+00:00",   // or null
  "format": "markdown",
  "content": "…"
}
```

Tool errors (`{"error": "…"}`):

- `format` is not `markdown` or `html`
- page not found

### `create_page`

Writes. Create a page in a project.

Signature:

```text
create_page(title: str, content: str, project: str, workspace: str, format: str = 'markdown', access: str = 'public') -> dict
```

Arguments:

- `title`: page title.
- `content`: body, markdown or HTML according to `format`.
- `project`: project identifier (e.g. `"RACE"`) or project UUID.
- `workspace`: workspace slug. Required; the server default is never applied.
- `format`: `"markdown"` or `"html"`.
- `access`: `"public"` or `"private"`.

Result:

```jsonc
{
  "id": "uuid",
  "title": "Race plan",
  "project": "RACE",
  "access": "public",
  "workspace": "baja-sul",
  "url": "https://plane.example.com/baja-sul/projects/<project uuid>/pages/<page uuid>"
}
```

Tool errors (`{"error": "…"}`):

- empty `workspace`; unknown workspace or project
- invalid `format` or `access`; content that cannot be converted
- the live converter is unreachable or rejects the content

### `update_page`

Writes. Replace or append to a page's content, optionally changing its title.

Signature:

```text
update_page(page_id: str, content: str, format: str = 'markdown', title: str | None = None, mode: str = 'replace') -> dict
```

Arguments:

- `page_id`: page UUID.
- `content`: markdown or HTML according to `format`.
- `format`: `"markdown"` or `"html"`.
- `title`: new title; omit to keep the current one.
- `mode`: `"replace"` or `"append"`.

Result:

```jsonc
{
  "id": "uuid",
  "mode": "replace",
  "title_updated": false
}
```

Tool errors (`{"error": "…"}`):

- page not found or deleted
- invalid `format` or `mode`; content that cannot be converted
- **the page is open in the Plane editor** (the update is refused; ask the person to close it and retry)
- the open-page check could not run (refused; retry shortly)
- the live converter is unreachable or rejects the content

## Projects and people (REST subsystem)

### `list_projects`

Read-only. Projects of a workspace.

Signature:

```text
list_projects(workspace: str | None = None) -> dict
```

Arguments:

- `workspace`: workspace slug. Omitted or empty: the server's `WORKSPACE_SLUG` default.

Result:

```jsonc
{
  "workspace": "baja-sul",
  "projects": [
    {"id": "uuid", "name": "Race", "identifier": "RACE", "description": ""}
  ],
  "count": 1
}
```

Tool errors (`{"error": "…"}`):

- no workspace given and no server default; unknown workspace
- Plane REST failure (403 when the server's Plane user is not a member of the project, 429 after the retry budget, any other non-2xx)

### `create_project`

Writes. Create a project, private by default, and add a lead as project Admin.

Signature:

```text
create_project(workspace: str, name: str, identifier: str, description: str | None = None, lead: str | None = None, visibility: str = 'private') -> dict
```

Arguments:

- `workspace`: workspace slug. Required; the server default is never applied.
- `name`: project name; none of ``& + , : ; $ ^ } { * = ? @ # | ' < > . ( ) % ! -``; at most 255 characters.
- `identifier`: 1 to 10 letters or digits; stored uppercase.
- `description`: plain text.
- `lead`: email or exact display name of a workspace Admin or Member. Omitted: the server's `DEFAULT_PROJECT_LEAD`.
- `visibility`: `"private"` or `"public"`.

Result:

```jsonc
{
  "id": "uuid",
  "identifier": "RACE",
  "name": "Race",
  "workspace": "baja-sul",
  "visibility": "private",       // what the project really is; may be "public" (see notes)
  "lead": "ana@example.com",     // or null
  "notes": ["…"]                 // always read: lead not added, could not be made private, …
}
```

Tool errors (`{"error": "…"}`):

- empty `workspace`
- invalid name, identifier or visibility
- lead not found, ambiguous, or a workspace Guest (nothing is created)
- `visibility="private"` without database access or the column grant (nothing is created)
- name or identifier already in use (says which)
- Plane REST failure (403 when the server's Plane user is not a member of the project, 429 after the retry budget, any other non-2xx)

### `add_project_member`

Writes. Add an existing workspace Admin or Member to a project.

Signature:

```text
add_project_member(workspace: str, project: str, member: str, role: str) -> dict
```

Arguments:

- `workspace`: workspace slug. Required; the server default is never applied.
- `project`: project identifier (e.g. `"RACE"`) or project UUID.
- `member`: email (any letter case) or exact display name of a workspace member.
- `role`: `"admin"` or `"member"`.

Result:

```jsonc
{
  "project": "RACE",
  "member": "ana@example.com",
  "role": "member",
  "workspace": "baja-sul"
}
```

Tool errors (`{"error": "…"}`):

- empty `workspace`
- role is not `admin` or `member`
- no member, or several members, match (the message lists candidates)
- the person is a workspace Guest
- project not found in the workspace (the message lists the available identifiers)
- Plane refuses the addition (e.g. already a project member)

### `invite_workspace_member`

Writes. Invite a person who is not yet in the workspace, by email. Plane sends **no email**; the person accepts after signing in with that address.

Signature:

```text
invite_workspace_member(workspace: str, email: str, role: str) -> dict
```

Arguments:

- `workspace`: workspace slug. Required; the server default is never applied.
- `email`: the person's address; trimmed and stored lowercase.
- `role`: `"admin"`, `"member"` or `"guest"`: the workspace role they get on accepting.

Result:

```jsonc
{
  "workspace": "baja-sul",
  "email": "new.person@example.com",
  "role": "member",
  "invitation_id": "uuid",
  "notes": ["…"]                 // always read: no email was sent; what the person must do
}
```

Tool errors (`{"error": "…"}`):

- empty `workspace`
- `email` is not an email address; role is not `admin`, `member` or `guest`
- the address already belongs to a workspace member
- the address already has an invitation
- the server's Plane user is not a workspace Admin (Plane answers 403)
- Plane REST failure (403 when the server's Plane user is not a member of the project, 429 after the retry budget, any other non-2xx)

## Work items (REST subsystem)

### `list_work_items`

Read-only. Work items of a project. States and assignees are names, not UUIDs.

Signature:

```text
list_work_items(project: str, workspace: str | None = None, state_name: str | None = None, assignee: str | None = None, limit: int = 50, due_before: str | None = None, open_only: bool = False) -> dict
```

Arguments:

- `project`: project identifier (e.g. `"RACE"`) or project UUID.
- `workspace`: workspace slug. Omitted or empty: the server's `WORKSPACE_SLUG` default.
- `state_name`: keep only this state (case-insensitive name).
- `assignee`: keep only items assigned to this display name or email (case-insensitive).
- `limit`: 1 to 200 (clamped). Applied after all filters.
- `due_before`: a date. Keep only items whose `target_date` is **earlier than**
  this day. Items without a target date are left out.
- `open_only`: keep only items whose state group is not `completed` or
  `cancelled`.

Overdue work items are `due_before=<today>` with `open_only=true`. The client
supplies "today" (in its own time zone); the server has no notion of it.

Plane's REST API cannot filter work items by date or state, so all filters
are applied by this server to the project's listing. With `due_before` or
`open_only` the server reads every page of that listing (at most 5 requests)
and reports in `truncated` whether it saw everything. Without them it reads
the first page only, as in 1.0.0 (Plane's default page holds up to 1000
items).

Result:

```jsonc
{
  "workspace": "baja-sul",
  "project": "RACE",
  "work_items": [
    {
      "id": "uuid",
      "sequence_id": "RACE-42",
      "name": "Buy tyres",
      "state": "In Progress",       // or null
      "assignees": ["Ana"],
      "priority": "high",           // urgent | high | medium | low | none
      "start_date": "2026-12-01",   // or null
      "target_date": "2026-12-14",  // or null
      "updated_at": "2026-12-06T12:00:00Z",
      "modules": [{"id": "uuid", "name": "Engine"}]   // key absent = unknown (see Conventions)
    }
  ],
  "count": 1,
  "truncated": false              // only present with due_before or open_only;
                                  // true = the project has more items than were read,
                                  // so matching items may be missing
}
```

Tool errors (`{"error": "…"}`):

- no workspace given and no server default; unknown workspace
- project not found in the workspace (the message lists the available identifiers)
- `due_before` is not a `YYYY-MM-DD` date
- Plane REST failure (403 when the server's Plane user is not a member of the project, 429 after the retry budget, any other non-2xx)

### `get_work_item`

Read-only. One work item in full. `relations` is present only when the database subsystem is enabled; `modules` only when the server can read modules.

Signature:

```text
get_work_item(item: str, project: str, workspace: str | None = None) -> dict
```

Arguments:

- `item`: work item as a reference (`"RACE-42"`) or UUID.
- `project`: project identifier (e.g. `"RACE"`) or project UUID.
- `workspace`: workspace slug. Omitted or empty: the server's `WORKSPACE_SLUG` default.

Result:

```jsonc
{
  "id": "uuid",
  "sequence_id": "RACE-42",
  "name": "Buy tyres",
  "workspace": "baja-sul",
  "project": "RACE",
  "state": "In Progress",          // or null
  "priority": "high",
  "assignees": ["Ana"],
  "labels": ["bug"],
  "parent": "RACE-7",              // or null
  "sub_issues_count": 0,           // or null
  "start_date": "2026-12-01",      // or null
  "target_date": "2026-12-14",     // or null
  "created_at": "…",
  "updated_at": "…",
  "description": "markdown",
  "relations": [                   // only with the database subsystem
    {"relation": "blocked_by", "related_item": "RACE-9"}
  ],
  "modules": [{"id": "uuid", "name": "Engine"}]   // key absent = unknown (see Conventions)
}
```

Tool errors (`{"error": "…"}`):

- no workspace given and no server default; unknown workspace
- project not found in the workspace (the message lists the available identifiers)
- work item not found; `item` is neither a UUID nor a reference like `RACE-42`
- Plane REST failure (403 when the server's Plane user is not a member of the project, 429 after the retry budget, any other non-2xx)

### `create_work_item`

Writes. Create a work item.

Signature:

```text
create_work_item(project: str, title: str, workspace: str, description: str | None = None, state_name: str | None = None, priority: str | None = None, assignees: list[str] | None = None, labels: list[str] | None = None, parent: str | None = None, start_date: str | None = None, target_date: str | None = None) -> dict
```

Arguments:

- `project`: project identifier (e.g. `"RACE"`) or project UUID.
- `title`: work item title.
- `workspace`: workspace slug. Required; the server default is never applied.
- `description`: markdown body.
- `state_name`: state name (e.g. `"Todo"`).
- `priority`: `urgent`, `high`, `medium`, `low` or `none`.
- `assignees`: member display names or emails.
- `labels`: label names.
- `parent`: parent work item (reference or UUID); makes this a sub-work-item.
- `start_date`, `target_date`: dates (`YYYY-MM-DD`). Omitted or null: no date.

Result:

```jsonc
{
  "id": "uuid",
  "sequence_id": "RACE-43",
  "name": "Buy tyres",
  "workspace": "baja-sul",
  "project": "RACE"
}
```

Tool errors (`{"error": "…"}`):

- empty `workspace`
- project not found in the workspace (the message lists the available identifiers)
- unknown state, priority, assignee, label or parent (the message lists the valid options)
- a date not written `YYYY-MM-DD`; `start_date` after `target_date`
- Plane REST failure (403 when the server's Plane user is not a member of the project, 429 after the retry budget, any other non-2xx)

### `update_work_item`

Writes. Change some fields of a work item. Only the fields supplied are sent.

Signature:

```text
update_work_item(item: str, project: str, workspace: str | None = None, title: str | None = None, description: str | None = None, state_name: str | None = None, priority: str | None = None, assignees: list[str] | None = None, labels: list[str] | None = None, parent: str | None = None, start_date: str | None = 'unchanged', target_date: str | None = 'unchanged') -> dict
```

Arguments:

- `item`: work item as a reference (`"RACE-42"`) or UUID.
- `project`: project identifier (e.g. `"RACE"`) or project UUID.
- `workspace`: workspace slug. Omitted or empty: the server's `WORKSPACE_SLUG` default.
- `title`, `description`, `state_name`, `priority`, `assignees`, `labels`: any subset; same meaning as in `create_work_item`. `assignees` and `labels` replace the current lists.
- `parent`: re-parent under this work item (reference or UUID).
- `start_date`, `target_date`: a date (`YYYY-MM-DD`) sets it; **`null` clears it**; leaving the argument out keeps the current date. (The default shown in the signature, `'unchanged'`, is how the server tells "left out" from `null`; clients should omit the argument and not send that word.)

Result:

```jsonc
{
  "id": "uuid",
  "sequence_id": "RACE-42",
  "updated_fields": ["name", "priority", "target_date"]   // Plane field names, sorted
}
```

Tool errors (`{"error": "…"}`):

- no workspace given and no server default; unknown workspace
- project not found in the workspace (the message lists the available identifiers)
- work item not found; `item` is neither a UUID nor a reference like `RACE-42`
- no fields supplied
- unknown state, priority, assignee, label or parent (the message lists the valid options)
- a date not written `YYYY-MM-DD`; `start_date` after `target_date` when both are sent in the same call
- Plane REST failure (403 when the server's Plane user is not a member of the project, 429 after the retry budget, any other non-2xx)

### `list_states`

Read-only. A project's states. `group` is one of `backlog`, `unstarted`, `started`, `completed`, `cancelled`.

Signature:

```text
list_states(project: str, workspace: str | None = None) -> dict
```

Arguments:

- `project`: project identifier (e.g. `"RACE"`) or project UUID.
- `workspace`: workspace slug. Omitted or empty: the server's `WORKSPACE_SLUG` default.

Result:

```jsonc
{
  "workspace": "baja-sul",
  "project": "RACE",
  "states": [{"id": "uuid", "name": "Todo", "group": "unstarted"}]
}
```

Tool errors (`{"error": "…"}`):

- no workspace given and no server default; unknown workspace
- project not found in the workspace (the message lists the available identifiers)
- Plane REST failure (403 when the server's Plane user is not a member of the project, 429 after the retry budget, any other non-2xx)

### `list_labels`

Read-only. A project's labels.

Signature:

```text
list_labels(project: str, workspace: str | None = None) -> dict
```

Arguments:

- `project`: project identifier (e.g. `"RACE"`) or project UUID.
- `workspace`: workspace slug. Omitted or empty: the server's `WORKSPACE_SLUG` default.

Result:

```jsonc
{
  "workspace": "baja-sul",
  "project": "RACE",
  "labels": [{"id": "uuid", "name": "bug"}]
}
```

Tool errors (`{"error": "…"}`):

- no workspace given and no server default; unknown workspace
- project not found in the workspace (the message lists the available identifiers)
- Plane REST failure (403 when the server's Plane user is not a member of the project, 429 after the retry budget, any other non-2xx)

## Comments (REST subsystem)

### `list_comments`

Read-only. Comments of a work item, bodies as markdown.

Signature:

```text
list_comments(item: str, project: str, workspace: str | None = None) -> dict
```

Arguments:

- `item`: work item as a reference (`"RACE-42"`) or UUID.
- `project`: project identifier (e.g. `"RACE"`) or project UUID.
- `workspace`: workspace slug. Omitted or empty: the server's `WORKSPACE_SLUG` default.

Result:

```jsonc
{
  "workspace": "baja-sul",
  "project": "RACE",
  "work_item": "RACE-42",          // the `item` argument as given
  "comments": [
    {
      "id": "uuid",
      "actor": "Ana",               // display name; the user UUID if unknown
      "created_at": "…",
      "updated_at": "…",
      "edited": false,
      "body": "markdown"
    }
  ],
  "count": 1
}
```

Tool errors (`{"error": "…"}`):

- no workspace given and no server default; unknown workspace
- project not found in the workspace (the message lists the available identifiers)
- work item not found; `item` is neither a UUID nor a reference like `RACE-42`
- Plane REST failure (403 when the server's Plane user is not a member of the project, 429 after the retry budget, any other non-2xx)

### `add_comment`

Writes. Add a comment to a work item.

Signature:

```text
add_comment(item: str, body: str, project: str, workspace: str | None = None, format: str = 'markdown') -> dict
```

Arguments:

- `item`: work item as a reference (`"RACE-42"`) or UUID.
- `body`: comment text, markdown or HTML according to `format`.
- `project`: project identifier (e.g. `"RACE"`) or project UUID.
- `workspace`: workspace slug. Omitted or empty: the server's `WORKSPACE_SLUG` default.
- `format`: `"markdown"` or `"html"`.

Result:

```jsonc
{
  "id": "uuid",                    // the new comment
  "work_item": "RACE-42"           // the `item` argument as given
}
```

Tool errors (`{"error": "…"}`):

- no workspace given and no server default; unknown workspace
- project not found in the workspace (the message lists the available identifiers)
- work item not found; `item` is neither a UUID nor a reference like `RACE-42`
- invalid `format`
- Plane REST failure (403 when the server's Plane user is not a member of the project, 429 after the retry budget, any other non-2xx)

### `update_comment`

Writes. Replace a comment's body.

Signature:

```text
update_comment(item: str, comment_id: str, body: str, project: str, workspace: str | None = None, format: str = 'markdown') -> dict
```

Arguments:

- `item`: work item as a reference (`"RACE-42"`) or UUID.
- `comment_id`: comment UUID from `list_comments`.
- `body`: new text, markdown or HTML according to `format`.
- `project`: project identifier (e.g. `"RACE"`) or project UUID.
- `workspace`: workspace slug. Omitted or empty: the server's `WORKSPACE_SLUG` default.
- `format`: `"markdown"` or `"html"`.

Result:

```jsonc
{
  "id": "uuid",
  "updated": true
}
```

Tool errors (`{"error": "…"}`):

- no workspace given and no server default; unknown workspace
- project not found in the workspace (the message lists the available identifiers)
- work item not found; `item` is neither a UUID nor a reference like `RACE-42`
- comment not found
- invalid `format`
- Plane REST failure (403 when the server's Plane user is not a member of the project, 429 after the retry budget, any other non-2xx)

### `delete_comment`

Writes. Delete a comment.

Signature:

```text
delete_comment(item: str, comment_id: str, project: str, workspace: str | None = None) -> dict
```

Arguments:

- `item`: work item as a reference (`"RACE-42"`) or UUID.
- `comment_id`: comment UUID from `list_comments`.
- `project`: project identifier (e.g. `"RACE"`) or project UUID.
- `workspace`: workspace slug. Omitted or empty: the server's `WORKSPACE_SLUG` default.

Result:

```jsonc
{
  "id": "uuid",
  "deleted": true
}
```

Tool errors (`{"error": "…"}`):

- no workspace given and no server default; unknown workspace
- project not found in the workspace (the message lists the available identifiers)
- work item not found; `item` is neither a UUID nor a reference like `RACE-42`
- comment not found
- Plane REST failure (403 when the server's Plane user is not a member of the project, 429 after the retry budget, any other non-2xx)

## Work-item relations (database subsystem)

### `link_work_items`

Writes. Create the relation "`item` `relation_type` `related_item`". Both items must be in `project`.

Signature:

```text
link_work_items(item: str, related_item: str, relation_type: str, project: str, workspace: str | None = None) -> dict
```

Arguments:

- `item`: the subject work item (reference or UUID).
- `related_item`: the object work item (reference or UUID).
- `relation_type`: `blocks`, `blocking`, `blocked_by`, `relates_to`, `duplicate`, `duplicate_of`, `start_before`, `start_after`, `finish_before`, `finish_after`, `implements` or `implemented_by`.
- `project`: project identifier or UUID both items belong to.
- `workspace`: workspace slug. Omitted or empty: the server's `WORKSPACE_SLUG` default.

Result:

```jsonc
{
  "item": "RACE-42",
  "relation": "blocks",
  "related_item": "RACE-9",
  "stored_as": {"relation_type": "blocked_by", "issue": "uuid", "related_issue": "uuid"}
}
```

Tool errors (`{"error": "…"}`):

- no workspace given and no server default; unknown workspace
- project or either work item not found
- unknown relation type (the message lists the valid ones)
- an item related to itself
- the relation already exists

### `unlink_work_items`

Writes. Remove the relation "`item` `relation_type` `related_item`".

Signature:

```text
unlink_work_items(item: str, related_item: str, relation_type: str, project: str, workspace: str | None = None) -> dict
```

Arguments:

- Same arguments as `link_work_items`.

Result:

```jsonc
{
  "removed": 1,
  "item": "RACE-42",
  "relation": "blocks",
  "related_item": "RACE-9"
}
```

Tool errors (`{"error": "…"}`):

- no workspace given and no server default; unknown workspace
- project or either work item not found
- unknown relation type
- no such relation exists

## Cycles and modules (REST subsystem)

### `list_cycles`

Read-only. Cycles of a project.

Signature:

```text
list_cycles(project: str, workspace: str | None = None) -> dict
```

Arguments:

- `project`: project identifier (e.g. `"RACE"`) or project UUID.
- `workspace`: workspace slug. Omitted or empty: the server's `WORKSPACE_SLUG` default.

Result:

```jsonc
{
  "workspace": "baja-sul",
  "project": "RACE",
  "cycles": [
    {
      "id": "uuid",
      "name": "Sprint 1",
      "start_date": "2026-12-01",   // or null
      "total_issues": 4,            // or null
      "completed_issues": 1,        // or null
      "end_date": "2026-12-14"      // or null
    }
  ],
  "count": 1
}
```

Tool errors (`{"error": "…"}`):

- no workspace given and no server default; unknown workspace
- project not found in the workspace (the message lists the available identifiers)
- Plane REST failure (403 when the server's Plane user is not a member of the project, 429 after the retry budget, any other non-2xx)

### `create_cycle`

Writes. Create a cycle.

Signature:

```text
create_cycle(project: str, name: str, workspace: str, start_date: str | None = None, end_date: str | None = None, description: str | None = None) -> dict
```

Arguments:

- `project`: project identifier (e.g. `"RACE"`) or project UUID.
- `name`: cycle name.
- `workspace`: workspace slug. Required; the server default is never applied.
- `start_date`, `end_date`: ISO dates (`YYYY-MM-DD`).
- `description`: plain text.

Result:

```jsonc
{
  "id": "uuid",
  "name": "Sprint 1",
  "kind": "cycle",
  "workspace": "baja-sul",
  "project": "RACE"
}
```

Tool errors (`{"error": "…"}`):

- empty `workspace`
- project not found in the workspace (the message lists the available identifiers)
- Plane REST failure (403 when the server's Plane user is not a member of the project, 429 after the retry budget, any other non-2xx)

### `delete_cycle`

Writes. Delete a cycle. Its work items are kept.

Signature:

```text
delete_cycle(cycle: str, project: str, workspace: str | None = None) -> dict
```

Arguments:

- `cycle`: cycle name (case-insensitive) or UUID.
- `project`: project identifier (e.g. `"RACE"`) or project UUID.
- `workspace`: workspace slug. Omitted or empty: the server's `WORKSPACE_SLUG` default.

Result:

```jsonc
{
  "deleted": "cycle",
  "id": "uuid",
  "name": "Sprint 1"
}
```

Tool errors (`{"error": "…"}`):

- no workspace given and no server default; unknown workspace
- project not found in the workspace (the message lists the available identifiers)
- cycle not found (the message lists the existing ones)
- Plane REST failure (403 when the server's Plane user is not a member of the project, 429 after the retry budget, any other non-2xx)

### `assign_to_cycle`

Writes. Add work items to a cycle.

Signature:

```text
assign_to_cycle(cycle: str, items: list[str], project: str, workspace: str | None = None) -> dict
```

Arguments:

- `cycle`: cycle name or UUID.
- `items`: work items, each a reference or UUID; at least one.
- `project`: project identifier (e.g. `"RACE"`) or project UUID.
- `workspace`: workspace slug. Omitted or empty: the server's `WORKSPACE_SLUG` default.

Result:

```jsonc
{
  "assigned_to": "cycle",
  "name": "Sprint 1",
  "work_items": ["RACE-42", "RACE-43"],   // the `items` argument as given
  "count": 2
}
```

Tool errors (`{"error": "…"}`):

- no workspace given and no server default; unknown workspace
- project not found in the workspace (the message lists the available identifiers)
- cycle not found
- empty `items`
- work item not found; `item` is neither a UUID nor a reference like `RACE-42`
- Plane REST failure (403 when the server's Plane user is not a member of the project, 429 after the retry budget, any other non-2xx)

### `unassign_from_cycle`

Writes. Remove work items from a cycle. Items that are not in it are skipped silently.

Signature:

```text
unassign_from_cycle(cycle: str, items: list[str], project: str, workspace: str | None = None) -> dict
```

Arguments:

- `cycle`: cycle name or UUID.
- `items`: work items, each a reference or UUID; at least one.
- `project`: project identifier (e.g. `"RACE"`) or project UUID.
- `workspace`: workspace slug. Omitted or empty: the server's `WORKSPACE_SLUG` default.

Result:

```jsonc
{
  "unassigned_from": "cycle",
  "name": "Sprint 1",
  "removed": 1                     // how many were actually in the cycle
}
```

Tool errors (`{"error": "…"}`):

- no workspace given and no server default; unknown workspace
- project not found in the workspace (the message lists the available identifiers)
- cycle not found
- empty `items`
- work item not found; `item` is neither a UUID nor a reference like `RACE-42`
- Plane REST failure (403 when the server's Plane user is not a member of the project, 429 after the retry budget, any other non-2xx)

### `list_modules`

Read-only. Modules of a project. Same as `list_cycles` with two differences: the list key is `modules`, and each entry also has `status`; `end_date` holds the module's target date.

Signature:

```text
list_modules(project: str, workspace: str | None = None) -> dict
```

Arguments:

- `project`: project identifier (e.g. `"RACE"`) or project UUID.
- `workspace`: workspace slug. Omitted or empty: the server's `WORKSPACE_SLUG` default.

Result:

```jsonc
{
  "workspace": "baja-sul",
  "project": "RACE",
  "modules": [
    {
      "id": "uuid",
      "name": "Engine",
      "start_date": null,
      "total_issues": 4,
      "completed_issues": 1,
      "end_date": "2026-12-14",
      "status": "in-progress"       // Plane's module status; or null
    }
  ],
  "count": 1
}
```

Tool errors (`{"error": "…"}`):

- no workspace given and no server default; unknown workspace
- project not found in the workspace (the message lists the available identifiers)
- Plane REST failure (403 when the server's Plane user is not a member of the project, 429 after the retry budget, any other non-2xx)

### `create_module`

Writes. Create a module. `end_date` becomes the module's target date.

Signature:

```text
create_module(project: str, name: str, workspace: str, start_date: str | None = None, end_date: str | None = None, description: str | None = None) -> dict
```

Arguments:

- `project`: project identifier (e.g. `"RACE"`) or project UUID.
- `name`: module name.
- `workspace`: workspace slug. Required; the server default is never applied.
- `start_date`, `end_date`: ISO dates (`YYYY-MM-DD`).
- `description`: plain text.

Result:

```jsonc
{
  "id": "uuid",
  "name": "Engine",
  "kind": "module",
  "workspace": "baja-sul",
  "project": "RACE"
}
```

Tool errors (`{"error": "…"}`):

- empty `workspace`
- project not found in the workspace (the message lists the available identifiers)
- Plane REST failure (403 when the server's Plane user is not a member of the project, 429 after the retry budget, any other non-2xx)

### `delete_module`

Writes. Delete a module. Its work items are kept.

Signature:

```text
delete_module(module: str, project: str, workspace: str | None = None) -> dict
```

Arguments:

- `module`: module name (case-insensitive) or UUID.
- `project`: project identifier (e.g. `"RACE"`) or project UUID.
- `workspace`: workspace slug. Omitted or empty: the server's `WORKSPACE_SLUG` default.

Result:

```jsonc
{
  "deleted": "module",
  "id": "uuid",
  "name": "Engine"
}
```

Tool errors (`{"error": "…"}`):

- no workspace given and no server default; unknown workspace
- project not found in the workspace (the message lists the available identifiers)
- module not found (the message lists the existing ones)
- Plane REST failure (403 when the server's Plane user is not a member of the project, 429 after the retry budget, any other non-2xx)

### `assign_to_module`

Writes. Add work items to a module.

Signature:

```text
assign_to_module(module: str, items: list[str], project: str, workspace: str | None = None) -> dict
```

Arguments:

- `module`: module name or UUID.
- `items`: work items, each a reference or UUID; at least one.
- `project`: project identifier (e.g. `"RACE"`) or project UUID.
- `workspace`: workspace slug. Omitted or empty: the server's `WORKSPACE_SLUG` default.

Result:

```jsonc
{
  "assigned_to": "module",
  "name": "Engine",
  "work_items": ["RACE-42"],
  "count": 1
}
```

Tool errors (`{"error": "…"}`):

- no workspace given and no server default; unknown workspace
- project not found in the workspace (the message lists the available identifiers)
- module not found
- empty `items`
- work item not found; `item` is neither a UUID nor a reference like `RACE-42`
- Plane REST failure (403 when the server's Plane user is not a member of the project, 429 after the retry budget, any other non-2xx)

### `unassign_from_module`

Writes. Remove work items from a module. Items that are not in it are skipped silently.

Signature:

```text
unassign_from_module(module: str, items: list[str], project: str, workspace: str | None = None) -> dict
```

Arguments:

- `module`: module name or UUID.
- `items`: work items, each a reference or UUID; at least one.
- `project`: project identifier (e.g. `"RACE"`) or project UUID.
- `workspace`: workspace slug. Omitted or empty: the server's `WORKSPACE_SLUG` default.

Result:

```jsonc
{
  "unassigned_from": "module",
  "name": "Engine",
  "removed": 1
}
```

Tool errors (`{"error": "…"}`):

- no workspace given and no server default; unknown workspace
- project not found in the workspace (the message lists the available identifiers)
- module not found
- empty `items`
- work item not found; `item` is neither a UUID nor a reference like `RACE-42`
- Plane REST failure (403 when the server's Plane user is not a member of the project, 429 after the retry budget, any other non-2xx)
## Changing the contract

1. Change the tool in `src/plane_pages_mcp/server.py` (and, for a new tool,
   add its line to `src/plane_pages_mcp/tool_policy.py`).
2. Update this document: the tool's section, the **Contract version** at the
   top (see "Versioning"), and a new entry in the change log below.
3. Run `python scripts/tool_contract_lock.py --write`. It rewrites
   `docs/tool-contract.lock.json`, and refuses if signatures changed while the
   version did not.
4. Run the tests.

A change to a result shape does not alter a signature, so no test can notice
it. It still needs steps 2 to 4: the same version rules apply.

## Change log

### 1.1.0 (server 0.4.0, 2026-12-06)

Additions only; a client written for 1.0.0 keeps working.

- `get_work_item` and `list_work_items`: each work item has `start_date` and
  `target_date`, and, when the server can read modules, `modules` (see
  "Conventions used below": an absent key means unknown).
- `list_work_items`: new optional arguments `due_before` and `open_only`, and
  the result key `truncated` when either is used.
- `create_work_item`: new optional arguments `start_date`, `target_date`.
- `update_work_item`: new optional arguments `start_date`, `target_date`
  (`null` clears); `updated_fields` can now name them.
- No new tools, so service-token configuration is unaffected.

### 1.0.0 (server 0.4.0, 2026-12-06)

First version of this document. It describes the tools as they were in
server 0.3.0, unchanged, plus:

- new tool `invite_workspace_member`;
- service-token authorisation (section "Authentication and authorisation").
