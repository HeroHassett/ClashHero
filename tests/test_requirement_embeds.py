"""A clan's requirements in words, and what its report looks like."""

import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from discord.utils import escape_markdown

from clashhero.cogs import _requirement_text as words
from clashhero.cogs._requirement_embeds import (
    Clan,
    arrivals_embeds,
    limits_embeds,
    not_there_embeds,
    not_there_yet,
    report_embeds,
    with_amounts,
)
from clashhero.repos.requirement_facts import Facts, Member
from clashhero.repos.requirement_report import Person, make, public
from clashhero.repos.requirement_rules import ATTACKS_ON, RULES, Finding, Kind, State, clean
from clashhero.repos.requirements import Setup, Skip
from clashhero.repos.war_facts import ClanWars, Missed, WarFacts
from clashhero.utils.fmt import ts
from clashhero.utils.seasons import Window, season_by_id
from clashhero.utils.style import embed_pages

RAVENS = "#2PP"
CLAN = Clan(RAVENS, "Ravens", None)
SEASON = season_by_id("2026-12-28")
GAMES = Window("2027-01", datetime(2027, 1, 22, 8, tzinfo=UTC), datetime(2027, 1, 28, 8, tzinfo=UTC))
EARLY, LATER = datetime(2026, 12, 31, 12, tzinfo=UTC), datetime(2027, 1, 13, 12, tzinfo=UTC)
AFTER = datetime(2027, 1, 28, 12, tzinfo=UTC)
ALL = frozenset({"season", "wars", "raids", "games", "cwl"})
LATE = {"joined": SEASON.start + timedelta(days=8)}  # after its first week


def report(rules, *members, now=LATER, running=None, skips=(), changed=None, **kw):
    given = {
        "followed": SEASON.start - timedelta(days=90),
        "games": GAMES,
        "cwl": ("2027-01",),
        "running": (frozenset() if now >= SEASON.end else ALL) if running is None else running,
        "wars": ClanWars(["a", "b"], 60, 7),
    }
    facts = Facts(RAVENS, (RAVENS,), SEASON, now, members, **{**given, **kw})
    setup = Setup(1, RAVENS, clean(rules), updated_by=7, updated_at=changed)
    return make(setup, {s.player_tag: s for s in skips}, facts)


def member(name, **kw):
    given = {"town_hall": 17, "best_league": "Legend League I", "heroes": {}, "games_whole": True}
    given |= {"war_chances": 9, "raid_chances": 4, "clan_tag": RAVENS, "last_seen": AFTER}
    return Member(f"#{name.upper()}", name, **{**given, **kw})


def missed(n, **kw):
    return {RAVENS: WarFacts(missed=[Missed(None, "Owls", n, **kw)])}


def text(embeds):
    """All of a message as it reads, without the links."""
    lines = []
    for e in embeds:
        lines += [e.title or "", e.description or ""]
        for f in e.fields:
            lines += [f"## {f.name}" if f.name != "\u200b" else "", f.value]
    return re.sub(r"\]\(https?://[^)]*\)", "]", "\n".join(filter(None, lines)))


def section(embeds, name):
    """The lines of one of its lists."""
    found = re.split(r"^## ", text(embeds), flags=re.MULTILINE)
    [part] = [p for p in found if p.startswith(name)]
    return part.splitlines()[1:]


def shown(rep, **kw):
    return report_embeds(rep, CLAN, **kw)


# ------------------------------------------------------------------ the rules in words


def test_every_rule_has_its_words():
    assert words.NAMES.keys() == RULES.keys() | {"ban"}
    counted = {key for key, rule in RULES.items() if rule.kind in (Kind.LIMIT, Kind.MINIMUM, Kind.READY)}
    assert words.ONE.keys() == counted | {"heroes"}
    assert words.RATE_ON.keys() == set(ATTACKS_ON)


@pytest.mark.parametrize(
    ("rules", "said"),
    [
        ({"town_hall": 17}, "Town Hall **17** or higher"),
        ({"league": "Legend League III"}, "**Legend League III** or higher"),
        ({"heroes": 0}, "No rushed hero levels"),
        ({"heroes": 1}, "At most **1** rushed hero level"),
        ({"wars": 4}, "**4** wars each season"),
        ({"wars": 1}, "**1** war each season"),
        ({"war_missed": 4}, "**4** missed war attacks are too many"),
        ({"cwl_missed": 1}, "**1** missed CWL attack is too many"),
        ({"war_rate": 50}, "Three-star rate of **50%** or more (on the same Town Hall)"),
        ({"war_rate": 50, "war_rate_on": "all"}, "Three-star rate of **50%** or more (all attacks)"),
        ({"cwl_wars": 1}, "**1** war before a first CWL"),
        ({"games": 1000}, "**1,000** points in each Clan Games"),
        ({"games": 1}, "**1** point in each Clan Games"),
        ({"raids": 2}, "**2** Raid Weekends each season"),
        (
            {"raids": 2, "raid_attacks": 5},
            "**2** Raid Weekends each season, with **5** attacks or more in each",
        ),
        ({"raids": 1, "raid_attacks": 2}, "**1** Raid Weekend each season, with **2** attacks or more"),
        ({"away": 14}, "**14** days without activity are too many"),
        ({"strikes": 3}, "**3** strikes are too many"),
    ],
)
def test_a_rule_on_the_setup_page(rules, said):
    [[line, *_]] = words.rules_by_group(clean(rules)).values()
    assert line == said


def test_whom_the_rules_to_join_are_for():
    both = {"town_hall": 17, "heroes": 0}
    assert words.keep_text(both) == words.keep_text({"town_hall": 17}) == "Only for new members."
    assert words.keep_text({**both, "keep": ["heroes"]}) == (
        "For every member: rushed hero levels. The rest: only for new ones."
    )
    assert words.keep_text({**both, "keep": ["town_hall", "heroes"]}) == (
        "For every member, not only for new ones."
    )


