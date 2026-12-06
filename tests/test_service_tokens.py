"""Tests for service_tokens.py: configuring, minting and recognising service tokens.

Background for a reader new to this:
  * A "service token" is a long random secret a program sends to prove which
    client it is (like a password, but generated, never typed by a person).
  * A "hash" (here SHA-256) is a one-way fingerprint of some text. From the
    token you can compute the hash; from the hash you cannot get the token
    back. The server is configured with the hash only, so reading the
    server's configuration does not reveal a usable token.
  * Configuration is one environment variable per token:
        SERVICE_TOKEN_<NAME>=sha256:<hash>:workspaces=<a,b>:tools=<x,y>
"""

import hashlib
import hmac

import pytest

from plane_pages_mcp import service_tokens
from plane_pages_mcp.__main__ import mint_service_token
from plane_pages_mcp.service_tokens import (
    ServiceTokenConfigError,
    ServiceTokenRegistry,
    load_service_tokens,
    parse_service_token,
)
from plane_pages_mcp.tool_policy import READ_ONLY_TOOL_NAMES

A_TOKEN = "ppm_example-token"
A_HASH = hashlib.sha256(A_TOKEN.encode()).hexdigest()


def setting(workspaces="baja", tools="read-only", token_hash=A_HASH) -> str:
    """A well-formed SERVICE_TOKEN_ value, with parts that a test can vary."""
    return f"sha256:{token_hash}:workspaces={workspaces}:tools={tools}"


# --- reading the configuration ------------------------------------------------


def test_setting_is_read_into_name_workspaces_and_tools():
    # Checks: the three things a token carries are read from the variable:
    # its name (from the variable's own name, lowercased), the workspaces it
    # may touch, and the tools it may use.
    token = parse_service_token(
        "SERVICE_TOKEN_BAJABOT", setting(workspaces="baja-sul,staging", tools="read_page,add_comment")
    )

    assert token.name == "bajabot"
    assert token.workspaces == {"baja-sul", "staging"}
    assert token.tools == {"read_page", "add_comment"}


def test_read_only_keyword_means_every_tool_that_only_reads():
    # Checks: writing "read-only" instead of tool names grants exactly the
    # tools marked read-only in tool_policy.py, and none that write.
    token = parse_service_token("SERVICE_TOKEN_BOT", setting(tools="read-only"))

    assert token.tools == READ_ONLY_TOOL_NAMES
    assert "read_page" in token.tools and "update_page" not in token.tools


def test_read_only_keyword_can_be_combined_with_named_tools():
    # Checks: "read-only,add_comment" = all the reading tools plus that one
    # writing tool. This is the likely shape of Bajabot's real token.
    token = parse_service_token("SERVICE_TOKEN_BOT", setting(tools="read-only,add_comment"))

    assert token.tools == READ_ONLY_TOOL_NAMES | {"add_comment"}


def test_any_number_of_tokens_can_be_configured_and_other_variables_are_ignored():
    # Checks: every variable that starts with SERVICE_TOKEN_ becomes a token;
    # unrelated variables are left alone.
    other_hash = hashlib.sha256(b"ppm_another").hexdigest()
    tokens = load_service_tokens({
        "SERVICE_TOKEN_BAJABOT": setting(),
        "SERVICE_TOKEN_VIDEO_PIPELINE": setting(token_hash=other_hash),
        "DATABASE_URL": "postgresql://unrelated",
    })

    assert [token.name for token in tokens] == ["bajabot", "video_pipeline"]


@pytest.mark.parametrize("bad_value, expected_complaint", [
    # The token itself pasted in, instead of its hash: the most likely mistake.
    (A_TOKEN, "must start with 'sha256:<hash>'"),
    ("sha256:tooshort:workspaces=baja:tools=read-only", "64 hexadecimal digits"),
    # No workspaces: there is deliberately no "all workspaces".
    (f"sha256:{A_HASH}:tools=read-only", "workspaces= must list at least one"),
    (f"sha256:{A_HASH}:workspaces=:tools=read-only", "workspaces= must list at least one"),
    # The placeholder that `token new` prints when no workspace was given.
    (f"sha256:{A_HASH}:workspaces=<workspace-slug>:tools=read-only", "is not a workspace slug"),
    (f"sha256:{A_HASH}:workspaces=baja", "tools= must list"),
    # A misspelt tool name.
    (f"sha256:{A_HASH}:workspaces=baja:tools=read_pages", "unknown tool 'read_pages'"),
    (f"sha256:{A_HASH}:workspaces=baja:tools=read-only:extra=1", "expected exactly one"),
])
def test_malformed_setting_stops_the_server_with_a_message_that_says_what_is_wrong(
    bad_value, expected_complaint
):
    # Checks: each kind of mistake raises an error naming the problem.
    # Why: a token that silently got fewer (or no) permissions than intended
    # is hard to notice later. Refusing to start is the safe reaction.
    with pytest.raises(ServiceTokenConfigError, match=expected_complaint):
        parse_service_token("SERVICE_TOKEN_BOT", bad_value)


