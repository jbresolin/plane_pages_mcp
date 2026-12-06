"""Keep docs/tool-contract.md honest about the tools' signatures.

Bajabot (and any other client) pins a version of docs/tool-contract.md. If a
tool's arguments change and that version number stays the same, the client
breaks without warning. This script, and the tests built on it
(tests/test_tool_contract.py), make that impossible to do by accident:

  * docs/tool-contract.lock.json records every tool's signature together
    with the contract version they belong to;
  * the tests fail when the code's signatures differ from the lock;
  * the only way to update the lock is this script, and it refuses while the
    document's version is unchanged.

After changing, adding or removing a tool:

    1. describe the change in docs/tool-contract.md, raise its
       "Contract version", and add a change-log entry;
    2. python scripts/tool_contract_lock.py --write
"""

from __future__ import annotations

import asyncio
import inspect
import json
import pathlib
import re
import sys
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parent.parent
CONTRACT_DOC = ROOT / "docs" / "tool-contract.md"
CONTRACT_LOCK = ROOT / "docs" / "tool-contract.lock.json"

_VERSION_LINE = re.compile(r"^\*\*Contract version:\*\*\s*(\d+\.\d+\.\d+)\s*$", re.MULTILINE)


def current_signatures() -> dict[str, str]:
    """Every tool the server can register, as ``name -> "(arguments) -> result"``."""
    from plane_pages_mcp.server import build_mcp

    # build_mcp only asks "is there a database / a REST client?" to decide
    # which tools to register. Nothing is called, so empty stand-ins are enough.
    state = SimpleNamespace(db=object(), rest=object(), live=None, presence=None, cfg=None)
    tools = asyncio.run(build_mcp(state).list_tools())
    return {tool.name: render_signature(tool.fn) for tool in sorted(tools, key=lambda t: t.name)}


def render_signature(function) -> str:
    """``(workspace: str | None = None, limit: int = 50) -> dict`` for a tool function."""
    signature = inspect.signature(function)
    rendered = []
    for parameter in signature.parameters.values():
        text = f"{parameter.name}: {parameter.annotation}"
        if parameter.default is not inspect.Parameter.empty:
            text += f" = {parameter.default!r}"
        rendered.append(text)
    return f"({', '.join(rendered)}) -> {signature.return_annotation}"


def read_contract_version(document_text: str) -> str:
    """The version from the document's ``**Contract version:** X.Y.Z`` line."""
    match = _VERSION_LINE.search(document_text)
    if not match:
        raise ValueError("docs/tool-contract.md has no '**Contract version:** X.Y.Z' line")
    return match.group(1)


def problems(signatures: dict[str, str], document_version: str, lock: dict) -> list[str]:
    """What is inconsistent between the code, the document and the lock (empty = fine)."""
    found = []
    locked = lock["signatures"]
    for name in sorted(set(signatures) | set(locked)):
        if name not in locked:
            found.append(f"new tool {name}{signatures[name]}")
        elif name not in signatures:
            found.append(f"removed tool {name}")
        elif signatures[name] != locked[name]:
            found.append(f"changed tool {name}: {locked[name]}  ->  {signatures[name]}")
    if found:
        found.append(
            "tool signatures differ from docs/tool-contract.lock.json. Update "
            "docs/tool-contract.md (describe the change, raise 'Contract version', add a "
            "change-log entry), then run: python scripts/tool_contract_lock.py --write"
        )
    if document_version != lock["contract_version"]:
        found.append(
            f"docs/tool-contract.md says version {document_version} but the lock was written "
            f"for {lock['contract_version']}; run: python scripts/tool_contract_lock.py --write"
        )
    return found


def new_lock(signatures: dict[str, str], document_version: str, old_lock: dict | None) -> dict:
    """The lock to write. Refuses a signature change that kept the old version."""
    if (
        old_lock is not None
        and signatures != old_lock["signatures"]
        and document_version == old_lock["contract_version"]
    ):
        raise ValueError(
            "tool signatures changed but docs/tool-contract.md still says version "
            f"{document_version}. Raise the version (and add a change-log entry) first."
        )
    return {"contract_version": document_version, "signatures": signatures}


def main(argv: list[str]) -> int:
    signatures = current_signatures()
    document_version = read_contract_version(CONTRACT_DOC.read_text())
    old_lock = json.loads(CONTRACT_LOCK.read_text()) if CONTRACT_LOCK.exists() else None

    if "--write" in argv:
        try:
            lock = new_lock(signatures, document_version, old_lock)
        except ValueError as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 1
        CONTRACT_LOCK.write_text(json.dumps(lock, indent=2, sort_keys=True) + "\n")
        print(f"wrote {CONTRACT_LOCK.relative_to(ROOT)} for contract version {document_version}")
        return 0

    if old_lock is None:
        print("no lock file yet; run with --write", file=sys.stderr)
        return 1
    found = problems(signatures, document_version, old_lock)
    for line in found:
        print(line, file=sys.stderr)
    if not found:
        print(f"tool contract {document_version}: code, document and lock agree")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
