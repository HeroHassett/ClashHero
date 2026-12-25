"""Automatic nicknames: formats that leave nothing behind when something is missing, and answers that say
who gets a new nickname and when."""

import re

import discord
import pytest
from discord import app_commands
from test_autorole_counts import OTHER, world
from test_autoroles import CLAN, LEADER, RoleCommands, Server

from clashhero.repos import autoroles as repo
from clashhero.utils.resolve import ResolveError

# ------------------------------------------------------------------ the format


def nick(fmt, **given):
    """The nickname of a Co-Leader of Alpha, a clan without an alias."""
    known = {
        "name": "Alice",
        "th": 18,
        "role": "coLeader",
        "alias": None,
        "clan": "Alpha",
        "discord": "Robin",
    }
    return repo.format_nickname(fmt, **known | given)


@pytest.mark.parametrize(
    ("fmt", "with_alias", "without"),
    [
        ("{NAME} | {ALIAS}", "Alice | AH", "Alice"),
        ("{ALIAS} | {NAME}", "AH | Alice", "Alice"),
        ("{NAME} | {ALIAS} | TH{TH}", "Alice | AH | TH18", "Alice | TH18"),
        ("{ALIAS} - {NAME} - TH{TH}", "AH - Alice - TH18", "Alice - TH18"),
        ("{NAME} / {ALIAS} / {ROLE}", "Alice / AH / Co-Lead", "Alice / Co-Lead"),
        ("{NAME}|{ALIAS}|{TH}", "Alice|AH|18", "Alice|18"),
        ("{NAME}, {ALIAS}", "Alice, AH", "Alice"),
        ("{ALIAS}: {NAME}", "AH: Alice", "Alice"),
        ("{NAME} ~ {ALIAS}", "Alice ~ AH", "Alice"),
        ("{NAME} ★ {ALIAS} ★ {TH}", "Alice ★ AH ★ 18", "Alice ★ 18"),
        ("{ALIAS} » {NAME}", "AH » Alice", "Alice"),
        # brackets
        ("[{ALIAS}] {NAME}", "[AH] Alice", "Alice"),
        ("({ALIAS}) {NAME}", "(AH) Alice", "Alice"),
        ("<{ALIAS}> {NAME}", "<AH> Alice", "Alice"),
        ("「{ALIAS}」{NAME}", "「AH」Alice", "Alice"),
        ("{NAME} |{ALIAS}|", "Alice |AH|", "Alice"),
        ("{NAME} [{ALIAS}] TH{TH}", "Alice [AH] TH18", "Alice TH18"),
        ("{NAME} | [{ALIAS}]", "Alice | [AH]", "Alice"),
        ("{NAME} ({ALIAS}, TH{TH})", "Alice (AH, TH18)", "Alice (TH18)"),
        ("{NAME} (TH{TH}, {ALIAS})", "Alice (TH18, AH)", "Alice (TH18)"),
        ("{NAME} ({ALIAS} TH{TH})", "Alice (AH TH18)", "Alice (TH18)"),
        # what else stands in the same piece keeps the bar
        ("{NAME} | {ALIAS} {ROLE}", "Alice | AH Co-Lead", "Alice | Co-Lead"),
        ("[{CLAN}] {ALIAS} | {NAME}", "[Alpha] AH | Alice", "[Alpha] | Alice"),
        # words and signs that belong to it
        ("{NAME} | Clan {ALIAS}", "Alice | Clan AH", "Alice"),
        ("{NAME} of {ALIAS}", "Alice of AH", "Alice"),
        ("{NAME} #{ALIAS}", "Alice #AH", "Alice"),
        ("★{ALIAS}★ {NAME}", "★AH★ Alice", "Alice"),
    ],
)
def test_a_clan_without_an_alias_leaves_nothing_behind(fmt, with_alias, without):
    assert nick(fmt, alias="AH") == with_alias
    assert nick(fmt) == without


def test_text_that_belongs_to_no_variable_stays():
    assert nick("{NAME} | Family | {ALIAS}") == "Alice | Family"
    assert nick("{NAME} | Family [{ALIAS}]") == "Alice | Family"
    assert nick("| {NAME} | {ALIAS} |") == "| Alice |"


@pytest.mark.parametrize(
    ("fmt", "expected"),
    [("{NAME} | TH{TH}", "Alice"), ("{NAME} TH {TH}", "Alice"), ("🏠{TH} {NAME}", "Alice"), ("{TH}", "")],
)
def test_a_town_hall_the_bot_doesnt_know_isnt_a_zero(fmt, expected):
    assert nick(fmt, th=0) == expected