def test_error_about_a_pasted_token_does_not_repeat_the_token():
    # Checks: when someone pastes the secret token where the hash belongs, the
    # error message does not contain it.
    # Why: error messages end up in logs and terminals; the secret must not.
    with pytest.raises(ServiceTokenConfigError) as error:
        parse_service_token("SERVICE_TOKEN_BOT", A_TOKEN)

    assert A_TOKEN not in str(error.value)


def test_two_names_with_the_same_hash_are_refused():
    # Checks: two variables holding the same hash (one token shared by two
    # clients) is an error.
    # Why: the log could then not say which client made a call.
    with pytest.raises(ServiceTokenConfigError, match="same hash"):
        load_service_tokens({"SERVICE_TOKEN_A": setting(), "SERVICE_TOKEN_B": setting()})


# --- recognising a presented token ------------------------------------------------


def registry_with_one_token() -> ServiceTokenRegistry:
    return ServiceTokenRegistry(load_service_tokens({"SERVICE_TOKEN_BAJABOT": setting()}))


def test_presented_token_is_recognised_by_its_hash():
    # Checks: presenting the token whose hash is configured finds that token.
    assert registry_with_one_token().match(A_TOKEN).name == "bajabot"


@pytest.mark.parametrize("presented", [
    "ppm_some-other-token",
    A_TOKEN + " ",        # nearly right is still wrong
    A_TOKEN.upper(),
    A_HASH,               # the hash from the configuration is not a way in
    "sha256:" + A_HASH,
    "",
])
def test_anything_else_is_not_recognised(presented):
    # Checks: a different token, a near miss, and (importantly) the configured
    # hash itself are all turned away.
    # Why the hash matters: anyone who can read the server's configuration
    # knows the hash. If presenting the hash worked, storing hashes would
    # protect nothing.
    assert registry_with_one_token().match(presented) is None


def test_comparison_uses_the_constant_time_function_for_every_configured_token(monkeypatch):
    # Background: comparing secrets with a normal "==" stops at the first
    # differing character, so the time it takes leaks how much was right.
    # Python's hmac.compare_digest always takes the same time.
    # Checks: matching goes through hmac.compare_digest, once per configured
    # token, even when the first token already matched (no early exit).
    other_hash = hashlib.sha256(b"ppm_another").hexdigest()
    registry = ServiceTokenRegistry(load_service_tokens({
        "SERVICE_TOKEN_A_FIRST": setting(),
        "SERVICE_TOKEN_B_SECOND": setting(token_hash=other_hash),
    }))
    real_compare, comparisons = hmac.compare_digest, []

    def counting_compare(left, right):
        comparisons.append(right)
        return real_compare(left, right)

    monkeypatch.setattr(service_tokens.hmac, "compare_digest", counting_compare)

    assert registry.match(A_TOKEN).name == "a_first"
    assert len(comparisons) == 2


def test_verifier_puts_only_the_token_name_on_the_access_token_never_the_secret():
    # Background: FastMCP asks a "verifier" whether a bearer token is valid and
    # gets back an "access token" object describing the caller.
    # Checks: that object says "service caller, named bajabot" and does not
    # contain the secret anywhere.
    import asyncio

    verifier = service_tokens.ServiceTokenVerifier(registry_with_one_token())

    access_token = asyncio.run(verifier.verify_token(A_TOKEN))

    assert access_token.claims == {"caller_kind": "service", "service_token_name": "bajabot"}
    assert A_TOKEN not in access_token.model_dump_json()
    assert asyncio.run(verifier.verify_token("ppm_wrong")) is None