@pytest.mark.parametrize(
    ("rule", "old", "new", "said"),
    [
        ("war_missed", 4, 5, "missed war attacks **4** → **5**"),
        ("war_missed", None, 5, "missed war attacks **no rule** → **5**"),
        ("war_rate", 50, None, "three-star rate **50%** → **no rule**"),
        ("heroes", None, 0, "rushed hero levels **no rule** → **0**"),
        ("raid_attacks", None, 5, "attacks that make a Raid Weekend count **1** → **5**"),
        (
            "war_rate_on",
            None,
            "all",
            "attacks that count for the rate **on the same Town Hall** → **all attacks**",
        ),
        (
            "keep",
            ["town_hall"],
            ["town_hall", "heroes"],
            "rules for every member **Town Hall** → **Town Hall and rushed hero levels**",
        ),
        ("keep", ["town_hall"], None, "rules for every member **Town Hall** → **none**"),
        ("league", None, "Legend League I", "ranked league **no rule** → **Legend League I**"),
        ("wins", 1000, 1500, "multiplayer attacks won **1,000** → **1,500**"),
    ],
)
def test_what_a_form_changed(rule, old, new, said):
    assert words.change_text(rule, old, new) == said


@pytest.mark.parametrize(
    ("rule", "value", "need", "said"),
    [
        ("town_hall", 16, 17, "Town Hall **16**, needs **17**"),
        ("league", "Titan League 25", "Legend League I", "**Titan League 25**, needs **Legend League I**"),
        ("heroes", 18, 10, "**18** rushed hero levels, at most 10"),
        ("heroes", 1, 0, "**1** rushed hero level, none allowed"),
        ("war_missed", 5, 4, "**5** missed war attacks (4 are too many)"),
        ("war_loot", 1, 1, "**1** loot hit (1 is too many)"),
        ("away", 16, 14, "not seen for **16** days (14 are too many)"),
        ("war_rate", (2, 6), 50, "three-star rate **33%** (2 of 6), needs 50%"),
        ("war_rate", (4, 6), 67, "three-star rate **66%** (4 of 6), needs 67%"),  # 66.7
        ("cwl_wars", 0, 1, "**0** of 1 war before a first CWL"),
        ("games", 300, 1000, "**300** of 1,000 Clan Games points"),
        ("ban", None, None, "banned from this server's clans"),
    ],
)
def test_why_somebody_is_named(rule, value, need, said):
    assert words.reason(Finding(rule, State.BROKEN, value, need)) == said


@pytest.mark.parametrize(
    ("rule", "value", "need", "said"),
    [
        ("town_hall", 17, 17, "Town Hall: **17** (17 or higher)"),
        ("heroes", 3, 10, "Rushed hero levels: **3** (at most 10)"),
        ("heroes", None, 10, "Rushed hero levels: not known yet"),
        (
            "league",
            "Legend League I",
            "Legend League II",
            "Ranked league: **Legend League I** (**Legend League II** or higher)",
        ),
        ("war_missed", 0, 4, "Missed war attacks: **0** (4 are too many)"),
        ("wars", 5, 4, "Wars: **5** (4 or more)"),
        ("games", 4000, 1000, "Clan Games points: **4,000** (1,000 or more)"),
        ("war_rate", (3, 4), 50, "Three-star rate: **75%** (3 of 4), needs 50%"),
        ("ban", None, None, "Banned from this server's clans"),
    ],
)
def test_how_a_member_stands_with_a_rule(rule, value, need, said):
    assert words.standing(Finding(rule, State.MET, value, need)) == said


def test_how_much_of_a_season_a_number_is_from():
    alice = member("Alice", wins_counted=0.04)

    def said(state, why=""):
        return words.more_about(Finding("wins", state, 40, 30, why), alice)

    assert said(State.OPEN) == "only counted for 1 day"
    assert said(State.UNKNOWN, "partly") == "only counted for 1 of 28 days"
    assert not said(State.MET) and not said(State.UNKNOWN, "late")  # there's nothing to excuse, or it's said


def test_how_a_member_stands_with_what_they_havent_reached():
    assert words.standing(Finding("wars", State.OPEN, 2, 4)) == "Wars: **2** of 4"
    # They may have attacked, only not on their own Town Hall.
    nothing = Finding("war_rate", State.OPEN, (0, 0), 50)
    assert words.standing(nothing) == "Three-star rate: no attacks that count, needs 50%"


@pytest.mark.parametrize(
    ("rule", "why", "need", "said"),
    [
        ("heroes", "unread", 0, "Rushed hero levels: not known yet"),
        ("wars", "late", 4, "Wars: joined after the season's first week"),
        ("wars", "few", 4, "Wars: ClashHero saw fewer than 4 they could be in"),
        ("raids", "few", 1, "Raid Weekends: ClashHero saw none they could be in"),
        ("wars", "picked", 4, "Wars: picked for fewer than 4"),
        ("wars", "picked", 1, "Wars: never picked for one"),
        ("games", "partly", 500, "Clan Games points: not counted from the first day to the last"),
        ("points", "partly", 30, "Activity points: not counted for the whole season"),
        ("wins", "unseen", 30, "Multiplayer attacks won: may be more than ClashHero saw"),
        ("war_missed", "unseen", 4, "Missed war attacks: may be more than ClashHero saw"),
        ("war_missed", "left", 4, "Missed war attacks: too many only with wars that ended after they left"),
        ("war_rate", "attacks", 50, "Three-star rate: fewer than 5 attacks that count"),
    ],
)
def test_why_a_rule_isnt_held_against_somebody(rule, why, need, said):
    assert words.cant_tell(rule, why, need) == said


# ------------------------------------------------------------------ the report


