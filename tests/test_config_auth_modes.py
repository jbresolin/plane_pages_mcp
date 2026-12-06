"""Which sign-in modes the server starts with, depending on its settings.

The http server can let callers in two ways:
  * "github-oauth": people sign in with GitHub;
  * "service-tokens": programs send a configured secret token.
It must start with the first only, the second only, or both, and it must
refuse to start when a mode is half-configured.

`load_config` (two_workspace_plane.py) builds the configuration from exactly
the settings given, with everything else removed from the environment.
"""

import pytest

from plane_pages_mcp import verify as verify_module
from plane_pages_mcp.config import ConfigError
from plane_pages_mcp.server import _capability_line

from two_workspace_plane import GITHUB_OAUTH_SETTINGS, load_config, service_token_setting

A_TOKEN_SETTING = {
    "SERVICE_TOKEN_BAJABOT": service_token_setting("ppm_x", workspaces="baja", tools="read-only"),
}


def test_only_github_settings_gives_github_oauth_mode_alone(monkeypatch):
    # Checks: the configuration every existing deployment has keeps meaning
    # what it meant: GitHub sign-in, and nothing else.
    cfg = load_config(monkeypatch, dict(GITHUB_OAUTH_SETTINGS))

    assert cfg.auth_modes == ("github-oauth",)
    assert cfg.service_tokens == ()


def test_only_a_service_token_gives_service_token_mode_alone(monkeypatch):
    # Checks: one SERVICE_TOKEN_ setting and no GitHub or Redis setting at all
    # is a valid configuration.
    cfg = load_config(monkeypatch, dict(A_TOKEN_SETTING))

    assert cfg.auth_modes == ("service-tokens",)
    assert cfg.github_auth_enabled is False


def test_tokens_only_mode_does_not_mind_redis_or_public_url_being_set(monkeypatch):
    # Background: REDIS_URL is also used for something unrelated to sign-in
    # (checking whether a page is open in the editor), so the second
    # deployment will have it set.
    # Checks: REDIS_URL and PUBLIC_BASE_URL on their own do not switch GitHub
    # sign-in on, and do not make the server demand the GitHub settings.
    cfg = load_config(monkeypatch, {
        **A_TOKEN_SETTING,
        "REDIS_URL": "redis://plane-redis:6379/1",
        "PUBLIC_BASE_URL": "https://planemcp.example.com",
    })

    assert cfg.auth_modes == ("service-tokens",)


def test_github_settings_plus_a_service_token_gives_both_modes(monkeypatch):
    cfg = load_config(monkeypatch, {**GITHUB_OAUTH_SETTINGS, **A_TOKEN_SETTING})

    assert cfg.auth_modes == ("github-oauth", "service-tokens")


def test_http_server_with_neither_mode_configured_refuses_to_start(monkeypatch):
    # Checks: no GitHub settings and no token is an error, as it always was.
    # Why: an http server with no way to tell who is calling would be open to
    # the whole internet.
    with pytest.raises(ConfigError, match="missing required configuration"):
        load_config(monkeypatch, {})


@pytest.mark.parametrize("the_one_setting_present", [
    "GITHUB_CLIENT_ID", "GITHUB_CLIENT_SECRET", "ALLOWED_GITHUB_LOGINS",
    "JWT_SIGNING_KEY", "STORAGE_ENCRYPTION_KEY",
])
def test_half_configured_github_sign_in_refuses_to_start_even_with_a_valid_token(
    monkeypatch, the_one_setting_present
):
    # Checks: a service token plus just ONE of the GitHub settings is an
    # error that names the missing ones.
    # Why: one GitHub setting means the operator wanted GitHub sign-in. If
    # the server quietly started with tokens only, people would be locked out
    # and nobody would be told why.
    settings = {
        **A_TOKEN_SETTING,
        the_one_setting_present: GITHUB_OAUTH_SETTINGS[the_one_setting_present],
    }

    with pytest.raises(ConfigError, match="missing required configuration"):
        load_config(monkeypatch, settings)


def test_malformed_service_token_setting_refuses_to_start(monkeypatch):
    # Checks: a broken SERVICE_TOKEN_ value stops the server (here: the secret
    # pasted where its hash belongs), and the error does not repeat the value.
    with pytest.raises(ConfigError) as error:
        load_config(monkeypatch, {"SERVICE_TOKEN_BAJABOT": "ppm_the-secret-itself"})

    assert "SERVICE_TOKEN_BAJABOT" in str(error.value)
    assert "ppm_the-secret-itself" not in str(error.value)


def test_stdio_transport_has_no_auth_mode_whatever_is_configured(monkeypatch):
    # Background: "stdio" is the on-the-same-machine way of running the
    # server; it has no network and therefore no sign-in.
    cfg = load_config(monkeypatch, {**A_TOKEN_SETTING, "MCP_TRANSPORT": "stdio"})

    assert cfg.auth_modes == ()


# --- what the operator is shown -----------------------------------------------------


def test_startup_log_line_names_the_active_modes_and_token_names_but_no_hash(monkeypatch):
    # Checks: the one-line summary logged at start says which modes are on
    # and which tokens exist (by name). It does not print the hash.
    cfg = load_config(monkeypatch, {**GITHUB_OAUTH_SETTINGS, **A_TOKEN_SETTING})

    line = _capability_line(cfg)

    assert "github-oauth (1 allowed logins) + service-tokens (bajabot)" in line
    assert cfg.service_tokens[0].token_hash not in line


def test_verify_reports_service_tokens_only_and_skips_the_github_checks(monkeypatch, capsys):
    # Background: `plane-pages-mcp verify` is the health check an operator
    # runs after deploying. `capsys` captures what it prints.
    # Checks: in tokens-only mode it reports that mode, lists the token with
    # its workspaces, says GitHub is off, and does not fail for the missing
    # GitHub settings.
    cfg = load_config(monkeypatch, dict(A_TOKEN_SETTING))
    report = verify_module._Report()

    verify_module._verify_auth(cfg, report)

    printed = capsys.readouterr().out
    assert "active auth modes — service-tokens" in printed
    assert "token 'bajabot' — workspaces ['baja']" in printed
    assert "github oauth — not configured" in printed
    assert cfg.service_tokens[0].token_hash not in printed
    assert report.ok


def test_verify_reports_both_modes_when_both_are_configured(monkeypatch, capsys):
    # Checks: with both configured, the first line names both. (The GitHub
    # checks that follow try to reach the public URL and Redis; they are
    # replaced by a do-nothing stand-in here, because this test is only about
    # the report of which modes are active.)
    cfg = load_config(monkeypatch, {**GITHUB_OAUTH_SETTINGS, **A_TOKEN_SETTING})
    monkeypatch.setattr(verify_module, "_verify_github_oauth", lambda cfg, report: None)

    verify_module._verify_auth(cfg, verify_module._Report())

    assert "active auth modes — github-oauth + service-tokens" in capsys.readouterr().out