@pytest.mark.parametrize(
    "name", ["||hush||", "-KING-", "- | -", "|", "[GEM] Tara", "{TH}", "a (b", r"\1", "~"]
)
def test_a_players_own_name_stays_whole(name):
    assert nick("{NAME}", name=name) == name
    assert nick("{NAME} | {ALIAS}", name=name) == name
    assert nick("{NAME} | {CLAN}", name=name) == f"{name} | Alpha"
    assert nick("[{ALIAS}] {NAME} TH{TH}", name=name, th=0) == name


@pytest.mark.parametrize(
    "fmt", ["{NAME} | {TH}", "{name} | {th}", "{Player_Name} | {Town_Hall}", "{ NAME } | { th }"]
)
def test_variables_in_any_letter_case(fmt):
    assert repo.validate_format(fmt, family=True) is None
    assert nick(fmt) == "Alice | 18"


@pytest.mark.parametrize(
    "fmt", ["{NAME} {FOO}", "{NAME} {foo}", "{NAME} {TH1}", "{NAME} {}", "{NAME} {TOWN HALL}"]
)
def test_a_variable_that_doesnt_exist_is_named_as_it_was_typed(fmt):
    assert repo.validate_format(fmt, family=True) == f"Unknown variable(s): {fmt.removeprefix('{NAME} ')}"


@pytest.mark.parametrize("fmt", ["{NAME} | {TH", "{NAME} | TH}", "{NAME} {{TH}"])
def test_a_variable_with_half_its_brackets_is_refused(fmt):
    assert repo.validate_format(fmt, family=True) == "A variable needs both brackets, for example {NAME}."


def test_curly_brackets_around_a_variable_are_fine():
    assert repo.validate_format("{{ALIAS}} {NAME}", family=True) is None
    assert nick("{{ALIAS}} {NAME}", alias="AH") == "{AH} Alice"
    assert nick("{{ALIAS}} {NAME}") == "Alice"


def test_clan_variables_in_any_letter_case_are_only_for_the_clans():
    assert "Non-family" in repo.validate_format("{NAME} {clan}", family=False)
    assert "include" in repo.validate_format("{th}", family=True)


LONG = {"name": "MightyAlice", "clan": "ThunderMountain"}  # 11 and 15 characters


@pytest.mark.parametrize(
    ("fmt", "expected"),
    [
        ("{NAME} | {CLAN}", "MightyAlice | ThunderMountain"),  # 29: it fits
        ("{NAME} ({ROLE}) | {CLAN}", "MightyAlice (Co-Lead)"),
        ("{NAME} | {CLAN} | TH{TH}", "MightyAlice | TH18"),
        ("TH{TH} {NAME} | {CLAN}", "TH18 MightyAlice"),
        ("{CLAN} {ROLE} TH{TH} {NAME}", "Co-Lead TH18 MightyAlice"),
    ],
)
def test_a_nickname_that_is_too_long_loses_whole_parts(fmt, expected):
    assert nick(fmt, **LONG) == expected


def test_what_goes_first_when_a_nickname_is_too_long():
    fmt = "{NAME} | {ALIAS} | {TH} | {ROLE} | {CLAN}"
    longest = {3: "AH2 | 18 | Co-Lead | Alpha", 11: "AH2 | 18 | Co-Lead", 21: "AH2 | 18", 26: "AH2"}
    for letters, rest in longest.items():  # each fits exactly; with one letter more the next part goes
        assert nick(fmt, name="A" * letters, alias="AH2") == f"{'A' * letters} | {rest}"
    left_out = [nick(fmt, name="A" * (letters + 1), alias="AH2").count("|") for letters in longest]
    assert left_out == [3, 2, 1, 0]


def test_a_long_discord_name_is_shortened_not_the_players():
    long = "The One With A Really Long Name 1"
    assert nick("{NAME} | {DISCORD}", **LONG, discord=long) == "MightyAlice | The One With A Rea"
    assert nick("{DISCORD} | {NAME}", **LONG, discord=long) == "The One With A Rea | MightyAlice"
    shorter = nick("{NAME} ({DISCORD}, {CLAN})", **LONG, discord=long)
    assert shorter == "MightyAlice (The One With A Rea)"


def test_a_format_that_is_too_long_itself_is_cut():
    assert nick("{NAME} of the Mighty Family of Heroes") == "Alice of the Mighty Family of He"


def test_a_stored_format_with_a_variable_that_doesnt_exist():
    """Saved by an older version, which didn't look at small letters."""
    assert nick("{NAME} | {foo}") == "Alice"


# ------------------------------------------------------------------ /nickname config

OWNER = 5
IN_CLANS = "In your clans: `{NAME} | {CLAN}`"
NO_CHANGE = "Everyone else with an account: no change"
SEVERAL = "With several accounts: the default one counts"
KEEPS_NOTHING = "The one they have now isn't kept."
NO_FORMAT = "Set a format first, for example `family_format:{NAME} | {ALIAS}`."


