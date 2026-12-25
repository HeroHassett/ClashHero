"""Automatic nicknames: formats that leave nothing behind when something is missing."""

import pytest

from clashhero.repos import autoroles as repo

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