def test_a_running_season():
    rules = {
        "town_hall": 18,
        "war_missed": 4,
        "away": 14,
        "wars": 4,
        "games": 500,
        "war_rate": 50,
        "cwl_wars": 1,
    }
    got = shown(
        report(
            rules,
            member("Alice", new=True, joined=EARLY, came_from="Crows", wars=missed(5)),
            member("Bob", wars=missed(4), clan_tag="#CROWS", clan_name="Crows", town_hall=18),
            member("Cara", last_seen=LATER - timedelta(days=20), clan_tag=None),
            member("Dan", new=True, elder=True, joined=EARLY),
            member("Eve", first_cwl_after=0),
        )
    )
    assert got[0].author.name == "Ravens" and got[0].title == "Requirements"
    assert text(got) == "\n".join(
        [
            "Requirements",
            "Season Dec 28 – Jan 25, 2027 · day 17 of 28",
            "## New, below the rules to join (1)",
            "-# Needed: Town Hall **18**",
            "TH17 **[Alice]** · Town Hall **17**",
            f"-# joined <t:{int(EARLY.timestamp())}:R> · came from **Crows**",
            "-# Already Elder or higher: Dan",
            "## Reached a limit (3)",
            "-# Too many: 4 missed war attacks, 14 days without activity",
            "TH17 **[Cara]** · not seen for **20** days",
            "-# not in the clan now",
            "TH17 **[Alice]** · **5** missed war attacks",
            "TH18 **[Bob]** · **4** missed war attacks",
            "-# in **Crows** now",
            "## Not ready for CWL yet (1)",
            "TH17 **[Eve]** · **0** of 1 war before a first CWL",
            "## So far this season",
            "Wars they attacked in: **0** of 5 members reached 4",
            "Three-star rate on the same Town Hall: **0** of 5 members at 50% or more",
            f"Clan Games begin <t:{int(GAMES.start.timestamp())}:R>",
            "## Below the rules to join, but here for longer (1)",
            "-# Needed: Town Hall **18**",
            "Eve (Town Hall **17**)",
        ]
    )


def test_early_in_a_season_nobody_is_reminded_of_what_there_is_time_for():
    """And nobody is said to meet a rule they only have time left for."""
    early, later = (text(shown(report({"wars": 4}, member("Alice"), now=now))) for now in (EARLY, LATER))
    assert early.endswith("day 4 of 28\nNobody stands out, as far as ClashHero can tell.")
    assert later.startswith(early.replace("day 4", "day 17") + "\n## So far this season\n")


def test_members_below_the_rules_for_everybody():
    alice = member("Alice", heroes={"Archer Queen": (80, 90)})
    rep = report({"heroes": 0, "keep": ["heroes"]}, alice)
    assert section(shown(rep), "Below the rules for every member (1)") == [
        "-# Needed: no rushed hero levels",
        "TH17 **[Alice]** · **10** rushed hero levels",
    ]
    rules = {"town_hall": 18, "league": "Legend League I", "heroes": 9, "keep": ["town_hall", "heroes"]}
    assert section(shown(report(rules, alice, member("Bob"))), "Below")[0] == (
        "-# Needed: Town Hall **18**, at most **9** rushed hero levels"  # what somebody named here lacks
    )


def test_a_league_that_isnt_the_one_they_are_in_now():
    """Their best one of four weeks counts, but the game shows the one of this week."""
    best = {"best_league": "Titan League 26"}
    alice = member("Alice", league="Titan League 25", **best)
    bob = member("Bob", league="Titan League 26", **best)
    cara = member("Cara", new=True, joined=EARLY, league="P.E.K.K.A League 24", **best)
    dan = member("Dan", town_hall=16, league="Titan League 25")  # was high enough: it isn't about that
    rules = {"town_hall": 17, "league": "Legend League I"}
    now = "now: the best of four weeks counts"
    rep = report({**rules, "keep": ["town_hall", "league"]}, alice, bob, dan)
    assert section(shown(rep), "Below the rules for every member (3)") == [
        "-# Needed: Town Hall **17**, **Legend League I**",
        "TH17 **[Alice]** · **Titan League 26**",
        f"-# in **Titan League 25** {now}",
        "TH17 **[Bob]** · **Titan League 26**",
        "TH16 **[Dan]** · Town Hall **16**",
    ]
    assert text(arrivals_embeds(CLAN, report(rules, cara).new)).splitlines()[1:] == [
        "TH17 **[Cara]** · **Titan League 26**, needs **Legend League I**",
        f"-# joined <t:{int(EARLY.timestamp())}:R> · in **P.E.K.K.A League 24** {now}",
    ]


def test_clan_games_that_are_over_before_the_season_is():
    """From March 2027 on they nearly always are. Too few points are too few then."""
    games = Window("2027-01", datetime(2027, 1, 4, 8, tzinfo=UTC), datetime(2027, 1, 10, 8, tzinfo=UTC))
    people = member("Alice", games=300), member("Bob", games=900), member("Cara", games=0, **LATE)
    rep = report({"games": 500}, *people, games=games, running=ALL - {"games"})
    assert text(shown(rep)) == "\n".join(
        [
            "Requirements",
            "Season Dec 28 – Jan 25, 2027 · day 17 of 28",
            "## Clan Games in January: fewer than 500 points (1)",
            "Alice **300**",
            "-# Too new to tell: Cara **0**",
        ]
    )


def test_a_season_thats_over():
    late = {"joined": SEASON.start + timedelta(days=20)}
    idle = {RAVENS: WarFacts(wars=5)}
    got = shown(
        report(
            {"wars": 4, "games": 500, "raids": 2, "raid_attacks": 5, "war_missed": 4},
            member("Alice", games=300, wars=idle, raids={"a": 6, "b": 5}),
            member("Bob", games=0, opted_in=False, raids={"a": 6, "b": 1}),
            member("Cara", games=4000, wars=missed(4), opted_in=True),
            member("Dan", games=0, **late),
            now=AFTER,
        )
    )
    assert text(got) == "\n".join(
        [
            "Requirements",
            "Season Dec 28 – Jan 25, 2027",
            "## Reached a limit (1)",
            "-# Too many: 4 missed war attacks",
            "TH17 **[Cara]** · **4** missed war attacks",
            "## Wars they attacked in: fewer than 4 (2)",
            "Alice **0** (in 5 lineups), Bob **0** (opted out now)",
            "-# Too new to tell: Dan **0**",
            "## Clan Games in January: fewer than 500 points (2)",
            "Bob **0**, Alice **300**",
            "-# Too new to tell: Dan **0**",
            "## Raid Weekends with 5 attacks or more: fewer than 2 (2)",
            "Cara **0**, Bob **1**",
            "-# Too new to tell: Dan **0**",
            "## Can't tell",
            "Wars: picked for fewer than 4 (the clan's 2 wars had 60 places): Cara **0**",
        ]
    )