# --- minting: `plane-pages-mcp token new NAME` ---------------------------------------


def test_token_new_prints_a_token_and_a_configuration_line_that_accepts_it(capsys):
    # `capsys` is pytest's tool for capturing what a command prints.
    # Checks, as a round trip: take the token the command printed, take the
    # configuration line it printed, load that line as the server would, and
    # confirm the server then recognises the token.
    exit_code = mint_service_token("bajabot", "baja-sul", "read-only,add_comment")

    printed = capsys.readouterr().out
    token = next(line.strip() for line in printed.splitlines() if line.strip().startswith("ppm_"))
    variable, _, value = next(
        line.strip() for line in printed.splitlines() if line.strip().startswith("SERVICE_TOKEN_")
    ).partition("=")
    assert exit_code == 0
    assert variable == "SERVICE_TOKEN_BAJABOT"

    registry = ServiceTokenRegistry(load_service_tokens({variable: value}))
    recognised = registry.match(token)
    assert recognised.name == "bajabot"
    assert recognised.workspaces == {"baja-sul"}
    assert "add_comment" in recognised.tools


def test_token_new_prints_the_token_once_and_never_inside_the_configuration_line(capsys):
    # Checks: the secret appears exactly once in the output, and the
    # configuration line contains its hash instead.
    mint_service_token("bajabot", "baja-sul", "read-only")

    printed = capsys.readouterr().out
    token = next(line.strip() for line in printed.splitlines() if line.strip().startswith("ppm_"))
    configuration_line = next(line for line in printed.splitlines() if "SERVICE_TOKEN_" in line)
    assert printed.count(token) == 1
    assert token not in configuration_line
    assert hashlib.sha256(token.encode()).hexdigest() in configuration_line


def test_token_new_gives_a_different_long_token_every_time(capsys):
    # Checks: two runs give two different tokens, each long enough that
    # guessing is hopeless (43 random characters = 256 bits).
    mint_service_token("a", "w", "read-only")
    mint_service_token("a", "w", "read-only")

    tokens = [line.strip() for line in capsys.readouterr().out.splitlines()
              if line.strip().startswith("ppm_")]
    assert len(set(tokens)) == 2
    assert all(len(token) >= len("ppm_") + 43 for token in tokens)


def test_token_new_without_workspaces_prints_a_line_the_server_refuses_until_edited(capsys):
    # Checks: when the operator does not say which workspaces, the printed
    # line carries a placeholder, the output says to replace it, and a server
    # given the unedited line refuses to start.
    # Why: a forgotten placeholder must be a loud error, not a token that
    # quietly works nowhere (or, worse, somewhere unintended).
    mint_service_token("bajabot", "<workspace-slug>", "read-only")

    printed = capsys.readouterr().out
    variable, _, value = next(
        line.strip() for line in printed.splitlines() if line.strip().startswith("SERVICE_TOKEN_")
    ).partition("=")
    assert "Replace <workspace-slug>" in printed
    with pytest.raises(ServiceTokenConfigError, match="is not a workspace slug"):
        parse_service_token(variable, value)


def test_token_new_with_a_misspelt_tool_fails_and_prints_no_token(capsys):
    # Checks: a typo in --tools is reported straight away, with exit code 2
    # (the usual "you called this wrongly" code), and no token is printed.
    exit_code = mint_service_token("bajabot", "baja-sul", "read_pagez")

    captured = capsys.readouterr()
    assert exit_code == 2
    assert "unknown tool 'read_pagez'" in captured.err
    assert "ppm_" not in captured.out


def test_token_new_works_on_a_machine_with_no_server_configuration(monkeypatch, capsys):
    # Checks: running the real command line `plane-pages-mcp token new bajabot`
    # with none of the server's settings present still works.
    # Why: tokens are minted on the operator's laptop, not inside the server.
    from plane_pages_mcp.__main__ import main

    for name in ["DATABASE_URL", "PLANE_BASE_URL", "PLANE_API_KEY", "MCP_TRANSPORT"]:
        monkeypatch.delenv(name, raising=False)

    with pytest.raises(SystemExit) as exit_info:
        main(["token", "new", "bajabot", "--workspaces", "baja-sul"])

    assert exit_info.value.code == 0
    assert "SERVICE_TOKEN_BAJABOT=sha256:" in capsys.readouterr().out
