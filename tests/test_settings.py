import re
from pathlib import Path

import pytest

from tally.settings import Settings, SettingsError

REPO = Path(__file__).parent.parent


class Recorder(dict):
    """An empty environment that remembers what was looked up."""

    def get(self, name, default=None):
        self[name] = None
        return default


def test_every_setting_is_documented_and_installed():
    env = Recorder()
    Settings.from_env(env)
    names = list(env)
    readme = re.findall(r"^\| `([A-Z_]+)` \|", (REPO / "README.md").read_text(), re.M)
    head = (REPO / "installer/setup-head.sh").read_text()
    table = head.partition("<<'TABLE'\n")[2].partition("\nTABLE\n")[0].splitlines()
    assert sorted(readme) == sorted(names)
    assert [line.split("|")[0] for line in table] == names
    # A conf.d file as installed means the same as no settings at all.
    installed = {name: default for name, default, _ in (line.split("|") for line in table)}
    assert Settings.from_env(installed) == Settings.from_env({})


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("PORT", "http"),
        ("PORT", "0"),
        ("CREDIT_USD", "-1"),
        ("CREDIT_USD", "NaN"),
        ("CREDIT_USD", "lots"),
        ("CYCLE_DAY", "32"),
        ("TZ", "Mars/Olympus"),
        ("TZ", "../etc/passwd"),
        ("ANTHROPIC_BASE_URL", "http://api.example.com"),
        ("ANTHROPIC_BASE_URL", "ftp://localhost"),
        ("APP_ALIASES", "cookbooks-ask"),
        ("APP_BUDGETS", "cookbooks"),
        ("ALLOWED_EMAILS", ","),
        ("LAN_CIDRS", "10.0.0.1/8"),
        ("CF_TEAM_DOMAIN", "https://team.example.com"),
    ],
)
def test_bad_values(name, value):
    with pytest.raises(SettingsError, match=name):
        Settings.from_env({name: value})


@pytest.mark.parametrize("name", ["ANTHROPIC_ADMIN_KEY", "API_TOKEN", "MCP_TOKEN"])
def test_malformed_secret_is_not_repeated(name):
    with pytest.raises(SettingsError) as caught:
        Settings.from_env({name: "made-up\nsecret"})
    assert "made-up" not in str(caught.value)


def test_lists_and_aliases():
    settings = Settings.from_env(
        {"APP_ALIASES": "My Key=my app, a=b=c ,", "LAN_HOSTS": "Tally.example.com, other"}
    )
    assert settings.app_aliases == {"My Key": "my app", "a=b": "c"}
    assert settings.lan_hosts == {"tally.example.com", "other"}


def test_mcp_tokens_are_a_list_and_never_shown():
    settings = Settings.from_env({"MCP_TOKEN": " made-up-one,, made-up-two ,"})
    assert settings.mcp_tokens == ("made-up-one", "made-up-two")
    assert "made-up" not in repr(settings)
    assert Settings.from_env({"MCP_TOKEN": " , "}).mcp_tokens == ()
    with pytest.raises(SettingsError) as caught:
        Settings.from_env({"MCP_TOKEN": "made-up-one,made up two"})
    assert "made" not in str(caught.value)