def test_how_rules_of_one_read():
    """Fewer than 1 is none."""
    given = {"now": AFTER, "wars": ClanWars(["a"], 30, 7)}
    alice = member("Alice", wars={RAVENS: WarFacts(wars=1)})
    got = shown(report({"wars": 1, "games": 1, "raids": 1}, alice, member("Bob", opted_in=True), **given))
    assert text(got).splitlines()[2:] == [
        "## Wars they attacked in: none (1)",
        "Alice **0** (in 1 lineup)",
        "## Clan Games in January: no points (2)",
        "Alice **0**, Bob **0**",
        "## Raid Weekends: none (2)",
        "Alice **0**, Bob **0**",
        "## Can't tell",
        "Wars: never picked for one (the clan's 1 war had 30 places): Bob **0**",
    ]


def test_every_list_says_who_isnt_in_the_clan_now():
    """Leaders would look for them there."""
    crows = {"clan_tag": "#28P", "clan_name": "Crows"}
    people = member("Alice", clan_tag=None, opted_in=True), member("Bob", opted_in=False, **crows)
    over = shown(report({"wars": 4, "points": 30}, *people, now=AFTER))
    assert section(over, "Wars they") == ["Bob **0** (opted out now, in **Crows** now)"]
    here = ["Alice **0** (not in the clan now), Bob **0** (in **Crows** now)"]
    assert section(over, "Activity points") == here
    assert section(not_there_embeds(report({"points": 30}, *people)), "Activity points") == here


def test_attacks_missed_after_leaving_are_told_apart():
    """They don't count by themselves: the leaders may have sent them to another clan."""
    owls = Missed(None, "Owls", 4), Missed(None, "Owls", 2, left=True)
    cwl = Missed(None, "Owls", 1), Missed(None, "Owls", 1, left=True), Missed(None, "Owls", 1, seen=False)
    alice = member("Alice", wars={RAVENS: WarFacts(missed=[*owls])}, clan_tag="#28P", clan_name="Crows")
    bob = member("Bob", wars={RAVENS: WarFacts(cwl_missed=[*cwl])})
    got = shown(report({"war_missed": 4, "cwl_missed": 2}, alice, bob, member("Cara", wars=missed(4))))
    assert section(got, "Reached")[1:] == [
        "TH17 **[Alice]** · **4** missed war attacks",
        "-# 2 more in wars that ended after they left · in **Crows** now",
        "TH17 **[Cara]** · **4** missed war attacks",
    ]
    both = member("Dan", wars={RAVENS: WarFacts(missed=[*owls], cwl_missed=[*cwl])})
    line = text(limits_embeds(CLAN, report({"war_missed": 4, "cwl_missed": 1}, both).limits)).splitlines()[-1]
    assert line == "-# 3 more in wars that ended after they left"
    # Whoever came from another clan of the server during its war never left this one.
    eve = member("Eve", wars={**missed(4), "#28P": WarFacts(missed=[Missed(None, "Owls", 2, left=True)])})
    line = text(limits_embeds(CLAN, report({"war_missed": 4}, eve).limits)).splitlines()[-1]
    assert line == "-# 2 more for another clan, after they left it"


def test_what_somebody_did_for_the_servers_other_clans_is_told():
    """The leaders of this one can't find it in its wars."""
    crows = WarFacts(missed=[Missed(None, "Owls", 3)], loot=[{}], repeats=[{}])
    alice = member("Alice", wars={**missed(1), "#28P": crows})
    rep = report({"war_missed": 4, "strikes": 1}, alice, member("Bob", wars=missed(4)))
    assert section(shown(rep), "Reached")[1:] == [
        "TH17 **[Alice]** · **4** missed war attacks",
        "-# 3 of these for this server's other clans",
        "TH17 **[Bob]** · **4** missed war attacks",
    ]
    line = text(limits_embeds(CLAN, report({"war_loot": 1, "cwl_repeats": 1}, alice).limits)).splitlines()[-1]
    assert line == "-# all of these for this server's other clans"


def test_doubts_about_half_the_clan_are_only_counted():
    """Twenty names under what can't be told help nobody."""
    few, many = ([member(f"P{n}", wars=missed(4, seen=False)) for n in range(count)] for count in (15, 16))
    [line] = section(shown(report({"war_missed": 4}, *few, member("Alice"))), "Can't tell")
    assert line.startswith("Missed war attacks: may be more than ClashHero saw: P0 **0**, P1 **0**")
    [line] = section(shown(report({"war_missed": 4}, *many, member("Alice"))), "Can't tell")
    assert line == "Missed war attacks: may be more than ClashHero saw: 16 members"


def test_nobody_is_behind_in_raid_weekends_before_the_first_one():
    """It begins on the season's first Friday."""
    friday = datetime(2027, 1, 1, 7, tzinfo=UTC)
    for now, said in ((friday - timedelta(minutes=1), []), (friday, ["Alice **0**"])):
        rep = report({"raids": 3}, member("Alice"), now=now)
        assert [line for p in not_there_yet(rep).values() for line in with_amounts(p)] == said


def test_two_members_with_the_same_name_can_be_told_apart():
    other = replace(member("Alice", points=2), tag="#2PP9")
    got = shown(report({"points": 30}, member("Alice"), other, member("Bob"), now=AFTER))
    assert section(got, "Activity points") == ["Alice (#ALICE) **0**, Bob **0**, Alice (#2PP9) **2**"]


def test_a_clans_name_cant_upset_a_line():
    rep = report(
        {"war_missed": 1, "town_hall": 18},
        member("Alice", new=True, joined=EARLY, came_from="\u200b"),
        member("Bob", wars=missed(1), clan_tag="#28P", clan_name="\u202eCr*ws"),  # would turn it around
    )
    assert section(shown(rep), "New")[2].endswith(" · came from **another clan**")
    assert section(shown(rep), "Reached")[-1] == r"-# in **Cr\*ws** now"
    assert report_embeds(rep, Clan(RAVENS, "\u200b"))[0].author.name == RAVENS