@pytest.fixture
async def run(db):
    """Six people have an account in Alpha or Bravo, two have only others, one has none; the owner plays
    in Alpha as well, and so does somebody (13) whose role is above the bot's own."""
    server, run = await world(db)
    server.add(OWNER)
    await db.link_player("#A20", OWNER)
    await db.execute(
        "INSERT INTO players (player_tag, name, clan_tag, clan_role, town_hall, updated_at) "
        "VALUES ('#A20', 'Olga', ?, 'leader', 18, 'x')",
        (CLAN,),
    )
    server.get_member(13).roles = [server.roles[LEADER]]
    return run


def paragraphs(answer):
    return answer.split("\n\n")


async def renamed(run):
    """Who has another nickname after the next update."""
    before = {m.id: m.nick for m in run.server.members}
    await run.cog.sync_guild(run.server)
    return {m.id for m in run.server.members if m.nick != before[m.id]}


async def test_switching_nicknames_on_says_what_happens_to_whom(run):
    run.server.get_member(11).nick = "Mia (war captain)"
    answer = await run("nickname config", family_format="{NAME} | {CLAN}", enabled=True)
    assert paragraphs(answer) == [
        "✅ Nicknames are **on**.",
        f"{IN_CLANS}\n{NO_CHANGE}\n{SEVERAL}",
        f"⚠️ **5** people get a new nickname within 10 minutes. {KEEPS_NOTHING}",
        "⚠️ The nickname of **2** people stays: Discord doesn't let bots rename the server's owner. "
        "I can only rename people whose highest role is below mine.",
    ]
    assert await renamed(run) == {11, 12, 14, 15, 17}


BEST = app_commands.Choice(name="Best account (highest TH)", value="best")


@pytest.mark.parametrize(
    "options",
    [
        {"family_format": "{NAME} | {CLAN}"},
        {"non_family_format": "{NAME}"},
        {"family_format": "{NAME} {TH}", "non_family_format": "{NAME} | Guest"},
        {"family_format": "{NAME} | {CLAN}", "preference": BEST},
    ],
)
async def test_the_number_is_the_people_the_update_renames(run, options):
    run.server.get_member(12).nick = "x | Alpha"  # fits the first format already
    run.server.get_member(16).nick = "The boss"
    answer = await run("nickname config", enabled=True, **options)
    said = re.search(r"\*\*(\d+)\*\* people get a new nickname within 10 minutes", answer)
    assert int(said[1]) == len(await renamed(run)) > 1
    assert "Nobody gets a new nickname right now." in await run("nickname config", **options)
    assert not await renamed(run)


async def test_a_nickname_is_only_lost_by_somebody_who_has_one(run):
    answer = await run("nickname config", family_format="{NAME} | {CLAN}", enabled=True)
    assert "⚠️ **5** people get a new nickname within 10 minutes.\n" in answer
    await run.cog.sync_guild(run.server)
    run.server.get_member(11).nick = "Mia (war captain)"
    answer = await run("nickname config", family_format="{NAME} | {CLAN}")
    assert f"⚠️ **1** person gets a new nickname within 10 minutes. {KEEPS_NOTHING}\n" in answer


async def test_with_updates_off_nicknames_change_at_the_next_refresh(run):
    await run("config", auto_update=False)
    answer = await run("nickname config", family_format="{NAME} | {CLAN}", enabled=True)
    assert "⚠️ **5** people get a new nickname at the next `/autorole refresh everyone:True`." in answer


async def test_switching_nicknames_off_says_that_the_old_ones_stay(run):
    await run("nickname config", family_format="{NAME} | {CLAN}", enabled=True)
    await run.cog.sync_guild(run.server)
    formats = f"{IN_CLANS}\n{NO_CHANGE}\n{SEVERAL}"
    assert paragraphs(await run("nickname config", enabled=False)) == [
        "✅ Nicknames are **off**. The ones set so far stay until somebody changes them.",
        formats,
    ]
    assert not await renamed(run)
    # not again when they were off before
    for options in ({"enabled": False}, {"family_format": "{NAME} | {CLAN}"}):
        assert paragraphs(await run("nickname config", **options)) == [
            "✅ Nicknames are **off**. To switch them on: `/nickname config enabled:True`",
            formats,
        ]


async def test_nicknames_cant_be_switched_on_without_a_format(run, db):
    with pytest.raises(ResolveError) as e:
        await run("nickname config", enabled=True, preference=BEST)
    assert str(e.value) == NO_FORMAT
    await run("nickname config", family_format="{NAME}")
    with pytest.raises(ResolveError) as e:
        await run("nickname config", enabled=True, family_format="none")
    assert str(e.value) == NO_FORMAT
    s = await repo.get_settings(db, 1)
    assert (s["nick_enabled"], s["nick_preference"], s["family_format"]) == (0, "default", "{NAME}")


