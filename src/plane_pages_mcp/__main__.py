"""CLI: `plane-pages-mcp serve` (default), `verify`, and `token new NAME`."""

from __future__ import annotations

import argparse
import sys

from . import service_tokens
from .config import Config, ConfigError

# Printed in the configuration line when --workspaces is not given. The
# angle brackets make the server refuse to start until it is replaced.
_WORKSPACE_PLACEHOLDER = "<workspace-slug>"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="plane-pages-mcp")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("serve", help="run the MCP server (default)")
    sub.add_parser("verify", help="Phase 0 runtime checks against DB + live service")

    token = sub.add_parser("token", help="manage service tokens for machine clients")
    token_sub = token.add_subparsers(dest="token_command", required=True)
    new = token_sub.add_parser(
        "new",
        help="mint a service token: prints it once, plus the configuration line with its hash",
    )
    new.add_argument("name", help="who the token is for, e.g. bajabot (letters, digits, _)")
    new.add_argument(
        "--workspaces", default=_WORKSPACE_PLACEHOLDER,
        help="comma-separated workspace slugs the token may touch (default: a placeholder "
             "you must replace)",
    )
    new.add_argument(
        "--tools", default=service_tokens.READ_ONLY_KEYWORD,
        help="comma-separated tool names, and/or 'read-only' for every read-only tool "
             "(default: read-only)",
    )
    return parser


def mint_service_token(name: str, workspaces: str, tools: str) -> int:
    """Print a new token and its configuration line. Needs no server configuration."""
    workspace_list = [part.strip() for part in workspaces.split(",") if part.strip()]
    tool_list = [part.strip() for part in tools.split(",") if part.strip()]
    token = service_tokens.generate_token()
    try:
        line = service_tokens.configuration_line(name, token, workspace_list, tool_list)
        if _WORKSPACE_PLACEHOLDER not in workspace_list:
            # Parse our own line so a typo in --tools or --workspaces is
            # reported now, not when the server next starts.
            variable, _, value = line.partition("=")
            service_tokens.parse_service_token(variable, value)
    except service_tokens.ServiceTokenConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    print("Service token (shown only this once; store it in the client's secrets):")
    print(f"  {token}")
    print()
    print("Configuration line for this server's environment (holds only the hash):")
    print(f"  {line}")
    if _WORKSPACE_PLACEHOLDER in workspace_list:
        print()
        print(f"Replace {_WORKSPACE_PLACEHOLDER} with the workspace slug(s) the token may "
              "touch; the server refuses to start until you do.")
    return 0


def main(argv: list[str] | None = None) -> None:
    args = _build_parser().parse_args(argv)

    if args.command == "token":
        # Handled before Config.from_env(): minting must work on a machine
        # that has none of the server's configuration.
        sys.exit(mint_service_token(args.name, args.workspaces, args.tools))

    try:
        cfg = Config.from_env()
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        sys.exit(2)

    if args.command == "verify":
        from . import verify

        verify.main(cfg)
    else:
        from . import server

        server.run(cfg)


if __name__ == "__main__":
    main()