def test_a_rule_nobody_could_be_judged_by_takes_one_line():
    """A counter that only began during the season would name everybody."""
    late = {"joined": SEASON.start + timedelta(days=20)}
    people = [member(f"P{n}", wins_counted=0.1) for n in range(30)]
    got = text(shown(report({"wins": 30}, *people, member("Late", wins_counted=0.1, **late), now=AFTER)))
    assert "## Can't tell\nMultiplayer attacks won: not counted for the whole season: everybody" in got
    assert "P1" not in got and "Too new" not in got and "Late" not in got


def test_a_rule_nobody_could_be_judged_by_for_several_reasons():
    """None of them is true of everybody."""
    few = [member(name, war_chances=2) for name in ("Alice", "Bob")]
    people = *few, member("Cara", opted_in=True), member("Dan", **LATE)
    assert section(shown(report({"wars": 4}, *people, now=AFTER)), "Can't tell") == [
        "Wars: ClashHero saw fewer than 4 they could be in: 2 members",
        "Wars: joined after the season's first week: 1 member",
        "Wars: picked for fewer than 4 (the clan's 2 wars had 60 places): 1 member",
    ]


def test_when_only_new_members_are_below_a_minimum():
    """There's no list then that they could stand beside."""
    people = member("Alice", games=900), member("Bob", games=100, games_whole=False), member("Cara", **LATE)
    assert text(shown(report({"games": 500}, *people, now=AFTER))).splitlines()[2:] == [
        "Nobody broke a rule, as far as ClashHero can tell.",
        "## Can't tell",
        "Clan Games points: joined after the season's first week: Cara **0**",
        "Clan Games points: not counted from the first day to the last: Bob **100**",
    ]


def test_what_cant_be_told_of_some():
    rules = {"heroes": 0, "keep": ["heroes"], "war_missed": 4, "points": 30, "war_rate": 50}
    few = WarFacts(missed=[Missed(None, "Owls", 4, left=True)])
    got = section(
        shown(
            report(
                rules,
                member("Alice", heroes=None, points=30),
                member("Bob", wars={RAVENS: few}, points=40),
                member("Cara", counted=0.5, points=12),
                member("Dan", points=30),
                now=AFTER,
            )
        ),
        "Can't tell",
    )
    assert got == [
        "Rushed hero levels: not known yet: Alice",
        "Missed war attacks: too many only with wars that ended after they left: Bob **4**",
        "Three-star rate: fewer than 5 attacks that count: everybody",
        "Activity points: only counted for 14 of 28 days: Cara **12**",
    ]


def test_numbers_that_would_contradict_themselves():
    """All 28 days of a season that wasn't counted as a whole, points on none of them, or picked once by a
    clan that put them in three lineups."""
    picked = {RAVENS: WarFacts(wars=3, played=1)}
    alice = member("Alice", points=99, counted=0.985, wars=picked)
    bob = member("Bob", points=3, counted=0.02, wars={RAVENS: WarFacts(wars=4, played=4)})
    cara = member("Cara", points=100, wars={RAVENS: WarFacts(wars=4, played=4)})
    rep = report({"wars": 4, "points": 100}, alice, bob, cara, now=AFTER)
    assert section(shown(rep), "Can't tell") == [
        "Wars: picked for fewer than 4 (the clan's 2 wars had 60 places): Alice **1** (in 3 lineups)",
        "Activity points: only counted for less than a day: Bob **3**",
        "Activity points: only counted for 27 of 28 days: Alice **99**",
    ]


def test_numbers_that_arent_from_the_whole_season():
    """Without that they'd look like too little of all 28 days. It's said once, not beside every name."""
    late = {"wins_counted": 0.83}  # nobody knows how many they won before
    people = [member("Alice", wins=12, **late), member("Bob", wins=12, wins_most=20)]
    people += [
        member("Cara", wins=13, **late),
        member("Dan", wins=28, **late),
        member("Eve", wins=30, **late),
    ]
    got = shown(report({"wins": 30}, *people, now=AFTER))
    assert section(got, "Multiplayer attacks won: fewer than 30 (3)") == [
        "Bob **12**",
        "Only counted for 23 of 28 days: Alice **12**, Cara **13**",
    ]
    assert section(got, "Can't tell") == [
        "Multiplayer attacks won: only counted for 23 of 28 days: Dan **28**"
    ]
    away = shown(report({"donations": 1000}, member("Alice", donated=600, counted=0.8), now=AFTER))
    assert section(away, "Donations") == ["Only counted for 22 of 28 days: Alice **600**"]
    running = report({"wins": 30, "donations": 9}, member("Alice", wins=12, wins_counted=0.12, counted=0.5))
    assert section(not_there_embeds(running), "Multiplayer") == ["Only counted for 3 days: Alice **12**"]
    assert section(not_there_embeds(running), "Donations") == ["Alice **0**"]


def test_when_a_season_isnt_quite_over_yet():
    rules = {"games": 500, "wars": 4}
    rep = report(rules, member("Alice", games=10), now=AFTER, running=frozenset({"games", "raids"}))
    lines = text(shown(rep)).splitlines()
    assert "Not final yet: its Clan Games are still on." in lines[2]  # its raids aren't in the rules
    assert section(shown(rep), "Still open") == ["Clan Games points: **0** of 1 member reached 500"]


@pytest.mark.parametrize(
    ("rule", "running", "said"),
    [
        ("raids", {"raids"}, "its last raids are still on"),  # every season ends two hours before them
        ("games", {"games"}, "its Clan Games are still on"),
        ("wars", {"wars", "cwl"}, "wars that began in it are still on"),
        ("cwl_missed", {"cwl"}, "its CWL wars are still on"),
        ("war_rate", {"wars", "cwl"}, "wars that began in it and its CWL wars are still on"),
        ("wars", {"raids", "games", "cwl"}, None),
    ],
)
def test_what_a_season_that_ended_waits_for(rule, running, said):
    got = text(shown(report({rule: 1}, member("Alice"), now=AFTER, running=frozenset(running))))
    assert f"Not final yet: {said}." in got if said else "Not final" not in got


