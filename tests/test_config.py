import pytest

from clashhero.config import Config, ConfigError, parse_tokens

ENV_KEYS = (
    "DISCORD_TOKEN",
    "COC_EMAIL",
    "COC_PASSWORD",
    "COC_API_TOKENS",
    "COC_API_TOKEN",
    "DEV_GUILD_ID",
    "COC_KEY_COUNT",
    "API_CONCURRENCY",
    "QUIET_WARN_SECONDS",
    "CWL_ARCHIVE_URL",
)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    monkeypatch.setattr("clashhero.config.load_dotenv", lambda: None)
    for key in ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("DISCORD_TOKEN", "discord")


def test_parse_tokens():
    assert parse_tokens(" a, b  c,,") == ("a", "b", "c")
    assert parse_tokens("") == ()


def test_tokens_take_priority(monkeypatch):
    monkeypatch.setenv("COC_API_TOKENS", "t1,t2")
    monkeypatch.setenv("COC_EMAIL", "me@example.com")
    monkeypatch.setenv("COC_PASSWORD", "pw")
    cfg = Config.from_env()
    assert cfg.uses_api_tokens and cfg.coc_api_tokens == ("t1", "t2")


def test_email_password_mode(monkeypatch):
    monkeypatch.setenv("COC_EMAIL", "me@example.com")
    monkeypatch.setenv("COC_PASSWORD", "pw")
    cfg = Config.from_env()
    assert not cfg.uses_api_tokens and cfg.coc_email == "me@example.com"


def test_missing_clash_credentials():
    with pytest.raises(ConfigError, match="COC_API_TOKENS"):
        Config.from_env()


def test_missing_credentials_recommend_the_developer_login_as_the_guide_does():
    """A key of your own stops working when your internet address changes (docs/self-hosting.md)."""
    with pytest.raises(ConfigError, match=r"COC_EMAIL and COC_PASSWORD .*recommended.* COC_API_TOKENS"):
        Config.from_env()


def test_email_without_password_is_rejected(monkeypatch):
    monkeypatch.setenv("COC_EMAIL", "me@example.com")
    with pytest.raises(ConfigError):
        Config.from_env()


async def test_bot_never_pings_everyone():
    from pathlib import Path

    import discord
    from discord.ext import commands

    from clashhero.bot import ClashHeroBot

    cfg = Config("t", "e", "p", "k", Path(":memory:"), None, 60, 60, 120, 600, "INFO", coc_key_count=3)
    bot = ClashHeroBot(cfg)
    merged = bot.allowed_mentions.merge(discord.AllowedMentions(users=True)).to_dict()
    assert "everyone" not in merged["parse"]
    assert isinstance(bot, commands.AutoShardedBot)
    assert bot.coc.correct_key_count == 3  # coc.py's name for the clamped key count


def login(monkeypatch):
    monkeypatch.setenv("COC_EMAIL", "me@example.com")
    monkeypatch.setenv("COC_PASSWORD", "pw")


def test_growth_settings_default_to_todays_behaviour(monkeypatch):
    login(monkeypatch)
    cfg = Config.from_env()
    assert (cfg.coc_key_count, cfg.key_count, cfg.api_concurrency, cfg.quiet_warn_seconds) == (1, 1, 10, 600)


def test_requests_in_flight_follow_the_key_count(monkeypatch):
    login(monkeypatch)
    monkeypatch.setenv("COC_KEY_COUNT", "4")
    assert (Config.from_env().key_count, Config.from_env().api_concurrency) == (4, 40)
    monkeypatch.setenv("COC_KEY_COUNT", "10")
    assert Config.from_env().api_concurrency == 100
    monkeypatch.setenv("API_CONCURRENCY", "25")
    assert Config.from_env().api_concurrency == 25
    monkeypatch.delenv("API_CONCURRENCY")
    monkeypatch.setenv("COC_API_TOKENS", "t1,t2,t3")  # tokens decide the key count
    assert (Config.from_env().key_count, Config.from_env().api_concurrency) == (3, 30)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("COC_KEY_COUNT", "0"),
        ("COC_KEY_COUNT", "11"),
        ("COC_KEY_COUNT", "abc"),
        ("API_CONCURRENCY", "0"),
        ("API_CONCURRENCY", "101"),
        ("QUIET_WARN_SECONDS", "59"),
    ],
)
def test_growth_settings_out_of_range_are_rejected(monkeypatch, name, value):
    login(monkeypatch)
    monkeypatch.setenv(name, value)
    with pytest.raises(ConfigError, match=name):
        Config.from_env()


def test_the_cwl_archive_can_be_turned_off(monkeypatch):
    login(monkeypatch)
    assert Config.from_env().cwl_archive_url == "https://api.clashk.ing"
    monkeypatch.setenv("CWL_ARCHIVE_URL", "")
    assert Config.from_env().cwl_archive_url == ""