async def test_the_last_format_is_taken_away(run):
    await run("nickname config", family_format="{NAME}", enabled=True)
    assert await run("nickname config", family_format="none") == (
        "✅ Nicknames are **on**, but nobody gets one: no format is set."
    )
    assert not await renamed(run)
    await run("nickname config", enabled=False)
    assert await run("nickname config", preference=BEST) == f"✅ Nicknames are **off**. {NO_FORMAT}"


async def test_a_format_is_only_taken_away_when_the_other_one_can_be_saved(run, db):
    await run("nickname config", family_format="{NAME} | {CLAN}")
    with pytest.raises(ResolveError):
        await run("nickname config", family_format="none", non_family_format="{NAME} | {CLAN}")
    assert (await repo.get_settings(db, 1))["family_format"] == "{NAME} | {CLAN}"


async def test_without_an_option_the_settings_are_shown(run):
    await run("nickname config", family_format="{NAME} | {CLAN}")
    with pytest.raises(ResolveError) as e:
        await run("nickname config")
    assert paragraphs(str(e.value)) == [
        "Nothing changed. Fill in at least one option.",
        "Nicknames are **off**. To switch them on: `/nickname config enabled:True`",
        f"{IN_CLANS}\n{NO_CHANGE}\n{SEVERAL}",
    ]


async def test_clans_without_an_alias_are_named(run, db):
    async def hint(**options):
        return [p for p in paragraphs(await run("nickname config", **options)) if "/alias" in p]

    assert await hint(family_format="{NAME} | {alias}") == []  # nicknames are still off
    assert await hint(enabled=True) == [
        "⚠️ No alias yet, so `{ALIAS}` is left out: **Alpha**, **Bravo**. Set one with `/alias set`."
    ]
    await db.set_clan_alias(1, CLAN, "A1")
    assert await hint(preference=BEST) == [
        "⚠️ No alias yet, so `{ALIAS}` is left out: **Bravo**. Set one with `/alias set`."
    ]
    await db.set_clan_alias(1, OTHER, "B1")
    assert await hint(preference=BEST) == []
    await db.set_clan_alias(1, OTHER, None)
    assert await hint(family_format="{NAME} | {CLAN}") == []


async def test_a_great_many_clans_without_an_alias_are_cut_short(run, db):
    for i in range(30):
        await db.add_guild_clan(1, f"#C{i}")
    answer = await run("nickname config", family_format="{NAME} | {ALIAS}", enabled=True)
    names = paragraphs(answer)[-1].removeprefix("⚠️ No alias yet, so `{ALIAS}` is left out: ")
    assert names.count("**, **") == 19
    assert names.endswith("** and **12** more. Set one with `/alias set`.")


async def test_a_format_with_a_backtick_is_shown_whole(run):
    answer = await run("nickname config", family_format="{NAME} `{TH}`")
    assert "In your clans: `` {NAME} `{TH}` ``\n" in answer


async def test_the_account_that_counts(run):
    answer = await run("nickname config", non_family_format=" {NAME} ", preference=BEST)
    assert paragraphs(answer)[1].split("\n") == [
        "In your clans: no change",
        "Everyone else with an account: `{NAME}`",
        "With several accounts: the one with the highest Town Hall counts",
    ]


# ------------------------------------------------------------------ /autorole list


async def nickname_part(run):
    await run("list")
    return next(f.value.split("\n") for e in run.embeds for f in e.fields if f.name == "Nicknames")


async def test_the_list_shows_the_nicknames(run):
    assert await nickname_part(run) == ["Off"]
    await run("nickname config", family_format="{NAME} | {CLAN}")
    assert await nickname_part(run) == ["Off"]
    await run("nickname config", enabled=True)
    assert await nickname_part(run) == [IN_CLANS, NO_CHANGE, SEVERAL]
    await run("nickname config", family_format="none")
    assert await nickname_part(run) == ["No format is set yet: `/nickname config`"]


async def test_the_list_of_a_server_that_only_uses_nicknames(run):
    await run("nickname config", family_format="{NAME} | {CLAN}", enabled=True)
    answer = await run("list")
    assert answer.split("\n") == [
        "✅ Roles and nicknames update by themselves every 10 minutes.",
        "No autoroles yet. Start with `/autorole clan-roles` or `/autorole town-hall`.",
    ]
    run.server.me.guild_permissions = discord.Permissions(manage_roles=True)
    answer = await run("list")
    assert "⚠️ I need the Manage Nicknames permission to set nicknames." in answer.split("\n")


async def test_updates_that_are_off_are_off_for_nicknames_too(db):
    run = RoleCommands(db, Server())
    await run("nickname config", family_format="{NAME}", enabled=True)
    answer = await run("config", auto_update=False)
    assert "⚠️ Updates are off: roles and nicknames only change when somebody links an account" in answer