@pytest.mark.parametrize(
    ("rule", "running", "said"),
    [
        ("war_missed", {"wars"}, "wars that began in it are still on"),
        ("war_rate", {"cwl"}, "its CWL wars are still on"),  # their attacks count for the rate
        ("raids", {"raids"}, "its last raids are still on"),
        ("war_rate", {"wars", "cwl"}, "wars that began in it and its CWL wars are still on"),
        ("cwl_missed", {"wars", "raids", "games"}, None),
    ],
)
def test_what_can_still_change_a_season_thats_over(rule, running, said):
    got = text(shown(report({rule: 1}, member("Alice"), now=AFTER, running=frozenset(running))))
    assert f"Not final yet: {said}." in got if said else "Not final" not in got


def test_a_season_before_the_bot_followed_the_clan():
    """It can't say that nobody broke a rule: it saw nothing. What it knows all the same is still there."""
    followed = AFTER - timedelta(days=1)
    lines = text(shown(report({"war_missed": 4}, member("Alice"), now=AFTER, followed=followed))).splitlines()
    assert lines[1:] == [
        "Season Dec 28 – Jan 25, 2027",
        f"ClashHero only began to follow this clan on <t:{int(followed.timestamp())}:D>, after this season.",
    ]
    known = report({"war_missed": 4}, member("Alice", wars=missed(5)), now=AFTER, followed=followed)
    assert "**[Alice]** · **5** missed war attacks" in text(shown(known))


def test_what_the_reader_should_know_of_the_numbers():
    followed, changed = SEASON.start + timedelta(days=3), AFTER - timedelta(hours=5)
    rep = report({"war_missed": 1}, member("Alice"), now=AFTER, followed=followed, changed=changed)
    lines = text(shown(rep, notes=["The numbers are old."])).splitlines()
    assert lines[1:] == [
        "The numbers are old.",
        "Season Dec 28 – Jan 25, 2027",
        f"Counted since <t:{int(followed.timestamp())}:D>: ClashHero didn't follow this clan before.",
        f"By the rules as they are now. The setup was last changed on <t:{int(changed.timestamp())}:D>.",
        "Nobody broke a rule, as far as ClashHero can tell.",
    ]
    after = SEASON.end + timedelta(hours=20)
    rep = report({"war_missed": 1}, member("Alice"), now=AFTER, followed=after)
    assert text(shown(rep)).splitlines()[2:] == [  # so nobody can say that all was well
        f"ClashHero only began to follow this clan on <t:{int(after.timestamp())}:D>, after this season."
    ]
    before = report({"war_missed": 1}, member("Alice"), changed=changed - timedelta(days=9))
    assert "By the rules" not in text(shown(before))  # a season that still runs


def test_clan_games_that_are_over_long_before_their_season():
    """By up to three weeks in most of 2027's: whoever stayed below is named as soon as they're over."""
    games = Window("2027-01", datetime(2027, 1, 2, 8, tzinfo=UTC), datetime(2027, 1, 8, 8, tzinfo=UTC))
    late = {"joined": SEASON.start + timedelta(days=8), "games_whole": False}
    people = [member("Alice"), member("Bob", games=500), member("Cara", games=300, **late)]
    rep = report({"games": 500, "wars": 4}, *people, games=games, running=ALL - {"games"})
    assert section(shown(rep), "Clan Games in January: fewer than 500 points (1)") == [
        "Alice **0**",
        "-# Too new to tell: Cara **300**",
    ]


def test_raid_weekends_and_cwl_rounds_the_bot_didnt_see():
    weekends = [datetime(2027, 1, d, 7, tzinfo=UTC) for d in (1, 8, 15, 22)]
    rules, now = {"districts": 1, "cwl_missed": 1}, AFTER
    some = report(rules, member("Alice"), now=now, unwatched=(weekends[0],), wars=ClanWars([], 0, 4))
    assert section(shown(some), "Can't tell") == [
        "CWL: only 4 of 7 rounds are on record",
        "Unfinished districts: not known for the Raid Weekend of Jan 1",
    ]
    three = report(rules, member("Alice"), now=now, unwatched=tuple(weekends[:3]))
    assert section(shown(three), "Can't tell") == [
        "Unfinished districts: not known for the Raid Weekends of Jan 1, Jan 8 and Jan 15"
    ]
    nothing = report(rules, member("Alice"), now=now, unwatched=tuple(weekends), wars=ClanWars())
    assert section(shown(nothing), "Can't tell") == [
        "CWL: no rounds are on record",
        "Unfinished districts: not known for this season",
    ]
    assert "Can't tell" not in text(shown(report({"wars": 1}, member("Alice"), unwatched=tuple(weekends))))
    one = report({"cwl_missed": 1}, member("Alice"), now=now, wars=ClanWars([], 0, 1))
    assert section(shown(one), "Can't tell") == ["CWL: only 1 of 7 rounds is on record"]
    without = report({"cwl_missed": 1}, member("Alice"), now=now, cwl=(), wars=ClanWars())
    assert section(shown(without), "Can't tell") == ["CWL: none began in this season"]
    rate = report({"war_rate": 50}, member("Alice"), now=now, wars=ClanWars([], 0, 4))
    assert "CWL" not in text(shown(rate))  # its attacks count, but nobody has to be in one


@pytest.mark.parametrize("now", [LATER, AFTER])
def test_whoever_was_here_before_and_is_below_the_rules_to_join(now):
    """Leaders see who it is and what each of them lacks. Nobody else does, and it's not held against them."""
    rules = {"town_hall": 18, "league": "Legend League I", "heroes": 0}
    below = {"best_league": "Legend League II", "heroes": {"Archer Queen": (86, 90)}}
    rep = report(rules, member("Alice"), member("Bob", **below), member("Cara", town_hall=18), now=now)
    got = shown(rep)
    assert section(got, "Below the rules to join, but here for longer (2)") == [
        "-# Needed: Town Hall **18**, **Legend League I**, no rushed hero levels",
        "Alice (Town Hall **17**), Bob (Town Hall **17**, **Legend League II**, **4** rushed hero levels)",
    ]
    assert ", as far as ClashHero can tell." in text(got) and "New, below" not in text(got)
    assert "Alice" not in text(shown(public(rep)))


