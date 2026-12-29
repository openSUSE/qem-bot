# Copyright SUSE LLC
# SPDX-License-Identifier: MIT
"""Test configuration."""

import ast
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import ValidationError

import openqabot.config as cfg
from openqabot.config import Settings, get_default_obs_url


def _keyword_str_values(tree: ast.AST, arg: str) -> set[str]:
    return {
        node.value.value
        for node in ast.walk(tree)
        if isinstance(node, ast.keyword)
        and node.arg == arg
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    }


def test_download_maintenance_override() -> None:
    """Test that download_maintenance_base_url overrides the default."""
    settings = Settings(DOWNLOAD_MAINTENANCE_BASE_URL="http://custom.url")
    assert settings.download_maintenance == "http://custom.url"


def test_git_review_bot_user_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test the default value for git_review_bot_user."""
    monkeypatch.delenv("GIT_REVIEW_BOT", raising=False)
    settings = Settings(OBS_GROUP="mygroup")
    assert settings.git_review_bot_user == "mygroup-review"


def test_git_review_bot_user_override() -> None:
    """Test that GIT_REVIEW_BOT overrides the default."""
    settings = Settings(GIT_REVIEW_BOT="mybot")
    assert settings.git_review_bot_user == "mybot"


def test_git_review_bot_user_empty() -> None:
    """Test that explicit empty GIT_REVIEW_BOT disables the bot user."""
    settings = Settings(GIT_REVIEW_BOT="")
    assert not settings.git_review_bot_user


def test_get_default_obs_url_from_osc() -> None:
    """Test that get_default_obs_url derives the URL from osc.conf."""
    with patch("osc.conf.get_config"), patch("osc.conf.config", {"apiurl": "https://api.example.com"}):
        assert get_default_obs_url() == "https://api.example.com"


def test_get_default_obs_url_no_apiurl() -> None:
    """Test that get_default_obs_url falls back to default if apiurl is missing in osc.conf."""
    with patch("osc.conf.get_config"), patch("osc.conf.config", {}):
        assert get_default_obs_url() == "https://api.suse.de"


def test_get_default_obs_url_fallback() -> None:
    """Test that get_default_obs_url falls back to default if osc.conf fails."""
    with patch("osc.conf.get_config", side_effect=Exception("osc not configured")):
        assert get_default_obs_url() == "https://api.suse.de"


def test_cli_envvars_covered_by_settings() -> None:
    """Every envvar= in args.py must have a matching alias= in config.py Settings."""
    cli_envvars = _keyword_str_values(ast.parse(Path("openqabot/args.py").read_text(encoding="utf-8")), "envvar")
    config_aliases = _keyword_str_values(ast.parse(Path("openqabot/config.py").read_text(encoding="utf-8")), "alias")
    missing = cli_envvars - config_aliases
    assert not missing, f"envvars in args.py missing from config.py Settings: {missing}"


def test_max_workers_must_be_positive() -> None:
    """A zero or negative worker count fails at configuration, not inside a thread pool."""
    with pytest.raises(ValidationError):
        Settings(QEM_BOT_MAX_WORKERS="0")


def test_obs_web_url_property(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test the obs_web_url property."""
    monkeypatch.delenv("OBS_URL", raising=False)
    settings = Settings(OBS_URL="https://api.suse.de")
    assert settings.obs_web_url == "https://build.suse.de"

    settings = Settings(OBS_URL="https://api.opensuse.org")
    assert settings.obs_web_url == "https://build.opensuse.org"

    settings = Settings(OBS_URL="https://some.api.server.com")
    assert settings.obs_web_url == "https://some.build.server.com"


def test_obs_products_set() -> None:
    """Test the obs_products_set property."""
    settings = Settings(OBS_PRODUCTS="p1,p2,p3")
    assert settings.obs_products_set == {"p1", "p2", "p3"}


def test_dashboard_token_dict() -> None:
    """Test the dashboard_token_dict property."""
    settings = Settings(QEM_BOT_TOKEN="mytoken")
    assert settings.dashboard_token_dict == {"Authorization": "Token mytoken"}


def test_insecure_setting() -> None:
    """Test the insecure setting."""
    settings = Settings(QEM_BOT_INSECURE=True)
    assert settings.insecure is True

    settings = Settings(QEM_BOT_INSECURE=False)
    assert settings.insecure is False


def test_load_config_yml_applies_aliases_and_names(tmp_path: Path) -> None:
    """config.yml overrides settings via aliases and field names with type coercion."""
    (tmp_path / "config.yml").write_text(
        "openqa_instance: https://custom.openqa\nOBS_URL: https://custom.obs\nQEM_BOT_RETRY: '5'\nUNKNOWN: x\n"
    )
    settings = Settings()
    settings.load_config_yml(tmp_path)
    assert settings.openqa_instance == "https://custom.openqa"
    assert settings.obs_url == "https://custom.obs"
    assert settings.retry == 5


def test_channel_kinds_default_to_the_deployed_prefixes() -> None:
    """An unchanged configuration keeps today's channel string prefixes."""
    assert Settings().channel_kinds == {
        "SLFO": ("SUSE:SLFO", "SLFO"),
        "OPENSUSE": ("openSUSE",),
    }


def test_channel_kinds_accept_a_single_prefix_per_family() -> None:
    """A family configured with one prefix instead of a list is normalized to a tuple."""
    settings = Settings(CHANNEL_KINDS={"SLFO": "SUSE:SLFO"})

    assert settings.channel_kinds == {"SLFO": ("SUSE:SLFO",)}


def test_load_config_yml_applies_channel_kinds(tmp_path: Path) -> None:
    """config.yml overrides the channel family prefixes."""
    (tmp_path / "config.yml").write_text("channel_kinds:\n  SLFO:\n    - SUSE:SLFO2\n")
    settings = Settings()
    settings.load_config_yml(tmp_path)
    assert settings.channel_kinds == {"SLFO": ("SUSE:SLFO2",)}


def test_load_config_yml_missing_file_is_noop(tmp_path: Path) -> None:
    """A missing config.yml leaves defaults untouched."""
    settings = Settings()
    settings.load_config_yml(tmp_path)
    assert settings.retry == Settings().retry


@pytest.mark.parametrize(
    ("content", "reason"),
    [("- a\n- b\n", "non-dict"), ("bad: [unclosed", "invalid syntax")],
)
def test_load_config_yml_malformed_is_ignored(tmp_path: Path, content: str, reason: str) -> None:
    """Malformed config.yml is logged and ignored, keeping defaults."""
    (tmp_path / "config.yml").write_text(content)
    settings = Settings()
    settings.load_config_yml(tmp_path)
    assert settings.retry == Settings().retry, reason


def test_module_getattr_constants() -> None:
    """Test legacy and module-level constants mapped through __getattr__."""
    assert cfg.GITEA_PROJECT == "products/SLFO,products/SLFO_Kernel"
    assert cfg.AMQP_URL == "amqps://suse:suse@rabbit.suse.de"
    assert cfg.AGGREGATE_PRIORITY_OFFSET == 320
    assert cfg.AGGREGATE_PRIORITY_SCALE == 5
    assert cfg.PI_PRIORITY_OFFSET == 420
    assert cfg.PI_PRIORITY_SCALE == 5
    with pytest.raises(AttributeError, match="has no attribute non_existent_attr"):
        _ = cfg.non_existent_attr
