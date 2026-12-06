"""Tests that keep docs/tool-contract.md true.

Background: docs/tool-contract.md is the written agreement between this
server and the programs that call it (Bajabot first). It lists every tool,
its arguments and its result, and it has a version number. Bajabot is built
against one version. If a tool's arguments changed here while the document
kept its version, Bajabot would break with no warning.

Three files are compared in these tests:
  * the code: the tools registered in src/plane_pages_mcp/server.py;
  * the document: docs/tool-contract.md (for people);
  * the lock: docs/tool-contract.lock.json (for these tests). It stores every
    tool's signature next to the contract version they were written for.

A "signature" is a tool's argument names, types and default values, e.g.
    read_page(page_id: str, format: str = 'markdown') -> dict

If the first test here fails after you changed a tool, that is the guard
working. Do what docs/tool-contract.md says under "Changing the contract".
"""

import asyncio
import importlib.util
import json
import pathlib
import re
from types import SimpleNamespace

import pytest
from fastmcp import Client

from plane_pages_mcp.server import build_mcp
from plane_pages_mcp.tool_policy import READ_ONLY_TOOL_NAMES

from two_workspace_plane import PAGE_IN_BAJA, FakeDatabase, FakeRest

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _load_lock_script():
    # The script lives in scripts/, not in the package, so load it by path.
    spec = importlib.util.spec_from_file_location(
        "tool_contract_lock", ROOT / "scripts" / "tool_contract_lock.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


lock_script = _load_lock_script()
DOCUMENT = (ROOT / "docs" / "tool-contract.md").read_text()
LOCK = json.loads((ROOT / "docs" / "tool-contract.lock.json").read_text())


# --- the guard itself ------------------------------------------------------------


def test_tool_signatures_in_the_code_match_the_lock_and_the_documents_version():
    # Checks: every tool's signature in the code equals the one stored in the
    # lock, and the lock was written for the version the document shows.
    # Why: this is the test that fails when a tool's signature changes
    # without the document's version changing. The failure message lists
    # what changed and what to do.
    found = lock_script.problems(
        lock_script.current_signatures(),
        lock_script.read_contract_version(DOCUMENT),
        LOCK,
    )

    assert found == [], "\n".join(found)


def test_a_changed_signature_with_an_unchanged_version_is_reported():
    # Checks the guard on a made-up example: pretend read_page gained an
    # argument while the document still says the lock's version. The checker
    # must report the change.
    changed = dict(LOCK["signatures"])
    changed["read_page"] = "(page_id: str, format: str = 'markdown', revision: int = 0) -> dict"

    found = lock_script.problems(changed, LOCK["contract_version"], LOCK)

    assert any(line.startswith("changed tool read_page") for line in found)
    assert any("raise 'Contract version'" in line for line in found)


def test_an_added_or_removed_tool_with_an_unchanged_version_is_reported():
    # Checks: a brand-new tool, and a tool that disappeared, both count as
    # contract changes.
    with_new_tool = {**LOCK["signatures"], "archive_page": "(page_id: str) -> dict"}
    without_read_page = {name: sig for name, sig in LOCK["signatures"].items() if name != "read_page"}

    assert any("new tool archive_page" in line
               for line in lock_script.problems(with_new_tool, LOCK["contract_version"], LOCK))
    assert any("removed tool read_page" in line
               for line in lock_script.problems(without_read_page, LOCK["contract_version"], LOCK))


def test_the_lock_cannot_be_rewritten_for_changed_signatures_until_the_version_is_raised():
    # Background: the lock is only ever updated by
    # `python scripts/tool_contract_lock.py --write`.
    # Checks: with a changed signature, that command refuses while the
    # document's version is the old one, and agrees once it has been raised.
    # Why: otherwise "just regenerate the lock" would be a way to silence the
    # first test without telling Bajabot anything.
    changed = {**LOCK["signatures"], "read_page": "(page_id: str, revision: int = 0) -> dict"}

    with pytest.raises(ValueError, match="Raise the version"):
        lock_script.new_lock(changed, LOCK["contract_version"], LOCK)

    rewritten = lock_script.new_lock(changed, "9.0.0", LOCK)
    assert rewritten == {"contract_version": "9.0.0", "signatures": changed}


# --- the document covers every tool, accurately -------------------------------------


def documented_signatures() -> dict[str, str]:
    """Tool name -> signature, as printed in the document's ```text blocks."""
    found = {}
    for block in re.findall(r"```text\n(.*?)\n```", DOCUMENT, flags=re.DOTALL):
        name, _, rest = block.partition("(")
        found[name] = "(" + rest
    return found


def test_every_tool_has_a_section_in_the_document_showing_its_exact_signature():
    # Checks: for each tool in the code there is a section in the document,
    # and the signature printed there is character for character the one in
    # the code. No section exists for a tool that is not in the code.
    # Why: a client developer reads the document, not server.py.
    assert documented_signatures() == lock_script.current_signatures()


def test_every_tool_section_describes_arguments_result_and_errors():
    # Checks: each tool's section contains the three parts the contract
    # promises: "Arguments:", "Result:" and "Tool errors".
    sections = re.split(r"^### `", DOCUMENT, flags=re.MULTILINE)[1:]
    tool_sections = {s.split("`", 1)[0]: s for s in sections if s.split("`", 1)[0] in LOCK["signatures"]}

    assert set(tool_sections) == set(LOCK["signatures"])
    for name, text in tool_sections.items():
        section = text.split("\n## ", 1)[0]  # stop at the next top-level heading
        for part in ("Arguments:", "Result:", "Tool errors"):
            assert part in section, f"{name} is missing '{part}'"


def test_the_documents_list_of_read_only_tools_is_the_real_one():
    # Checks: the sentence listing what "tools=read-only" grants names
    # exactly the tools the code treats as read-only.
    paragraph = DOCUMENT.split("The **read-only tools**", 1)[1].split("\n\n", 1)[0]

    assert set(re.findall(r"`([a-z_]+)`", paragraph)) == READ_ONLY_TOOL_NAMES


def test_the_change_log_has_an_entry_for_the_current_version():
    # Checks: the version at the top of the document has its own entry in
    # the change log at the bottom.
    version = lock_script.read_contract_version(DOCUMENT)
    change_log = DOCUMENT.split("## Change log", 1)[1]

    assert f"### {version} " in change_log


# --- results really are structured data ----------------------------------------------


def call_in_memory(tool_name: str, arguments: dict):
    """Call a tool through a real MCP client connected straight to the server.

    No network and no sign-in: FastMCP can connect a client to a server
    object in the same process. The MCP messages are the same as over HTTP.
    Returns (the tool's description as the client sees it, the call's result).
    """
    state = SimpleNamespace(
        db=FakeDatabase(), rest=FakeRest(), live=None, presence=None,
        cfg=None, workspace_slug=lambda explicit: explicit,
    )

    async def run():
        async with Client(build_mcp(state)) as client:
            description = next(t for t in await client.list_tools() if t.name == tool_name)
            return description, await client.call_tool(tool_name, arguments, raise_on_error=False)

    return asyncio.run(run())


def test_tool_results_reach_an_mcp_client_as_structured_data():
    # Background: an MCP tool result can carry plain text, and/or
    # "structured content": real JSON with keys and typed values. A program
    # should not have to parse text.
    # Checks: read_page's result arrives as structured content (a dictionary
    # with the documented keys and Python types), the text form is the same
    # data as JSON, and the tool advertises an output schema saying "object".
    description, result = call_in_memory("read_page", {"page_id": PAGE_IN_BAJA})

    assert result.is_error is False
    assert description.outputSchema["type"] == "object"
    page = result.structured_content
    assert set(page) == {"id", "name", "workspace", "project_identifiers", "access", "is_locked",
                         "archived", "created_at", "updated_at", "format", "content"}
    assert page["project_identifiers"] == ["RACE"]      # a real list
    assert page["is_locked"] is False                   # a real boolean
    assert json.loads(result.content[0].text) == page   # the text is the same data


def test_a_tool_error_is_a_normal_result_with_only_an_error_key():
    # Checks: asking for a page that does not exist is NOT an MCP-level
    # error. It is a normal structured result whose only key is "error".
    # Why: the contract tells clients to detect failure by that key.
    _description, result = call_in_memory(
        "read_page", {"page_id": "99999999-9999-4999-8999-999999999999"}
    )

    assert result.is_error is False
    assert list(result.structured_content) == ["error"]


@pytest.mark.parametrize("bad_arguments", [
    {},                                              # required page_id missing
    {"page_id": PAGE_IN_BAJA, "format": 5},          # wrong type
    {"page_id": PAGE_IN_BAJA, "no_such_argument": 1},
])
def test_arguments_that_do_not_fit_the_tool_are_an_mcp_error_without_structured_content(
    bad_arguments,
):
    # Checks: a missing, mistyped or unknown argument is rejected before the
    # tool runs: the result is flagged as an error and has no structured
    # content, as the contract's "Refusal and protocol errors" section says.
    _description, result = call_in_memory("read_page", bad_arguments)

    assert result.is_error is True
    assert result.structured_content is None