def test_two_with_the_same_name_are_told_apart():
    twins = replace(member("Alice"), tag="#PQ0"), replace(member("Alice"), tag="#PQ2")
    got = shown(report({"town_hall": 18}, *twins))
    assert section(got, "Below the rules to join, but here")[1] == (
        "Alice (#PQ0) (Town Hall **17**), Alice (#PQ2) (Town Hall **17**)"
    )


def test_whoever_shares_a_name_is_told_apart_in_every_list():
    """Also when only one of the two is in it, or each in a line of their own: nobody could tell which one."""

    def twins(first, **second):
        both = (("#PQ0", first), ("#PQ2", {"town_hall": 18, "donated": 5000} | second))
        return [replace(member("Alice", **kw), tag=tag) for tag, kw in both]

    def lines(rules, name, first, *, now=AFTER, skips=(), **second):
        return section(shown(report(rules, *twins(first, **second), now=now, skips=skips)), name)

    few, th18 = {"donations": 1000}, {"town_hall": 18}
    assert lines(few, "Donations", {}) == ["Alice (#PQ0) **0**"]
    assert lines(few, "Donations", {}, donated=600, counted=0.8) == [
        "Alice (#PQ0) **0**",
        "Only counted for 22 of 28 days: Alice (#PQ2) **600**",
    ]
    assert lines(few, "Can't tell", {"counted": 0.5}) == [
        "Donations: only counted for 14 of 28 days: Alice (#PQ0) **0**"
    ]
    assert lines(th18, "Below the rules to join, but here", {})[1:] == ["Alice (#PQ0) (Town Hall **17**)"]
    elder = {"new": True, "joined": EARLY, "elder": True}
    assert lines(th18, "New, below", elder, now=LATER) == ["-# Already Elder or higher: Alice (#PQ0)"]
    excused = [Skip("#PQ0", "all", None, EARLY)]
    assert lines(few, "Excused", {}, skips=excused) == ["Alice (#PQ0) (from all rules)"]
    fought = WarFacts()
    fought.hits.buckets = {"up": [0, 0], "even": [6, 2], "down": [0, 0]}
    got = not_there_embeds(report({"war_rate": 50}, *twins({}, wars={RAVENS: fought})))
    assert section(got, "Three-star rate") == [
        "Alice (#PQ2) **33%** (2 of 6)",
        "-# No attacks that count yet: Alice (#PQ0)",
    ]


def test_a_season_without_clan_games():
    running = shown(report({"games": 500}, member("Alice"), games=None))
    assert section(running, "So far this season") == ["No Clan Games begin in this season"]
    over = shown(report({"games": 500}, member("Alice"), games=None, now=AFTER))
    assert section(over, "Can't tell") == ["Clan Games: none began in this season"]


def test_a_season_without_cwl():
    """Once in some years none begins in one: a season then begins right after the first of a month."""
    none = {"cwl": (), "wars": ClanWars(), "now": AFTER}
    got = shown(report({"cwl_missed": 1}, member("Alice"), **none))
    assert section(got, "Can't tell") == ["CWL: none began in this season"]
    assert "CWL" not in text(shown(report({"war_rate": 50}, member("Alice"), **none)))


def test_excused_people_and_a_clan_the_bot_doesnt_know_yet():
    skips = [
        Skip("#ALICE", "all", None, EARLY),
        Skip("#BOB", "all", AFTER, EARLY),
        Skip("#CARA", "join", None, EARLY),
    ]
    new = {"new": True, "joined": EARLY - timedelta(days=1)}
    got = shown(report({"town_hall": 18}, member("Alice"), member("Bob"), member("Cara", **new), skips=skips))
    assert "Nobody stands out, as far as ClashHero can tell." in text(got)
    assert section(got, "Excused") == [
        "Alice (from all rules), Bob (from all rules this season), Cara (from the rules to join)"
    ]
    assert "ClashHero hasn't read this clan's members yet." in text(shown(report({"wars": 4})))


def test_the_version_for_everybody():
    rules = {"war_missed": 4, "strikes": 2, "town_hall": 18}
    rep = report(
        rules,
        member("Alice", wars=missed(5), strikes=3),
        member("Bob", strikes=2, banned=True),
        member("Cara", new=True, joined=EARLY, elder=True),
    )
    leaders, everybody = text(shown(rep)), text(shown(public(rep)))
    assert "## Reached a limit, or banned (2)\n-# Too many: 4 missed war attacks, 2 strikes\n" in leaders
    assert "**2** strikes · banned from this server's clans" in leaders
    assert section(shown(rep), "New, below the rules to join") == ["-# Already Elder or higher: Cara"]
    assert not re.search("strike|ban|Bob|Cara", everybody)
    assert (
        "## Reached a limit (1)\n-# Too many: 4 missed war attacks\nTH17 **[Alice]** · **5** missed"
        in everybody
    )


def test_a_ban_alone_comes_without_a_limit():
    said = text(shown(report({"strikes": 3}, member("Alice", banned=True))))
    assert "banned from this server's clans" in said and "Too many" not in said


def test_the_version_for_everybody_doesnt_say_that_all_is_well_when_the_leaders_know_better():
    good = "Nobody stands out, as far as ClashHero can tell."
    rules = {"strikes": 2, "town_hall": 18}
    for who in (member("Alice", strikes=2), member("Cara", new=True, joined=EARLY, elder=True)):
        rep = report(rules, who, member("Bob"))
        assert good not in text(shown(rep)) and good not in text(shown(public(rep)))
    assert good in text(shown(public(report(rules, member("Bob")))))
    excused = report(rules, member("Bob"), skips=[Skip("#BOB", "all", None, EARLY)])
    assert good in text(shown(public(excused)))  # the bot has read its members, though


def test_long_lists_are_never_cut():
    """Every list fits Discord's limits, and nobody is lost or cut in two between two fields."""
    names = [f"{'*_|~`' * 2}{n:03}" for n in range(150)]
    rules = {"town_hall": 18, "wars": 4, "war_missed": 4, "games": 500, "points": 30, "keep": ["town_hall"]}
    people = [member(name, wars=missed(9), opted_in=False) for name in names[:100]]
    people += [member(name, new=True, elder=True, joined=EARLY) for name in names[100:]]
    for rep in (report(rules, *people, now=AFTER), report(rules, *people)):
        for embeds in (shown(rep), not_there_embeds(rep)):
            for page in embed_pages(embeds):
                assert sum(map(len, page)) <= 6000 and len(page) <= 10
            for e in embeds:
                assert len(e.fields) <= 25 and all(len(f.value) <= 1024 for f in e.fields)
                assert "—" not in [f.value for f in e.fields]  # a field that says nothing
        assert all(escape_markdown(name) in text(shown(rep)) for name in names)
        assert {e.author.name for e in shown(rep)} == {"Ravens"}  # each page is a message of its own


def test_who_isnt_there_yet():
    got = not_there_embeds(report({"wars": 4, "donations": 100}, member("Alice", donated=50), member("Bob")))
    assert text(got) == "\n".join(
        [
            "Who's not there yet",
            "## Wars they attacked in: fewer than 4 (2)",
            "Alice **0**, Bob **0**",
            "## Donations: fewer than 100 (2)",
            "Bob **0**, Alice **50**",
        ]
    )
    everybody = report({"donations": 10}, member("Alice", donated=50))
    too_late = report({"donations": 10}, member("Alice"), now=AFTER)  # she isn't there, and won't be
    for rep in (everybody, too_late, report({"war_missed": 4}, member("Alice"))):
        assert text(not_there_embeds(rep)) == "Who's not there yet\nNobody has anything left to do right now."


def test_who_isnt_there_yet_in_a_clan_that_was_added_during_the_season():
    """What they did before isn't in the numbers."""
    since = SEASON.start + timedelta(days=10)
    got = not_there_embeds(report({"donations": 100}, member("Alice", donated=5), followed=since))
    said = f"Counted since <t:{int(since.timestamp())}:D>: ClashHero didn't follow this clan before."
    assert text(got).splitlines()[1:] == [said, "## Donations: fewer than 100 (1)", "Alice **5**"]


def test_whoever_hasnt_attacked_yet_isnt_below_a_rate():
    low = WarFacts()
    low.hits.buckets = {"up": [0, 0], "even": [6, 2], "down": [0, 0]}
    people = member("Alice", wars={RAVENS: low}), member("Bob"), member("Cara")
    assert text(not_there_embeds(report({"war_rate": 50}, *people))) == "\n".join(
        [
            "Who's not there yet",
            "## Three-star rate on the same Town Hall: below 50% (1)",
            "Alice **33%** (2 of 6)",
            "-# No attacks that count yet: Bob, Cara",
        ]
    )
    every = report({"war_rate": 50, "war_rate_on": "all"}, *people)
    assert text(not_there_embeds(every)).splitlines()[1] == "## Three-star rate: below 50% (1)"


def test_nobody_is_behind_in_clan_games_that_havent_begun():
    rules, alice = {"wars": 4, "games": 500}, member("Alice", games=0)
    before, during = report(rules, alice), report(rules, alice, now=GAMES.start + timedelta(hours=1))
    assert (list(not_there_yet(before)), list(not_there_yet(during))) == (["wars"], ["wars", "games"])
    assert "Clan Games" not in text(not_there_embeds(before))
    assert "## Clan Games in January: fewer than 500 points (1)" in text(not_there_embeds(during))
    assert not not_there_yet(report({"games": 500}, alice, games=None))


# ------------------------------------------------------------------ what the leaders are told


def test_what_the_leaders_are_told_by_the_bot():
    rep = report(
        {"town_hall": 18, "war_missed": 4},
        member("Alice", new=True, joined=EARLY, came_from="Crows"),
        member("Bob", wars=missed(4)),
    )
    one = arrivals_embeds(CLAN, rep.new)
    assert text(one) == "\n".join(
        [
            "New member below the rules to join",
            "TH17 **[Alice]** · Town Hall **17**, needs **18**",
            f"-# joined <t:{int(EARLY.timestamp())}:R> · came from **Crows**",
        ]
    )
    assert one[0].author.name == "Ravens"
    assert arrivals_embeds(CLAN, rep.new * 2)[0].title == "New members below the rules to join"
    assert text(limits_embeds(CLAN, rep.limits)) == (
        "Reached a limit\nTH17 **[Bob]** · **4** missed war attacks (4 are too many)"
    )
    many = [replace(p, member=replace(p.member, tag=f"#P{n}")) for n, p in enumerate(rep.limits * 100)]
    assert {e.author.name for e in limits_embeds(CLAN, many)} == {"Ravens"}


def test_who_joined_with_a_ban_or_too_many_strikes():
    """They may meet the rules to join, and may not even be new."""
    rules, back = {"town_hall": 17, "strikes": 3}, member("Bob", banned=True)
    low = report(rules, member("Alice", new=True, joined=EARLY, town_hall=16), back)
    assert arrivals_embeds(CLAN, low.new)[0].title == "New member below the rules to join"
    assert arrivals_embeds(CLAN, low.limits)[0].title == "Check who joined"
    assert arrivals_embeds(CLAN, [*low.new, *low.limits])[0].title == "Check who joined"


def test_what_they_are_told_about_somebody_who_is_only_back():
    """A ban and strikes count for old members too. Some of them were there before the bot was."""
    ban, strikes = Finding("ban", State.BROKEN), Finding("strikes", State.BROKEN, 4, 3)
    bob = member("Bob", banned=True, last_join=EARLY)
    first, off = EARLY - timedelta(days=9), EARLY - timedelta(hours=2)  # when she came back, the bot was off
    cara = member("Cara", new=True, joined=first, last_join=EARLY, read_before=off)
    got = arrivals_embeds(CLAN, [Person(bob, (ban,)), Person(cara, (strikes,))], {"#BOB"})
    assert text(got) == "\n".join(
        [
            "Check who joined",
            "TH17 **[Bob]** · banned from this server's clans",
            f"-# joined again {ts(EARLY)} · on this clan's CWL roster",
            "TH17 **[Cara]** · **4** strikes (3 are too many)",
            f"-# joined {ts(first)} · joined again between {ts(off, 'f')} and {ts(EARLY, 'f')}",
        ]
    )
