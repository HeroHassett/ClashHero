"""The posts of a push event (cogs/_push_embeds.py): made-up facts in, embeds out."""

import json
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import discord
import pytest

from clashhero.cogs import _push_embeds as posts
from clashhero.cogs._roster_views import md_name
from clashhero.cogs._war_embeds import SMALL_PHONE_WIDTH
from clashhero.repos.push_events import CwlRecord, OtherAccount, cwl_check_at
from clashhero.repos.push_rules import (
    COUNT,
    SKIP,
    Bracket,
    Entrant,
    Facts,
    Move,
    Part,
    PushEvent,
    blocked,
    evaluate,
    prize_text,
    resets,
)
from clashhero.utils.fmt import display_width, player_link, ts
from clashhero.utils.seasons import game_season
from clashhero.utils.style import embed_pages

SEASON = game_season(datetime(2026, 12, 10, tzinfo=UTC))  # Nov 30 – Dec 28, 2026
MID = datetime(2026, 12, 24, 5, tzinfo=UTC)
OVER = SEASON.end + timedelta(hours=2)
COLOR = discord.Color(0xD4AF37)
CLAN = posts.Clan("#CLAN", "Test *Clan*", "https://example.com/badge.png")


def money(n):
    return (Part("$", n * 100),)


PLACES = (
    Bracket(1, 1, money(50)),
    Bracket(2, 2, money(40)),
    Bracket(3, 3, money(30)),
    Bracket(4, 4, money(20)),
    Bracket(5, 10, money(10)),
)
RANKS = (
    Bracket(1, 100, money(25)),
    Bracket(1, 250, money(20)),
    Bracket(1, 500, money(15)),
    Bracket(1, 1000, money(10)),
)


def event(**kw):
    base = dict(
        id=1,
        guild_id=9,
        clan_tag="#CLAN",
        season=SEASON,
        days_required=14,
        clan_prizes=PLACES,
        rank_prizes=RANKS,
        channel_id=100,
        leaders_channel_id=200,
        cwl_check=False,
    )
    return PushEvent(**{**base, **kw})


def player(tag, name, rank, trophies, *, joined=None, left=None, **kw):
    """In the clan all season, or from ``joined`` / until ``left``."""
    moves = [Move(True, joined)] if joined else []
    moves += [Move(False, left)] if left else []
    base = dict(rank=rank, trophies=trophies, legend_one=rank is not None, in_clan=left is None)
    return Entrant(tag, name, tuple(moves), **{**base, **kw})


def facts(*players, as_of=MID, official=False, known_from=SEASON.start, known_until=None, **kw):
    return Facts(
        as_of, official, known_from, known_until or (as_of or MID) + timedelta(minutes=9), (), players, **kw
    )


ALICE = player("#A", "Alice", 219, 5414)
BOB = player("#B", "Bob", 551, 5333)
CARA = player("#C", "Cara", 1367, 5244)
LATE = player("#L", "Late", 300, 5400, joined=datetime(2026, 12, 21, tzinfo=UTC))  # 4 resets, 4 to come
GONE = player("#G", "Gone", 900, 5290, left=datetime(2026, 12, 23, tzinfo=UTC))
LOW = Entrant("#LOW", "Low League", in_clan=True, legend_one=False)
MISSED = Entrant("#M", "Unread", in_clan=True, legend_one=True)


def standings(ev, fx, now=MID + timedelta(hours=1)):
    return posts.standings_embed(ev, fx, evaluate(ev, fx), CLAN, color=COLOR, now=now)


def leaders(ev, fx, done, now=OVER):
    return posts.leaders_embed(ev, fx, done, CLAN, color=COLOR, now=now)


def results(ev, fx, done, now=OVER, **kw):
    return posts.results_embeds(ev, fx, done, CLAN, color=COLOR, now=now, **kw)


def checks(ev, fx, now, problems=(), warnings=(), old=None):
    done = evaluate(ev, fx)
    return posts.checks_embed(
        ev, fx, done, old=old, problems=problems, warnings=warnings, color=COLOR, now=now
    )


def table(embed):
    return embed.description.split("```")[1].strip("\n").split("\n")


def field(embed, name):
    return next((f.value for f in embed.fields if f.name.startswith(name)), None)


def text_of(embeds):
    embeds = embeds if isinstance(embeds, list) else [embeds]
    return "\n".join(
        x
        for e in embeds
        for x in (e.title, e.description, *(y for f in e.fields for y in (f.name, f.value)))
        if x
    )


# ------------------------------------------------------------------ the public standings


def test_standings_table_has_place_trophies_rank_days_and_prize():
    e = standings(event(), facts(BOB, ALICE, CARA))
    head, *rows = table(e)
    assert head.split() == ["#", "CUPS", "RANK", "DAY", "WIN", "NAME"]
    assert [r.split() for r in rows] == [
        ["1", "5414", "219", "24", "$70", "Alice"],  # $50 for 1st + $20 for the Top 250
        ["2", "5333", "551", "24", "$50", "Bob"],
        ["3", "5244", "1367", "24", "$30", "Cara"],
    ]
    assert e.author.name == "Test *Clan*" and e.author.icon_url == CLAN.badge_url
    assert "Nov 30 – Dec 28, 2026" in e.title
    assert ts(SEASON.end) in e.description and ts(MID, "f") in e.description


def test_standings_list_the_prizes_as_they_will_be_paid():
    nested = (Bracket(1, 10, money(10)), Bracket(1, 1, money(50)))
    e = standings(event(clan_prizes=nested), facts(ALICE))
    assert field(e, "Clan place").split("\n") == ["1st **$50**", "2nd–10th **$10** each"]
    assert field(e, "Global rank").split("\n") == [
        "Top 100 **$25** each",
        "101–250 **$20** each",
        "251–500 **$15** each",
        "501–1,000 **$10** each",
    ]
    one = standings(event(clan_prizes=(), rank_prizes=(Bracket(1, 1, money(99)),)), facts(ALICE))
    assert field(one, "Global rank") == "#1 **$99**"


def test_a_long_list_of_prizes_is_whole_as_far_as_discord_allows():
    many = tuple(Bracket(i, i, money(100 + i)) for i in range(1, 41))
    prizes = field(standings(event(clan_prizes=many), facts(ALICE)), "Clan place")
    assert "40th **$140**" in prizes and " more" not in prizes


def test_an_event_without_rank_prizes_leaves_out_the_rank_column():
    e = standings(event(rank_prizes=()), facts(ALICE, BOB))
    assert table(e)[0].split() == ["#", "CUPS", "DAY", "WIN", "NAME"]
    assert field(e, "Global rank") is None
    assert "add up" not in e.footer.text


def test_players_who_are_out_are_listed_with_the_reason_not_in_the_table():
    e = standings(event(), facts(ALICE, BOB, LATE, GONE, LOW, MISSED))
    assert [r.split()[-1] for r in table(e)[1:]] == ["Alice", "Bob"]
    out = field(e, "Not counted")
    assert "Not enough days in the clan: **Late** 8 at most" in out
    assert f"Not in the clan at the {ts(MID, 'd')} reset: **Gone**" in out
    rest = field(e, "No rank")
    assert "Not in Legend I: **Low League**" in rest
    assert "In Legend I, but not in the last ranking: **Unread**" in rest
    unknown = standings(event(), facts(ALICE, Entrant("#U", "New")))
    assert field(unknown, "No rank") == "Not read yet: **New**"  # so nobody claims to know their league


def test_many_skipped_players_are_named_as_far_as_there_is_room():
    skipped = [player(f"#S{i}", f"Skipped {i:02}", 500 + i, 5300 - i, decision=SKIP) for i in range(40)]
    out = field(standings(event(), facts(ALICE, *skipped)), "Not counted")
    assert "**Skipped 39**" in out  # one reason: it has all the room
    late = [player(f"#L{i}", f"Late {i:02}", 600 + i, 5200, joined=MID) for i in range(40)]
    out = field(standings(event(), facts(ALICE, *skipped, *late)), "Not counted")
    assert len(out) <= 1024 and out.count(" more") == 2


def test_someone_the_leaders_counted_is_named_without_the_reason():
    counted = player("#L", "Late", 300, 5400, joined=LATE.moves[0].at, decision=COUNT, reason="on holiday")
    e = standings(event(), facts(ALICE, counted, as_of=SEASON.end, official=True), OVER)
    assert "Counted by the leaders: **Late**" in e.description and "holiday" not in text_of(e)
    assert "Counted by" not in standings(event(), facts(ALICE)).description


def test_a_leaders_reason_never_shows_in_public():
    skipped = player("#B", "Bob", 551, 5333, decision=SKIP, reason="missed CWL hits on an alt", decided_by=77)
    ev = event()
    fx = facts(ALICE, skipped, as_of=SEASON.end, official=True)
    public = [standings(ev, fx, OVER), *posts.winners_embeds(ev, evaluate(ev, fx), CLAN, color=COLOR)]
    assert "missed CWL" not in text_of(public) and "77" not in text_of(public)
    assert "Skipped by the leaders: **Bob**" in field(public[0], "Not counted")


def test_an_undecided_player_keeps_their_place_and_shows_what_is_at_stake():
    # The bot began reading the clan on Dec 12, so Cara's first eleven resets can't be told.
    cara = player("#C", "Cara", 219, 5414, joined=datetime(2026, 12, 16, 12, tzinfo=UTC))
    dan = player("#D", "Dan", 1367, 5244)
    e = standings(event(), facts(cara, dan, known_from=LATE_START))
    assert table(e) == [
        "# CUPS RANK DAY WIN  NAME",
        "1 5414  219   8 *$70 Cara",
        "2 5244 1367  13  $40 Dan",
    ]
    # Escaped: a line that starts with a bare star would be a point of a list.
    assert "\n\\* Only if the leaders count them.\n" in e.description and "?" not in e.description


def test_a_clan_added_during_the_season_says_from_when_the_days_are_counted():
    e = standings(event(), facts(ALICE, known_from=LATE_START))
    note = f"-# Days are counted from {ts(LATE_START, 'd')}, when the bot started to read this clan."
    assert note in e.description.split("\n")
    e = standings(event(), facts(GONE, LOW, known_from=LATE_START))  # no table: nothing to explain
    assert "Nobody in the event qualifies so far." in e.description and "Days are" not in e.description


@pytest.mark.parametrize(
    "seen",
    [
        dict(known_from=OVER, known_until=OVER + timedelta(days=1)),
        dict(known_from=SEASON.start - timedelta(days=9), known_until=SEASON.start - timedelta(days=5)),
    ],
    ids=["added after the season", "not read since before it"],
)
def test_a_season_the_bot_never_saw_has_no_days(seen):
    """A 0 there would read as if nobody had been in the clan."""
    e = standings(event(), facts(ALICE, BOB, as_of=SEASON.end, official=True, **seen), OVER)
    assert table(e)[:2] == ["# CUPS RANK WIN  NAME", "1 5414  219 *$70 Alice"]
    assert "DAY" not in text_of(e) + e.footer.text and "Days are" not in e.description
    assert "-# The bot didn't read this clan that season, so it can't count days." in e.description


def test_before_the_first_standings_it_says_so_and_lists_the_players():
    first, second = resets(SEASON)[:2]
    e = standings(event(), facts(ALICE, BOB, as_of=None), SEASON.start - timedelta(days=2))
    assert "```" not in e.description
    assert ts(SEASON.start, "f") in e.description
    assert f"First standings after the {ts(first, 'f')} reset." in e.description
    assert "**Alice**, **Bob**" in field(e, "Players (2)")
    assert "DAY" not in e.footer.text  # there's no table to explain
    # Set up during the season: the next reset, also in the minutes it takes to count.
    for now, reset in ((first - timedelta(hours=1), first), (first + timedelta(minutes=4), first)):
        assert ts(reset, "f") in standings(event(), facts(ALICE, as_of=None), now).description
    late = standings(event(), facts(ALICE, as_of=None), first + timedelta(minutes=5))
    assert ts(second, "f") in late.description
    neither = standings(event(rank_prizes=()), facts(ALICE, as_of=None), SEASON.start)
    assert neither.footer.text is None


def test_after_the_season_no_places_or_prizes_until_the_official_ranking_is_in():
    fx = facts(ALICE, BOB, as_of=SEASON.end)
    e = standings(event(), fx, OVER)
    assert table(e)[0].split() == ["CUPS", "RANK", "DAY", "NAME"]
    assert "$70" not in e.description
    assert "season is over" in e.description and "final ranking" in e.description
    done = standings(event(), facts(ALICE, BOB, as_of=SEASON.end, official=True), OVER)
    assert table(done)[1].split() == ["1", "5414", "219", "28", "$70", "Alice"]
    assert "official ranking" in done.description


def test_posted_winners_are_linked_from_the_standings():
    ev = event(winners_channel_id=100, winners_message_id=555, posted="[]")
    e = standings(ev, facts(ALICE, as_of=SEASON.end, official=True), OVER)
    assert "https://discord.com/channels/9/100/555" in e.description


def rules(ev, now=MID):
    fx = facts(ALICE, as_of=None if now < SEASON.start + timedelta(days=1) else MID)
    points = field(standings(ev, fx, now), "Rules").split("\n")
    assert all(p.startswith("- ") for p in points)
    return [p[2:] for p in points]


def test_the_rules_list_all_a_player_has_to_know():
    assert rules(event(cwl_check=True), SEASON.start) == [
        "Places go by trophies when the season ends. Only Legend League I counts.",
        f"Be in the clan for **14** daily resets (05:00 UTC), and at the last one, {ts(SEASON.end, 'f')}.",
        f"New to the clan? Join before {ts(resets(SEASON)[-14], 'f')}, and ask a leader to add you.",
        "Players who don't qualify are skipped, and everyone below moves up a place.",
        "A missed attack in December's or January's CWL, on any of your accounts, can still cost a prize.",
        "Prizes are paid after January's CWL.",
        "The leaders have the final say and hand out the prizes.",
    ]


def test_the_rules_leave_out_what_doesnt_apply():
    assert rules(event(days_required=0, clan_prizes=()), SEASON.start) == [
        "Prizes go by global rank when the season ends. Only Legend League I counts.",
        f"Be in the clan at the season's last daily reset, {ts(SEASON.end, 'f')}.",
        "New to the clan? Ask a leader to add you.",
        "Players who don't qualify are skipped.",
        "The leaders have the final say and hand out the prizes.",
    ]
    checked = rules(event(cwl_check=True, cwl_sent=True))
    assert not [p for p in checked if "CWL" in p]  # over: it can't cost anyone a prize any more
    assert "for **1** daily reset (05:00 UTC)" in rules(event(days_required=1))[1]


def test_newcomers_read_until_when_joining_is_worth_it():
    last = resets(SEASON)[-14]
    for now, there in ((last - timedelta(minutes=1), True), (last, False), (OVER, False)):
        assert any("New to the clan?" in p for p in rules(event(), now)) is there


def test_without_a_number_of_days_newcomers_still_need_a_leader():
    """They only have to be there at the last reset, but nobody is in the event by themselves."""
    for now, there in ((SEASON.start, True), (SEASON.end - timedelta(minutes=1), True), (OVER, False)):
        points = rules(event(days_required=0), now)
        assert ("New to the clan? Ask a leader to add you." in points) is there


def test_the_rules_of_a_season_with_one_cwl():
    november = game_season(datetime(2026, 11, 10, tzinfo=UTC))
    points = rules(event(season=november, cwl_check=True))
    assert "A missed attack in December's CWL, on any of your accounts, can still cost a prize." in points
    assert "Prizes are paid after December's CWL." in points


def test_the_standings_say_how_to_look_up_a_player():
    """Not where only the leaders get an answer, nor before there are places."""
    hint = "`/pushevent place`"
    shown = standings(event(), facts(ALICE)).description
    assert shown.split("\n")[-1].startswith("-# ") and hint in shown.split("\n")[-1]
    assert hint not in standings(event(channel_id=200), facts(ALICE)).description
    assert hint not in text_of(standings(event(), facts(ALICE, as_of=None), SEASON.start))


def test_the_leaders_note_has_a_section_of_its_own():
    """In one field with the rules, the longest note would come close to Discord's limit."""
    e = standings(event(cwl_check=True, note="x" * 500), facts(ALICE, as_of=None), SEASON.start)
    names = [f.name for f in e.fields]
    assert names.index("Note from the leaders") == names.index("Rules") + 1
    assert field(e, "Note from the leaders") == "x" * 500 and "x" * 9 not in field(e, "Rules")
    assert field(standings(event(), facts(ALICE)), "Note from the leaders") is None


def test_moving_up_is_only_said_where_places_win_prizes():
    known = dict(known_from=LATE_START)
    e = standings(event(), facts(UNSURE, **known))
    assert text_of(e).count("everyone below moves up a place") == 1  # in the rules, and only there
    assert "moves up" in field(e, "Rules")
    ranks_only = event(clan_prizes=())
    e = standings(ranks_only, facts(UNSURE, **known))
    assert "Only if the leaders count them." in e.description and "moves up" not in text_of(e)
    _, fx, done = final(UNSURE, ev=ranks_only, **known)
    assert "moves up" not in text_of(leaders(ranks_only, fx, done))


def test_standings_only_say_what_applies():
    e = standings(event(), facts(ALICE, known_from=SEASON.start - timedelta(days=30)))
    assert "this clan" not in e.description
    assert e.footer.text.endswith("DAY: daily resets in the clan so far")
    assert "Nobody in the event qualifies so far." in standings(event(), facts(LATE)).description
    e = standings(event(), facts(LATE, LOW, as_of=SEASON.end, official=True), OVER)
    assert "Nobody in the event qualified." in e.description and "DAY" not in e.footer.text
    assert field(e, "No rank") == "Not in the game's final ranking: **Low League**"
    e = standings(event(), facts(ALICE, as_of=SEASON.end, official=True), OVER)
    assert e.footer.text.endswith("DAY: daily resets in the clan")
    moved = event(channel_id=300, winners_channel_id=100, winners_message_id=555, posted="[]")
    e = standings(moved, facts(ALICE, as_of=SEASON.end, official=True), OVER)
    assert "https://discord.com/channels/9/100/555" in e.description


def test_the_same_facts_make_the_same_post():
    args = (event(), facts(ALICE, BOB, LATE))
    first = standings(*args, now=MID + timedelta(minutes=10)).to_dict()
    assert first == standings(*args, now=MID + timedelta(hours=20)).to_dict()


@pytest.mark.parametrize("ranks", [RANKS, ()])
def test_the_table_fits_a_phone_and_the_embed_fits_discord(ranks):
    big = [
        player(f"#P{i}", f"{'MW' * 6}{i:03}", 9000 + i * 40, 5200 - i, joined=SEASON.start) for i in range(75)
    ]
    long_note = "x" * 500
    prizes = tuple(Bracket(i, i, (Part("$", 1000000), Part(text="Gold Pass"))) for i in range(1, 30))
    ev = event(note=long_note, cwl_check=True, clan_prizes=prizes, rank_prizes=ranks)
    e = standings(ev, facts(*big, *[Entrant(f"#N{i}", "N" * 15) for i in range(40)]))
    assert all(display_width(r) <= SMALL_PHONE_WIDTH for r in table(e))
    assert len(e) <= 6000 and len(e.description) <= 4096
    assert all(len(f.value) <= 1024 for f in e.fields)


# Long, wide letters, emoji at both ends, right to left, font letters, short.
NAMES = ("HeroicWarrior12", "漢字漢字漢字漢字漢字", "⚡MR TESTER⚡", "محارب الصحراء", "𝓕𝓪𝓷𝓬𝔂 𝓝𝓪𝓶𝓮 𝓗𝓮𝓻𝓮", "Al")


@pytest.mark.parametrize("players", [4, 40])
@pytest.mark.parametrize("rank", [100, 12000])
@pytest.mark.parametrize(
    "prize", [money(1000), (Part("€", 5000),), (Part(text="Gold Pass"),)], ids=prize_text
)
def test_the_whole_table_fits_a_small_phone(prize, rank, players):
    """At 375 points a wider line wraps, and the name lands under the row it belongs to."""
    unsure = dict(joined=datetime(2026, 12, 19, tzinfo=UTC))
    many = [
        player(f"#P{i}", NAMES[i % len(NAMES)], rank + i, 5400 - i, **(unsure if i == 1 else {}))
        for i in range(players)
    ]
    ev = event(clan_prizes=(Bracket(1, players, prize),))
    head, *rows = table(standings(ev, facts(*many, known_from=LATE_START)))
    assert len(rows) == players and all(display_width(r) <= SMALL_PHONE_WIDTH for r in (head, *rows))
    assert head.split() == ["#", "CUPS", "RANK", "DAY", "WIN", "NAME"]
    assert " HeroicW" in rows[0]  # 9 columns with the cut, or 8 where an amount needs one more
    assert " *" in rows[1] and "*" not in rows[0]


def test_the_longest_prize_leaves_room_for_the_names():
    unsure = dict(joined=datetime(2026, 12, 19, tzinfo=UTC))
    crowd = [player(f"#P{i}", "HeroicWarrior", 120000 + i, 5200 - i, **unsure) for i in range(12)]
    for prize in ((Part("USD", 1_250_000), Part(text="Gold Pass")), (Part("USD", 125_000_000),)):
        ev = event(clan_prizes=(Bracket(1, 1, prize),))
        rows = table(standings(ev, facts(*crowd, known_from=LATE_START)))
        assert all(display_width(r) <= SMALL_PHONE_WIDTH for r in rows) and " Her" in rows[1]


def test_names_cant_break_the_layout():
    odd = player("#A", "**`x`**\u202e_y_", 219, 5414)
    e = standings(event(), facts(odd, player("#G", "||z||", 900, 5290, left=MID - timedelta(days=1))))
    assert e.description.count("```") == 2
    assert "\u202e" not in text_of(e)
    assert "||z||" not in field(e, "Not counted")


def test_a_prize_that_isnt_money_is_shown_as_typed():
    ev = event(clan_prizes=(Bracket(1, 1, (Part("$", 5000), Part(text="Gold *Pass*"))),), rank_prizes=())
    e = standings(ev, facts(ALICE))
    assert field(e, "Clan place") == r"1st **$50 + Gold \*Pass\***"
    assert table(e)[1].split()[3].startswith("$50")


def test_a_prize_cant_hide_where_its_links_lead():
    links = Part(text="[Gold](https://a.example) [Pass](https://b.example)")
    ev = event(clan_prizes=(Bracket(1, 1, (links,)),), rank_prizes=())
    *_, done = final(ALICE, ev=ev)
    assert "](" not in field(standings(ev, facts(ALICE)), "Clan place")
    moved = posts.winners_changes(
        json.dumps([{"tag": "#Z", "name": "Zed", "place": 1, "prize": links.text}]), done
    )
    assert moved and not [line for line in moved if "](" in line]


def test_an_amount_gives_up_its_commas_before_its_digits():
    big = event(clan_prizes=(Bracket(1, 1, (Part("$", 1_250_000),)),), rank_prizes=())
    crowd = [player(f"#P{i}", f"P{i}", 12000 + i, 5200 - i) for i in range(12)]
    assert " $12,500 P0" in table(standings(big, facts(*crowd)))[1]  # there's room
    coded = event(clan_prizes=(Bracket(1, 1, (Part("USD", 125_000),)),), rank_prizes=())
    assert " 1,250 USD P0" in table(standings(coded, facts(*crowd)))[1]
    ranked = event(clan_prizes=big.clan_prizes)
    assert " $12500 P0" in table(standings(ranked, facts(*crowd)))[1]


def test_a_prize_that_doesnt_fit_shows_that_there_is_more():
    """A bare "$1000" would be less than the player wins."""
    gold = Part(text="Gold Pass")
    small = [player(f"#P{i}", "HeroicWarrior", 2000 + i, 5400 - i) for i in range(3)]
    large = [player(f"#P{i}", "HeroicWarrior", 12000 + i, 5200 - i) for i in range(12)]
    for prize, in_small, in_large in (
        ((*money(5), Part(text="TV")), "$5 + TV", "$5+"),  # all of it where there's room
        ((*money(500), gold), "$500+", "$500+"),
        ((*money(1000), gold), "$1,000+", "$1000+"),
        ((*money(1000), Part("€", 500)), "$1,000+", "$1000+"),
        ((*money(12500), gold), "$12500+", "$12500+"),
        ((Part("USD", 1_250_000), gold), "12500 USD+", "12500 USD+"),
    ):
        ev = event(clan_prizes=(Bracket(1, 1, prize),))
        for crowd, shown in ((small, in_small), (large, in_large)):
            rows = table(standings(ev, facts(*crowd)))
            assert re.search(r" 24 +(.+) Her", rows[1])[1] == shown
            assert all(display_width(r) <= SMALL_PHONE_WIDTH for r in rows)


def test_no_amount_is_cut():
    """Its start would read as another amount. A cut name is still a name."""
    unsure = dict(joined=datetime(2026, 12, 19, tzinfo=UTC))
    crowd = [player(f"#P{i}", "HeroicWarrior", 12000 + i, 5200 - i, **unsure) for i in range(12)]
    gold = Part(text="Gold Pass")
    for prize, shown in (
        (money(12500), "*$12500 Heroic… "),
        ((*money(12500), gold), "*$12500+ Heroi… "),
        ((Part(text="TV"), *money(12500)), "*TV … HeroicWa… "),
    ):
        e = standings(event(clan_prizes=(Bracket(1, 1, prize),)), facts(*crowd, known_from=LATE_START))
        assert shown in table(e)[1] + " " and all(display_width(r) <= SMALL_PHONE_WIDTH for r in table(e))


# ------------------------------------------------------------------ the winners


def final(*players, ev=None, **kw):
    ev = ev or event()
    fx = facts(*players, as_of=SEASON.end, official=True, **kw)
    return ev, fx, evaluate(ev, fx)


def linked(name, tag):
    return f"**[{name}]({player_link(tag)})**"


def test_winners_post_names_place_trophies_rank_and_prize():
    ev, _, done = final(ALICE, BOB, CARA, LATE, ev=event(cwl_check=True))
    (e,) = posts.winners_embeds(ev, done, CLAN, color=COLOR)
    assert "winners" in e.title and "Nov 30 – Dec 28, 2026" in e.title
    hello, winners, cwl = e.description.split("\n\n")  # gaps, so neither text belongs to a winner
    assert hello == "Congratulations to the winners, and thank you to everyone who pushed!"
    assert winners.split("\n")[:2] == [
        f"🥇 {linked('Alice', '#A')} · **$70** ($50 + $20)",
        "-# 🏆 5,414 · global #219 · #A",
    ]
    assert "Late" not in winners
    assert cwl.endswith("can still cost a prize.\nPrizes are paid after January's CWL.")


def test_only_a_prize_from_place_and_rank_shows_its_two_parts():
    ranked, placed = player("#R", "Rose", 900, 5250), player("#D", "Dan", 1500, 5200)
    ev, _, done = final(ALICE, ranked, placed, ev=event(clan_prizes=(PLACES[0], PLACES[2])))
    (e,) = posts.winners_embeds(ev, done, CLAN, color=COLOR)
    assert [x.partition(" · ")[2] for x in e.description.split("\n") if "](https://" in x] == [
        "**$70** ($50 + $20)",  # first in the clan and in the global top 250
        "**$10**",  # in the global top 1,000, but there's nothing for 2nd place
        "**$30**",  # 3rd place only
    ]


def test_the_two_parts_are_only_shown_where_they_were_added_up():
    """Or "Gold Pass + $20 (Gold Pass + $20)" would say the same twice."""
    gold = Part(text="Gold Pass")
    for prize, shown in (
        ((gold,), "**Gold Pass + $20**"),
        ((Part("€", 50000),), "**€500 + $20**"),
        ((gold, *money(50)), "**Gold Pass + $70** (Gold Pass + $50 + $20)"),
    ):
        ev, fx, done = final(ALICE, ev=event(clan_prizes=(Bracket(1, 1, prize),)))
        public = posts.winners_embeds(ev, done, CLAN, color=COLOR)
        for view in (public, leaders(ev, fx, done), results(ev, fx, done)):
            (line,) = [x for x in text_of(view).split("\n") if linked("Alice", "#A") in x]
            assert line.partition(" · ")[2] == shown


def test_a_rank_prize_below_the_paid_places_is_in_the_winners_post():
    many = [player(f"#P{i}", f"P{i}", 600 + i, 5400 - i) for i in range(12)]
    ev, _, done = final(*many)
    (e,) = posts.winners_embeds(ev, done, CLAN, color=COLOR)
    assert "12th" in e.description and linked("P11", "#P11") in e.description


def test_no_winner_is_ever_cut_from_the_winners_post():
    many = [player(f"#PPPPPPPP{i}", f"_{'W' * 13}{i:02}_", 100 + i, 5400 - i) for i in range(75)]
    ev, _, done = final(*many, ev=event(cwl_check=True, clan_prizes=(Bracket(1, 50, money(1000)),)))
    embeds = posts.winners_embeds(ev, done, CLAN, color=COLOR)
    assert sum(len(e) for e in embeds) <= 6000 and len(embeds) <= 10
    text = text_of(embeds)
    assert all(f"{'W' * 13}{i:02}" in text for i in range(75))
    assert "January" in text


def test_no_winners_says_so():
    ev, _, done = final(LATE, ev=event(cwl_check=True))
    (e,) = posts.winners_embeds(ev, done, CLAN, color=COLOR)
    assert e.description == "Nobody who qualifies finished on a prize."  # and no CWL can change that


def test_public_posts_never_name_a_discord_user():
    alice = player("#A", "Alice", 219, 5414, linked_to=42)
    skipped = player("#B", "Bob", 551, 5333, linked_to=43, decision=SKIP, decided_by=77)
    ev, fx, done = final(alice, skipped)
    assert "<@" not in text_of([standings(ev, fx, OVER), *posts.winners_embeds(ev, done, CLAN, color=COLOR)])


def test_the_winners_are_who_gets_a_prize_with_medals_for_the_first_three():
    dan, eve = player("#D", "Dan", 1500, 5200), player("#E", "Eve", 1600, 5100)
    ev, _, done = final(ALICE, BOB, CARA, dan, eve, ev=event(clan_prizes=PLACES[:4], rank_prizes=()))
    (e,) = posts.winners_embeds(ev, done, CLAN, color=COLOR)
    winners = e.description.split("\n\n")[1]
    assert [x for x in winners.split("\n") if not x.startswith("-#")] == [
        f"🥇 {linked('Alice', '#A')} · **$50**",
        f"🥈 {linked('Bob', '#B')} · **$40**",
        f"🥉 {linked('Cara', '#C')} · **$30**",
        f"**4th** {linked('Dan', '#D')} · **$20**",
    ]
    assert "Eve" not in posts.winners_json(done)


def test_a_long_winners_post_drops_the_links_before_it_joins_two_lines():
    """Two short lines read better on a phone than one long one."""
    many = [player(f"#PPPPPPPP{i}", f"Warrior{i:02}", 100 + i, 5400 - i) for i in range(50)]
    prizes = dict(clan_prizes=(Bracket(1, 50, money(10)),))
    ev, _, done = final(*many[:20], ev=event(**prizes))
    assert text_of(posts.winners_embeds(ev, done, CLAN, color=COLOR)).count("](https://") == 20
    ev, _, done = final(*many, ev=event(**prizes))
    text = text_of(posts.winners_embeds(ev, done, CLAN, color=COLOR))
    assert "](https://" not in text
    assert "**50th** **Warrior49** · **$30** ($10 + $20)\n-# 🏆 5,351 · global #149 · #PPPPPPPP49" in text


def test_a_long_winners_post_still_says_each_place_and_prize():
    for extra in ((), (Part(text="a signed poster"),)):  # one line per winner, then the shortest one
        many = [player(f"#PPPPPPPP{i}", f"{'W' * 13}{i:02}", 100 + i, 5400 - i) for i in range(75)]
        prizes = tuple(Bracket(i, i, (*money(1000 + i), *extra)) for i in range(1, 76))
        ev, _, done = final(*many, ev=event(clan_prizes=prizes, rank_prizes=()))
        embeds = posts.winners_embeds(ev, done, CLAN, color=COLOR)
        hello, gap, *lines = "\n".join(e.description for e in embeds).split("\n")
        assert hello.startswith("Congratulations") and not gap and len(lines) == 75
        for i, line in enumerate(lines[3:], 4):
            assert line.strip("*").startswith(posts.ordinal(i)) and f"${1000 + i:,}" in line, line


def test_a_long_winners_post_drops_the_finishes_before_it_cuts_a_prize():
    many = [player(f"#PPPPPPPP{i}", f"Warrior{i:02}", 900 + i, 5400 - i) for i in range(50)]
    prize = (*money(10), Part(text="Discord Nitro for one month"), Part(text="a custom role in our Discord"))
    ranks = (Bracket(1, 1000, (*money(5), Part(text="Gold Pass"))),)
    ev, _, done = final(*many, ev=event(clan_prizes=(Bracket(1, 50, prize),), rank_prizes=ranks))
    text = text_of(posts.winners_embeds(ev, done, CLAN, color=COLOR))
    assert "5,400" not in text  # all of it wouldn't fit
    assert text.count("a custom role in our Discord + Gold Pass") == 50, text[:300]


def test_the_winners_fit_one_message_whatever_the_prizes():
    many = [player(f"#PPPPPPPP{i}", f"{'_' * 13}{i:02}", 100 + i, 5400 - i) for i in range(75)]
    for thing in ("a signed poster of the whole clan " * 9, "_*" * 150):
        prize = (Part(text=thing),)
        prizes = dict(clan_prizes=(Bracket(1, 50, prize),), rank_prizes=(Bracket(1, 1000, prize),))
        ev, _, done = final(*many, ev=event(cwl_check=True, winners_changed_at=OVER, **prizes))
        embeds = posts.winners_embeds(ev, done, CLAN, color=COLOR)
        assert sum(len(e) for e in embeds) <= 5800 and "75th " in embeds[-1].description


def test_a_changed_list_of_winners_says_so():
    ev, _, done = final(ALICE)
    assert "Updated" not in text_of(posts.winners_embeds(ev, done, CLAN, color=COLOR))
    ev = event(winners_changed_at=OVER)
    (e,) = posts.winners_embeds(ev, done, CLAN, color=COLOR)
    assert e.description.endswith(f"\n\n-# Updated {ts(OVER, 'f')}")


def test_the_winners_stop_warning_about_a_cwl_that_was_checked():
    ev, _, done = final(ALICE, ev=event(cwl_check=True, cwl_sent=True))
    assert "CWL" not in text_of(posts.winners_embeds(ev, done, CLAN, color=COLOR))


# ------------------------------------------------------------------ the leaders' views

UNSURE = player("#U", "Unsure", 700, 5350, joined=datetime(2026, 12, 19, tzinfo=UTC))
LATE_START = datetime(2026, 12, 12, tzinfo=UTC)


def test_leaders_post_adds_up_the_total_and_names_who_to_decide():
    alice = player("#A", "Alice", 219, 5414, linked_to=42)
    ev, fx, done = final(alice, UNSURE, CARA, GONE, LOW, known_from=LATE_START)
    e = leaders(ev, fx, done)
    text = text_of(e)
    assert "<@42>" in text and "**$70** ($50 + $20)" in text
    first, last = (ts(datetime(2026, 12, day, 5, tzinfo=UTC), "d") for day in (1, 11))
    assert field(e, "Undecided (1)").split("\n") == [
        f"The bot wasn't reading the clan at 11 daily resets: {first} – {last}.",
        "Ask the players or another leader: `/clan history` doesn't know either.",
        f"{linked('Unsure', '#U')} · would be 2nd, **$50**",
        "10 days seen, 11 not known, 14 needed",
        "-# 5,350 · global #700 · #U",
    ]


def test_the_leaders_post_starts_with_what_to_do_now():
    def steps(*players, **kw):
        ev, fx, done = final(*players, ev=event(cwl_check=True, **kw), known_from=LATE_START)
        first, *_ = leaders(ev, fx, done).fields
        assert first.name == "Next"
        return first.value.split("\n")

    decide = "Decide on the undecided players with `/pushevent decide`."
    pay = f"Pay after January's CWL check in <#200> on {ts(cwl_check_at(SEASON), 'D')}."
    assert steps(ALICE) == ["1. Check the winners, then post them from `/pushevent results`.", f"2. {pay}"]
    post = "Post the winners from `/pushevent results`."
    assert steps(ALICE, UNSURE) == [f"1. {decide}", f"2. {post}", f"3. {pay}"]
    assert steps(GONE) == ["`/pushevent results` can post that nobody won."]

    posted = dict(posted=posts.winners_json(final(ALICE)[2]), winners_channel_id=100, winners_message_id=55)
    url = "https://discord.com/channels/9/100/55"
    update = f"Press **Update winners** in `/pushevent results` to change [their post]({url})."
    assert steps(ALICE, UNSURE, **posted) == [f"1. {decide}", f"2. {update}", f"3. {pay}"]
    assert steps(ALICE, BOB, **posted) == [f"1. {update}", f"2. {pay}"]
    assert steps(ALICE, **posted) == [f"[The winners]({url}) are posted.", pay]  # nothing to do but wait


def as_read(line):
    """A line as somebody reads it, without the Markdown."""
    times = {"d": "12/28/2026", "D": "December 28, 2026", "f": "December 28, 2026 at 12:00 AM"}
    line = re.sub(r"<t:\d+:(\w)>", lambda m: times[m[1]], line)
    line = re.sub(r"<[@#]\d+>", "@leaders-only", re.sub(r"\[([^]]+)\]\(\S+\)", r"\1", line))
    return re.sub(r"[*`]|^-# ", "", line)


def test_no_line_of_the_leaders_post_takes_three_on_a_phone():
    """At 375 points a line of normal text holds about 40 letters."""
    alice = player("#PPPPPPPPP", "HeroicWarrior12", 219, 5414, linked_to=10**18)
    skipped = player("#S", "HeroicWarrior14", 650, 5340, decision=SKIP, decided_by=10**18, decided_at=OVER)
    everyone = (alice, UNSURE, BOB, CARA, LATE, GONE, LOW, skipped, player("#D", "Dan", None, None))
    known = dict(others=(player("#F", "HeroicWarrior15", 600, 5320),), dropped=("#D",))
    again = event(results_changed_at=OVER, results_before="[]")
    posted = event(cwl_check=True, posted="[]", winners_channel_id=100, winners_message_id=55)
    for ev in (event(cwl_check=True), again, posted):
        for seen in (dict(known_from=LATE_START), dict(known_until=SEASON.end - timedelta(hours=1))):
            _, fx, done = final(*everyone, ev=ev, **seen, **known)
            e = leaders(ev, fx, done)
            lines = [x for text in (e.description, *(f.value for f in e.fields)) for x in text.split("\n")]
            assert [x for x in lines if display_width(as_read(x)) > 80] == []


def test_a_player_in_the_leaders_views_is_never_split_in_two():
    """Neither between two sections nor where a long list is cut."""
    many = [player(f"#P{i}", f"{'W' * 12}{i:02}", 100 + i, 5400 - i, linked_to=10**18) for i in range(75)]
    ev, fx, done = final(*many, ev=event(clan_prizes=(Bracket(1, 75, money(10)),)))
    post = leaders(ev, fx, done)
    assert re.search(r"\n… \d+ more$", post.fields[-1].value)
    for e in (post, *results(ev, fx, done)):
        for f in e.fields:
            if f.name != "Next":  # everyone wins, so all the others hold winners
                lines = [x for x in f.value.split("\n") if not x.startswith("… ")]
                assert [x.startswith("-# ") for x in lines] == [False, True] * (len(lines) // 2)


def test_a_long_list_of_winners_reads_as_one():
    """Their links fill more than a field, and a second heading would look like another list."""
    many = [player(f"#P{i}", f"Player {i}", 100 + i, 5400 - i, linked_to=10**18) for i in range(9)]
    ev, fx, done = final(*many, LATE)
    for e in (leaders(ev, fx, done), *results(ev, fx, done)):
        names = [f.name for f in e.fields if f.name != "Next"]
        assert names == ["Winners (9)", "\u200b", "Not counted (1)"]


def test_leaders_can_open_the_profile_of_whoever_they_have_to_look_at():
    """Who gets a prize, who to decide on, and who may be missing by mistake."""
    ev, fx, done = final(
        *(ALICE, UNSURE, CARA, player("#D", "Dan", None, None)),
        known_from=LATE_START,
        others=(player("#F", "Fay", 600, 5320),),
        dropped=("#D",),
    )
    for view in (leaders(ev, fx, done), results(ev, fx, done)):
        text = text_of(view)
        for name, tag in (("Alice", "#A"), ("Unsure", "#U"), ("Fay", "#F"), ("Dan", "#D")):
            assert linked(name, tag) in text, name


def test_the_links_to_the_profiles_never_cost_a_name_or_a_message():
    many = [
        player(f"#PPPPPP{i}", f"{'W' * 12}{i}", 100 + i, 5400 - i, linked_to=10**18) for i in range(10, 50)
    ]
    ev, fx, done = final(*many, ev=event(clan_prizes=(Bracket(1, 40, money(10)),)))
    post, private = leaders(ev, fx, done), results(ev, fx, done)
    assert len(embed_pages(private)) == 1
    for view in (post, private):
        text = text_of(view)
        assert all(p.name in text for p in many) and "](https://" not in text


def test_the_warning_with_more_names_says_where_they_all_are():
    forgotten = [player(f"#F{i}", f"Forgotten {i}", 600 + i, 5300 - i) for i in range(4)]
    for n, told in ((3, False), (4, True)):
        ev, fx, done = final(ALICE, others=forgotten[:n])
        next_steps = field(leaders(ev, fx, done), "Next")
        assert next_steps.endswith("\nThe full lists are in `/pushevent results`.") is told


def test_leaders_are_told_which_days_the_bot_cant_know():
    """They have to ask someone, and an outage is in no list of joins and leaves."""

    def at(day, hour):
        return datetime(2026, 12, day, hour, tzinfo=UTC)

    def reset(day):
        return ts(at(day, 5), "d")

    def asked(*players, off, **kw):
        """The first line, with the bot off from 04:00 to 06:00 on those days."""
        ev, fx, _ = final(*players, **kw)
        fx = replace(fx, gaps=tuple((at(day, 4), at(day, 6)) for day in off))
        return field(leaders(ev, fx, evaluate(ev, fx)), "Undecided (").split("\n")[0]

    # Seen for the first time after the outage: they may have joined before the reset.
    line = asked(player("#J", "Joined", 219, 5414, joined=at(15, 6)), CARA, off=(15,))
    assert line == f"The bot wasn't reading the clan at 1 daily reset: {reset(15)}."
    line = asked(UNSURE, CARA, off=(14, 16, 17), known_from=LATE_START)
    when = f"{reset(1)} – {reset(11)}, {reset(14)}, {reset(16)} – {reset(17)}"
    assert line.endswith(f"at 14 daily resets: {when}.")


def test_undecided_because_of_the_last_reset_says_so_with_every_number():
    def undecided(**kw):
        ev, fx, done = final(ALICE, known_until=SEASON.end - timedelta(hours=1), ev=event(**kw))
        return field(leaders(ev, fx, done), "Undecided (1)").split("\n")

    unread, _, _, why, _ = undecided()
    assert unread.endswith(f"at 1 daily reset: {ts(SEASON.end, 'd')}.")
    assert why == "Last reset not known · 27 days seen, 1 not known, 14 needed"
    assert undecided(days_required=0)[3] == "Last reset not known · 27 days seen, 1 not known"


def test_leaders_are_only_asked_to_decide_what_changes_a_prize():
    def post(*prizes, **kw):
        ev = event(clan_prizes=prizes, rank_prizes=(), **kw)
        ev, fx, done = final(ALICE, UNSURE, player("#C", "Cara", 900, 5000), known_from=LATE_START, ev=ev)
        return leaders(ev, fx, done)

    first = post(Bracket(1, 1, money(50)))
    note, who = field(first, "Undecided (1)").split("\n")[:2]
    assert note == "Whether they count or not, the same players win the same prizes."
    assert who == f"{linked('Unsure', '#U')} · would be 2nd, no prize"
    assert "decide" not in field(first, "Next")
    third = post(Bracket(3, 3, money(50)))
    assert "same prizes" not in field(third, "Undecided (1)") and "decide" in field(third, "Next")


def test_during_the_season_a_player_can_only_be_skipped():
    ev, fx = event(), facts(ALICE, UNSURE, known_from=LATE_START)
    text = text_of(results(ev, fx, evaluate(ev, fx), MID + timedelta(hours=1)))
    assert "Skip them with `/pushevent decide`, or count them once the season is over." in text


def test_the_results_say_how_to_decide_once():
    known = dict(known_from=LATE_START)
    for official in (False, True):  # the season is over, but the game's ranking isn't in; and once it is
        fx = facts(ALICE, UNSURE, as_of=SEASON.end, official=official, **known)
        assert text_of(results(event(), fx, evaluate(event(), fx))).count("`/pushevent decide`") == 1


def test_a_star_is_only_for_a_prize_that_isnt_sure():
    ev = event(clan_prizes=PLACES[:1], rank_prizes=())
    e = standings(ev, facts(ALICE, UNSURE, known_from=LATE_START))
    assert table(e)[2].split()[3:] == ["–", "Unsure"] and "Only if the leaders" not in e.description


def test_leaders_post_says_where_everyone_finished():
    ev = event(clan_prizes=PLACES[:1], rank_prizes=())
    _, fx, done = final(ALICE, BOB, CARA, LATE, GONE, LOW, ev=ev)
    e = leaders(ev, fx, done)
    alice = linked("Alice", "#A")
    assert field(e, "Winners (1)") == f"**1st** {alice} · **$50**\n-# 5,414 · global #219 · #A"
    assert field(e, "No prize (2)").split("\n") == [
        "**2nd** **Bob**",
        "-# 5,333 · global #551 · #B",
        "**3rd** **Cara**",
        "-# 5,244 · global #1,367 · #C",
    ]
    assert field(e, "Not counted (2)").split("\n") == [
        "**Late** · 8 of 14 days",
        "-# 5,400 · global #300 · #L",
        f"**Gone** · not in the clan at the {ts(SEASON.end, 'd')} reset",
        "-# 5,290 · global #900 · #G",
    ]
    assert field(e, "No rank (1)") == "Not in the game's final ranking: **Low League**"
    assert "full lists" not in field(e, "Next")


def test_leaders_post_fits_one_embed_however_many_players():
    """It's one message, edited in place. The longest lists are cut, and it says where they're whole."""

    def named(i, rank, **kw):
        name = f"_{'W' * 13}{i:02}_"
        kw.update(linked_to=10**18 + i, link_verified=True)
        return player(f"#PPPPPPPP{i:02}", name, rank, rank and 5400 - i, **kw)

    for paid, whole in ((10, True), (50, False)):
        many = [named(i, 100 + i) for i in range(50)]
        many += [named(i, 100 + i, left=datetime(2026, 12, 23, tzinfo=UTC)) for i in range(50, 60)]
        many += [named(i, None) for i in range(60, 75)]
        prizes = (Bracket(1, paid, money(1000)),) if paid else ()
        ev, fx, done = final(*many, ev=event(clan_prizes=prizes, rank_prizes=RANKS[:1]))
        e = leaders(ev, fx, done)
        assert len(e) <= 6000 and len(e.fields) <= 25 and all(len(f.value) <= 1024 for f in e.fields)
        text = text_of(e)
        assert "**1st**" in text and "Not counted (10)" in text and "No rank (15)" in text
        assert (" more" not in text) == ("full lists" not in field(e, "Next")) == whole


def test_leaders_total_leaves_out_the_undecided():
    ev, fx, done = final(ALICE, UNSURE, CARA, known_from=LATE_START)
    text = text_of(leaders(ev, fx, done))
    # Alice $70 + Cara $30; Unsure's $50 only if they're counted.
    assert "**$100** to 2 players, plus 1 undecided." in text


def test_nobody_wins():
    ev, fx, done = final(LATE)
    e = leaders(ev, fx, done)
    assert "Nobody wins a prize." in e.description
    assert field(e, "Next") == "`/pushevent results` can post that nobody won."
    ev, fx, done = final(UNSURE, known_from=LATE_START)
    assert "No winners yet, plus 1 undecided." in leaders(ev, fx, done).description


def test_leaders_are_told_when_to_pay():
    def next_step(now=OVER, *players, **kw):
        ev, fx, done = final(*(players or (ALICE,)), ev=event(**kw))
        assert text_of(results(ev, fx, done, now)).count("Pay after") == (
            field(leaders(ev, fx, done, now), "Next").count("Pay after")
        )
        return field(leaders(ev, fx, done, now), "Next")

    checked = f"Pay after January's CWL check in <#200> on {ts(cwl_check_at(SEASON), 'D')}."
    assert checked in next_step(cwl_check=True)
    assert "Pay" not in next_step(cwl_check=True, cwl_sent=True)
    assert "Pay" not in next_step(OVER, LATE, cwl_check=True)  # there's nobody to pay
    # Without that check, the game may still correct its ranking for a while.
    settled = SEASON.end + timedelta(days=2)
    assert f"Pay after {ts(settled, 'D')}: the game can still correct its ranking." in next_step()
    assert "Pay" not in next_step(settled)
    mid = facts(ALICE)
    assert "Pay" not in text_of(results(event(), mid, evaluate(event(), mid), MID + timedelta(hours=1)))


def test_results_explain_every_player():
    counted = player(
        "#B", "Bob", 551, 5333, decision=COUNT, reason="was on holiday", decided_by=77, decided_at=OVER
    )
    skipped = player(
        "#S", "Skip", 560, 5330, decision=SKIP, reason="missed CWL", decided_by=78, decided_at=OVER
    )
    ev, fx, done = final(ALICE, counted, skipped, LATE, GONE, LOW)
    text = text_of(results(ev, fx, done))
    assert "was on holiday" in text and "<@77>" in text
    assert "missed CWL" in text and "<@78>" in text
    assert "**Late**" in text and "8 of 14 days" in text
    assert "**Low League**" in text


def test_leaders_are_warned_about_a_member_on_a_prize_place_who_isnt_in_the_event():
    ev, fx, done = final(ALICE, CARA, others=(BOB,))
    for head in (leaders(ev, fx, done).description, results(ev, fx, done)[0].description):
        who = f"{linked('Bob', '#B')} (would be 2nd, **$50**)"
        assert f"⚠️ Not in the event, but on a prize place: {who}.\n" in head
        # The tag, because by name only someone who is still in the clan can be added.
        assert "\nIf they should count, add them with `/pushevent add`: #B" in head


def test_the_warning_names_three_and_counts_the_others():
    forgotten = [player(f"#F{i}", f"Forgotten {i}", 600 + i, 5300 - i) for i in range(5)]
    ev, fx, done = final(ALICE, others=forgotten)
    head = leaders(ev, fx, done).description
    first, second, third = [linked(f"Forgotten {i}", f"#F{i}") for i in range(3)]
    assert f"{first} (would be 2nd, **$50**), {second} (would be 3rd, **$40**)" in head
    assert f"{third} (would be 4th, **$30**) and 2 more.\n" in head and "Forgotten 3" not in head
    assert head.endswith("add them with `/pushevent add`: #F0, #F1, #F2")


def not_in_the_event(ev, fx, done):
    """The lines about the clan's other players in ``/pushevent results``, without their numbers."""
    value = next(f.value for e in results(ev, fx, done) for f in e.fields if "not in the event" in f.name)
    return [x for x in value.split("\n") if not x.startswith("-# ")]


def test_nobody_is_promised_the_prize_of_someone_ahead():
    """Three prizes and one place taken: with everyone added, the last two win nothing."""
    forgotten = [player(f"#F{i}", f"Forgotten {i}", 2000 + i, 5300 - i) for i in range(4)]
    ev, fx, done = final(ALICE, others=forgotten, ev=event(clan_prizes=PLACES[:3]))
    for head in (leaders(ev, fx, done).description, results(ev, fx, done)[0].description):
        who = f"{linked('Forgotten 0', '#F0')} (would be 2nd, **$40**) and "
        assert f"prize place: {who}{linked('Forgotten 1', '#F1')} (would be 3rd, **$30**).\n" in head
        assert "/pushevent add`: #F0, #F1" in head and "#F2" not in head
    assert not_in_the_event(ev, fx, done)[:4] == [
        "**Forgotten 0** · would be 2nd, **$40**",
        "**Forgotten 1** · would be 3rd, **$30**",
        "**Forgotten 2** · would be 4th, no prize",
        "**Forgotten 3** · would be 5th, no prize",
    ]


def test_the_results_say_who_would_win_if_those_ahead_of_them_stay_out():
    """Leaders may have left those out on purpose, and forgotten somebody below them."""
    forgotten = [player(f"#F{i}", f"Forgotten {i}", 2000 + i, 5300 - i) for i in range(7)]
    prizes = event(clan_prizes=PLACES[:2])

    def told(n):
        *_, line, last = not_in_the_event(*final(ALICE, others=forgotten[:n], ev=prizes))
        assert last == "Add them with `/pushevent add`."
        return line

    assert told(1) == "**Forgotten 0** · would be 2nd, **$40**"
    could = "Could win a prize if those ahead of them aren't added: "
    assert told(2) == f"{could}**Forgotten 1**"
    assert told(7) == f"{could}**Forgotten 1**, **Forgotten 2**, **Forgotten 3** and 3 more"


def test_a_forgotten_player_whose_days_arent_certain_only_may_win():
    ev, fx, done = final(ALICE, others=(UNSURE,), known_from=LATE_START)
    may = f"{linked('Unsure', '#U')} (may be 2nd, **$50**)"
    assert may in leaders(ev, fx, done).description
    text = text_of(results(ev, fx, done))
    assert may in text and "would be" not in text
    assert "**Unsure** · may be 2nd, **$50**\n10 days seen, 11 not known, 14 needed\n" in text


def test_the_warning_is_only_about_who_would_win():
    ev = event(clan_prizes=PLACES[:1], rank_prizes=())
    for forgotten in (BOB, LATE, GONE, LOW):  # below the prizes, too few days, gone, not ranked
        _, fx, done = final(ALICE, others=(forgotten,), ev=ev)
        text = text_of(leaders(ev, fx, done))
        assert "Not in the event" not in text and forgotten.name not in text


def test_the_results_list_the_clans_other_legend_one_players_with_what_would_come_of_it():
    dan = player("#D", "Dan", 7000, 5010)
    ev, fx, done = final(ALICE, CARA, others=(LATE, BOB, dan), ev=event(clan_prizes=PLACES[:2]))
    name, value = next(
        (f.name, f.value) for e in results(ev, fx, done) for f in e.fields if "not in the event" in f.name
    )
    assert name == "In Legend I but not in the event (3)"
    assert value.split("\n") == [
        "**Late** · 8 of 14 days",
        "-# 5,400 · global #300 · #L",
        "**Bob** · would be 2nd, **$50**",
        "-# 5,333 · global #551 · #B",
        "**Dan** · would be 4th, no prize",
        "-# 5,010 · global #7,000 · #D",
        "Add them with `/pushevent add`.",
    ]


def test_there_is_nobody_to_add_when_none_of_the_others_qualify():
    ev, fx, done = final(ALICE, others=(LATE,))
    text = text_of(results(ev, fx, done))
    assert "**Late** · 8 of 14 days" in text and "/pushevent add" not in text


def test_legend_one_members_who_arent_in_the_event_are_named_before_anyone_is_ranked():
    ev, soon = event(message_id=1), SEASON.start + timedelta(hours=1)
    fx = facts(ALICE, as_of=None, known_until=soon, others=(MISSED, LOW))
    text = text_of(results(ev, fx, evaluate(ev, fx), soon))
    assert "In Legend I but not in the event (1)\n**Unread** · not ranked yet\n-# #M\n" in text
    assert "Low League" not in text and "prize place" not in text
    fx = facts(ALICE, others=(MISSED,))
    text = text_of(results(ev, fx, evaluate(ev, fx), MID + timedelta(hours=1)))
    assert "**Unread** · not in the last ranking" in text


def test_public_posts_never_say_who_isnt_in_the_event():
    ev, fx, done = final(ALICE, others=(BOB, CARA))
    public = [standings(ev, fx, OVER), *posts.winners_embeds(ev, done, CLAN, color=COLOR)]
    running = facts(ALICE, others=(BOB, MISSED))
    waiting = facts(ALICE, as_of=None, others=(BOB, MISSED))
    public += [standings(ev, running), standings(ev, waiting, SEASON.start)]
    text = text_of(public)
    assert "Alice" in text and not any(name in text for name in ("Bob", "Cara", "Unread"))


def test_leaders_see_when_the_posted_winners_no_longer_match():
    _, _, before = final(ALICE, BOB)
    posted = dict(posted=posts.winners_json(before), winners_channel_id=100, winners_message_id=55)

    def views(*players):
        ev, fx, done = final(*players, ev=event(**posted))
        return leaders(ev, fx, done), text_of(results(ev, fx, done))

    label = "Changed since the winners were posted"
    post, private = views(ALICE, BOB)
    assert field(post, label) is None and label not in private
    assert "/100/55" in field(post, "Next") and "Check the winners" not in text_of(post)
    post, private = views(player("#A", "Alice", 219, 5414, decision=SKIP), BOB)
    assert "**Alice** no longer wins" in field(post, label) and "**Alice** no longer wins" in private
    assert "**Update winners**" in field(post, "Next") and "**Update winners**" in private


def test_results_sent_again_say_why():
    ev, fx, done = final(ALICE)
    assert "Sent again" not in leaders(ev, fx, done).description
    again = leaders(event(results_changed_at=OVER), fx, done).description
    why = "The game corrected its ranking, or the bot could read the clan again."
    assert f"Sent again {ts(OVER, 'f')}: the winners changed.\n{why}" in again


def test_results_say_what_the_numbers_are_based_on():
    ev = event()

    def said(fx, now=OVER, ev=ev):
        return text_of(results(ev, fx, evaluate(ev, fx), now))

    mid, soon = facts(ALICE), MID + timedelta(hours=1)
    basis = f"**If it ended now**, as of the {ts(MID, 'f')} reset"
    assert f"{basis}, counting players who can still reach 14 days." in said(mid, soon)
    assert f"{basis}." in said(mid, soon, event(days_required=0))
    text = said(facts(ALICE, as_of=SEASON.end))
    assert "Not final" in text and "$70" in text
    assert "official" in said(facts(ALICE, as_of=SEASON.end, official=True))
    nothing = facts(ALICE, as_of=None)
    assert f"First standings after the {ts(resets(SEASON)[0], 'f')} reset." in said(nothing, SEASON.start)
    assert "Not final" in said(nothing)  # never read, and the season is over


def test_leaders_hear_who_the_final_ranking_lacks():
    """A finish the game left out by mistake is money someone should have won."""
    ev, fx, done = final(ALICE, BOB, player("#D", "Dan", None, None), dropped=("#D",))
    lacks, dan = "Missing from the final ranking, but in Legend I on the last day", linked("Dan", "#D")
    for head in (leaders(ev, fx, done).description, results(ev, fx, done)[0].description):
        assert f"⚠️ {lacks}: {dan}.\nCheck their profiles in the game." in head
    # A long list goes without the links, or it would name fewer.
    gone = [player(f"#D{i}", f"Dropped {i}", None, None) for i in range(10)]
    ev, fx, done = final(ALICE, *gone, dropped=tuple(x.tag for x in gone))
    assert "**Dropped 0**, **Dropped 1**, " in (head := leaders(ev, fx, done).description)
    assert "**Dropped 9**.\n" in head


def test_a_decision_about_someone_without_a_rank_is_listed():
    who = dict(rank=None, trophies=None, decided_by=77)
    dan = player("#D", "Dan", decision=COUNT, reason="was there", **who)
    eve = player("#E", "Eve", decision=SKIP, **{**who, "decided_by": 0})
    text = text_of(results(*final(ALICE, dan, eve)))
    assert "**Dan** · counted by <@77>: was there" in text and "**Eve** · skipped by a leader" in text


def test_results_say_when_the_clan_isnt_being_read():
    """No longer linked to a server, say: the standings stand still, and leaders must learn why."""
    ev = event(message_id=1)

    def said(fx, now):
        return text_of(results(ev, fx, evaluate(ev, fx), now))

    later = MID + timedelta(days=2)
    stale = facts(ALICE, known_until=MID + timedelta(hours=3))
    assert ts(stale.known_until) in said(stale, later) and "`/setup clan`" in said(stale, later)
    fresh = facts(ALICE, known_until=later - timedelta(minutes=4))
    assert "`/setup clan`" not in said(fresh, later)
    # Once the clan was read after the season's last reset, no later read matters.
    over = facts(ALICE, as_of=SEASON.end, official=True, known_until=OVER)
    assert "`/setup clan`" not in said(over, OVER + timedelta(days=9))


def test_results_have_every_player_and_where_they_finished():
    ev = event(clan_prizes=PLACES[:1], rank_prizes=())
    everyone = (ALICE, BOB, CARA, LATE, GONE, LOW)
    _, fx, done = final(*everyone, ev=ev)
    shown = results(ev, fx, done)
    text = text_of(shown)
    assert all(e.name in text for e in everyone)
    rest = "\n".join(f.value for e in shown for f in e.fields if f.name == "No prize (2)")
    assert rest.split("\n")[:2] == ["**2nd** **Bob**", "-# 5,333 · global #551 · #B"]


def test_results_name_everyone_without_a_rank():
    many = [player(f"#{i}", f"Player {i}", None, None, legend_one=i % 2 == 0) for i in range(60)]
    fx = facts(ALICE, *many)
    text = text_of(results(event(), fx, evaluate(event(), fx), MID + timedelta(hours=1)))
    assert all(f"**{e.name}**" in text for e in many) and " more" not in text
    assert "Not in Legend I: **Player 1**" in text
    assert "In Legend I, but not in the last ranking: **Player 0**" in text


def test_leaders_read_the_prize_or_the_reason_right_after_the_name():
    alice = player("#A", "Alice", 219, 5414, linked_to=42, link_verified=True)
    ev, fx, done = final(alice, LATE)
    won = f"**1st** {linked('Alice', '#A')} · **$70** ($50 + $20)\n-# 5,414 · global #219 · #A · <@42>\n"
    text = text_of(results(ev, fx, done))
    assert won in text and "**Late** · 8 of 14 days\n-# 5,400 · global #300 · #L" in text
    assert won in text_of(leaders(ev, fx, done))


def test_who_to_pay_says_when_nobody_proved_the_account_is_theirs():
    ev, fx, done = final(player("#A", "Alice", 219, 5414, linked_to=42))
    for shown in (leaders(ev, fx, done), results(ev, fx, done)):
        assert "#A · <@42> (link not verified)" in text_of(shown)


def test_who_to_pay_doesnt_name_somebody_outside_the_server():
    ev, fx, done = final(player("#A", "Alice", 219, 5414, linked_outside=True))
    for shown in (leaders(ev, fx, done), results(ev, fx, done)):
        assert "#A · linked to somebody who isn't in this server\n" in f"{text_of(shown)}\n"


def test_results_leave_out_what_there_is_nothing_to_say_about():
    ev, fx, done = final(ALICE)
    text = text_of(results(ev, fx, done))
    assert "Winners (1)" in text and "(0)" not in text and "—" not in text


def test_results_say_what_the_winners_post_is_waiting_for():
    ev, fx, done = final(ALICE, UNSURE, CARA, known_from=LATE_START, ev=event(message_id=1))
    text = text_of(results(ev, fx, done))
    assert "Decide on them first with `/pushevent decide`." in text and "post is gone" not in text
    assert text.count("Unsure") == 1  # undecided, so not under "No prize" as well
    assert "`/pushevent edit` brings it back" in text_of(results(event(), fx, done))  # no message


def test_results_that_arent_in_the_leaders_channel_yet_say_so():
    ev, fx, done = final(ALICE)
    late = "These results aren't in <#200> yet."
    assert late in text_of(results(ev, fx, done))
    assert late not in text_of(results(event(results_shown="[]"), fx, done))
    waiting = facts(ALICE, as_of=SEASON.end)  # no final ranking: they can't be there yet
    assert late not in text_of(results(ev, waiting, evaluate(ev, waiting)))


def test_the_results_say_why_the_winners_cant_be_posted_yet():
    """The button is only greyed out: every reason of ``blocked`` has to be on the page."""
    wait = "The buttons below work once the season is over and the game has published its final ranking."
    undecided = final(ALICE, UNSURE, CARA, known_from=LATE_START)[1]
    for fx, now, why, said in (
        (facts(ALICE), MID + timedelta(hours=1), "season", wait),
        (facts(ALICE, as_of=None), SEASON.start - timedelta(days=1), "season", wait),
        (facts(ALICE, as_of=SEASON.end), OVER, "ranking", "so the buttons below don't work yet."),
        (undecided, OVER, "undecided", "Decide on them first with `/pushevent decide`."),
    ):
        assert blocked(event(), fx, now) == why
        head = results(event(), fx, evaluate(event(), fx), now)[0].description
        assert said in head and "**Post" not in head, why  # nothing about what the buttons would do


def test_the_results_say_where_the_winners_would_go():
    ev, fx, done = final(ALICE)
    head = results(ev, fx, done)[0].description.split("\n")
    assert "The winners aren't posted yet. **Post winners** puts them in <#100>." in head
    ev, fx, done = final(LATE)
    head = results(ev, fx, done)[0].description.split("\n")
    assert "**Post winners** posts in <#100> that nobody won." in head


def winners_post(*players, before=(ALICE, BOB), known_from=SEASON.start, **kw):
    """What the results say about the winners' post, which was sent for ``before``."""
    posted = posts.winners_json(final(*before)[2])
    ids = dict(channel_id=300, winners_channel_id=100, winners_message_id=55)
    ev = event(**{**ids, "posted": posted, "cwl_check": True, **kw})
    ev, fx, done = final(*players, ev=ev, known_from=known_from)
    lines = results(ev, fx, done)[0].description.split("\n")
    return [line for line in lines if "winners" in line]


def test_the_results_say_where_the_winners_are_and_what_the_button_would_do():
    where = "[The winners](https://discord.com/channels/9/100/55) are posted in <#100>"
    assert winners_post(ALICE, BOB, cwl_noted=True) == [
        f"{where}, and nothing has changed since.",
        "If the post was deleted, **Update winners** sends it again.",
    ]
    skipped = player("#A", "Alice", 219, 5414, decision=SKIP)
    assert winners_post(skipped, BOB, cwl_noted=True) == [
        f"{where}, but places or prizes have changed since.",
        "**Update winners** corrects the post.",
    ]
    corrected = player("#A", "Alice", 220, 5413)  # the game's ranking, without a new place or prize
    assert winners_post(corrected, BOB, cwl_noted=True) == [
        f"{where}, but trophies or ranks have changed since.",
        "**Update winners** corrects the post.",
    ]
    # The leaders have the CWL check, but the post still says that a miss can cost a prize.
    assert winners_post(ALICE, BOB, cwl_noted=True, cwl_sent=True) == [
        f"{where}.",
        "**Update winners** takes the CWL note off the post.",
    ]
    assert winners_post(skipped, BOB, cwl_noted=True, cwl_sent=True) == [
        f"{where}, but places or prizes have changed since.",
        "**Update winners** corrects the post and takes the CWL note off.",
    ]
    assert winners_post(ALICE, BOB, cwl_noted=False, cwl_sent=True)[0].endswith("nothing has changed since.")
    # The CWL check was turned on or off after the winners were posted.
    assert winners_post(ALICE, BOB, cwl_noted=False)[1] == "**Update winners** adds the CWL note to the post."
    off = winners_post(ALICE, BOB, cwl_noted=True, cwl_check=False)
    assert off[1] == "**Update winners** takes the CWL note off the post."


def test_winners_posted_before_the_bot_kept_whether_they_have_the_cwl_note():
    assert "nothing has changed since" in winners_post(ALICE, BOB)[0]
    assert "takes the CWL note off" in winners_post(ALICE, BOB, cwl_sent=True)[1]
    # Posts that never had it: nobody won, or they came after the CWL check.
    nobody = winners_post(LATE, before=(LATE,), cwl_sent=True)
    after = discord.utils.time_snowflake(cwl_check_at(SEASON) + timedelta(hours=1))
    late = winners_post(ALICE, BOB, cwl_sent=True, winners_message_id=after)
    assert "nothing has changed since" in nobody[0] and "nothing has changed since" in late[0]


def test_posted_winners_that_wait_for_a_decision_dont_offer_the_button():
    head = "\n".join(winners_post(ALICE, UNSURE, BOB, known_from=LATE_START))
    assert "are posted in <#100>, but places or prizes have changed since." in head
    assert "Update winners" not in head


def test_a_deleted_leaders_id_isnt_mentioned():
    skipped = player("#S", "Skip", 560, 5330, decision=SKIP, decided_by=0, decided_at=OVER)
    ev, fx, done = final(ALICE, skipped)
    text = text_of(results(ev, fx, done))
    assert "<@0>" not in text and "Skip" in text


MISSES = f"{posts.ICONS['warning']} Missed CWL attacks"


def test_the_cwl_check_starts_with_who_missed_an_attack():
    ev, _, done = final(ALICE, BOB, CARA, ev=event(cwl_check=True))
    december = {
        "#A": CwlRecord("#A", 7, 0, 2),
        "#B": CwlRecord("#B", 7, 1, 0),
        "#C": CwlRecord("#C", 7, 0, 0),
    }
    january = {
        "#A": CwlRecord("#A", 7, 0, 0),
        "#B": CwlRecord("#B", 7, 2, 0),
        "#A2": CwlRecord("#A2", 6, 2, 1),
    }
    others = {"#A": [OtherAccount("#A2", "Alice Two", False)]}
    seen = [("Test Clan", 4, 7), ("Other", 7, 7)]
    e = posts.cwl_embed(
        ev, done, CLAN, [("2026-12", december, others, seen), ("2027-01", january, others, [])], color=COLOR
    )
    assert e.title == "Push event CWL check · Nov 30 – Dec 28, 2026"
    assert e.description == (  # a miss of another account counts for its owner
        "**2 of 3 winners** missed an attack in December's or January's CWL, as far as the bot saw it.\n"
        "Nobody is skipped for this unless you decide."
    )
    assert [f.name for f in e.fields] == [MISSES, "CWL: not known", "CWL: no missed attacks", "Next"]
    assert field(e, MISSES).split("\n") == [
        f"**Alice**'s account {linked('Alice Two', '#A2')} (link not verified) · January: 2 of 6",
        f"{linked('Bob', '#B')} · December: 1 of 7, January: 2 of 7",
    ]
    assert field(e, "CWL: not known").split("\n") == [
        "December: the bot saw only 4 of the 7 wars of **Test Clan**.",
        "December, wars not seen in full: **Alice** (2 of 7)",
        "January, wars not seen in full: **Alice**'s account **Alice Two** (link not verified) (1 of 6)",
        "January, not in a lineup the bot saw: **Cara**",
        "They may have played in a clan the bot doesn't read.",
        "The bot knows no other account of **Bob**, **Cara**.",
    ]
    assert field(e, "CWL: no missed attacks") == "December: **Cara**"


FINE = {"#A": CwlRecord("#A", 7, 0, 0), "#A2": CwlRecord("#A2", 7, 0, 0)}


@pytest.mark.parametrize(
    "records, others, clans",
    [
        (FINE, True, [("Test Clan", 6, 7)]),  # some wars never seen
        ({**FINE, "#A2": CwlRecord("#A2", 7, 0, 1)}, True, []),  # some not in full
        ({**FINE, "#A": CwlRecord("#A")}, True, []),  # in no lineup
        (FINE, False, []),  # no other account known
    ],
)
def test_no_missed_attack_isnt_an_all_clear_when_the_bot_didnt_see_everything(records, others, clans):
    ev, _, done = final(ALICE, ev=event(cwl_check=True))
    known = {"#A": [OtherAccount("#A2", "Alice Two", True)] if others else []}
    months = [("2026-12", FINE, known, []), ("2027-01", records, known, clans)]
    e = posts.cwl_embed(ev, done, CLAN, months, color=COLOR)
    assert e.description == "The bot saw no missed attack, but it didn't see everything."
    assert field(e, MISSES) is None and field(e, "CWL: not known")


def test_the_cwl_check_says_when_nobody_missed_an_attack():
    ev, _, done = final(ALICE, ev=event(cwl_check=True))
    known = {"#A": [OtherAccount("#A2", "Alice Two", True)]}
    months = [("2026-12", FINE, known, [("Test Clan", 5, 5)]), ("2027-01", FINE, known, [])]
    e = posts.cwl_embed(ev, done, CLAN, months, color=COLOR)
    assert e.description == (
        "As far as the bot saw it, none of the winners missed an attack in December's or January's CWL."
    )
    assert [f.name for f in e.fields] == ["CWL: no missed attacks", "Next"]
    assert field(e, "CWL: no missed attacks") == "December: **Alice**\nJanuary: **Alice**"


def test_the_cwl_check_says_what_to_press():
    ev, _, done = final(ALICE, ev=event(cwl_check=True))
    january = [("2027-01", {"#A": CwlRecord("#A", 7, 1, 0)}, {}, [])]
    e = posts.cwl_embed(ev, done, CLAN, january, color=COLOR)
    assert field(e, "Next") == (
        "Skip someone with `/pushevent decide`, then press **Post winners** in `/pushevent results`."
    )
    e = posts.cwl_embed(event(cwl_check=True, posted="[]"), done, CLAN, january, color=COLOR)
    assert "press **Update winners** in `/pushevent results`. Press it even if you skip nobody" in (
        field(e, "Next")
    )


def test_the_cwl_check_fits_an_embed():
    many = [player(f"#P{i}", f"_{'W' * 13}{i:02}_", 100 + i, 5400 - i) for i in range(75)]
    ev, _, done = final(*many, ev=event(cwl_check=True, clan_prizes=(Bracket(1, 50, money(10)),)))
    bad = {f"#P{i}": CwlRecord(f"#P{i}", 7, i % 3, i % 2) for i in range(70)}
    bad |= {f"#Q{i}": CwlRecord(f"#Q{i}", 7, 1, 1) for i in range(70)}
    others = {f"#P{i}": [OtherAccount(f"#Q{i}", f"_{'M' * 13}{i:02}_", False)] for i in range(70)}
    seen = [("_" + "W" * 13 + "_", 4, 7)] * 3
    for known in ({}, others):
        months = [("2026-12", bad, known, seen), ("2027-01", bad, known, seen)]
        e = posts.cwl_embed(ev, done, CLAN, months, color=COLOR)
        assert len(e) <= 6000 and all(len(f.value) <= 1024 for f in e.fields)
        assert e.fields[-1].name == "Next" and "Skip someone with" in e.fields[-1].value
        assert "The full lists are in `/pushevent results`." in e.fields[-1].value


def test_the_cwl_check_of_many_winners_keeps_every_kind_of_fact():
    """One long list mustn't push out the next: each says something else about who may lose a prize."""
    many = [player(f"#P{i}", f"{'W' * 13}{i:02}", 100 + i, 5400 - i) for i in range(50)]
    ev, _, done = final(*many, ev=event(cwl_check=True, clan_prizes=(Bracket(1, 50, money(10)),)))
    december = {f"#P{i}": CwlRecord(f"#P{i}", 7, int(i < 20), int(20 <= i < 30)) for i in range(40)}
    months = [("2026-12", december, {}, [("Test Clan", 4, 7)]), ("2027-01", {}, {}, [])]
    text = text_of(posts.cwl_embed(ev, done, CLAN, months, color=COLOR))
    for x in many[:20]:
        assert f"{linked(x.name, x.tag)} · December: 1 of 7" in text
    for fact in (
        "**20 of 50 winners** missed",
        "December: the bot saw only 4 of the 7 wars of **Test Clan**.",
        "December, wars not seen in full: **WWWWWWWWWWWWW20** (1 of 7), ",
        "December, not in a lineup the bot saw: **WWWWWWWWWWWWW40**, ",
        "January, not in a lineup the bot saw: **WWWWWWWWWWWWW00**, ",
        "They may have played in a clan the bot doesn't read.",
        "The bot knows no other account of **WWWWWWWWWWWWW00**, ",
        "December: **WWWWWWWWWWWWW30**, ",
    ):
        assert fact in text, fact


# ------------------------------------------------------------------ what was posted, and changes since


def test_changes_since_the_winners_were_posted():
    ev, _, before = final(ALICE, BOB, CARA)
    posted = posts.winners_json(before)
    assert posts.winners_changes(posted, before) == []
    skipped = player("#A", "Alice", 219, 5414, decision=SKIP)
    _, _, after = final(skipped, BOB, CARA)
    changes = posts.winners_changes(posted, after)
    assert changes == [
        "**Alice** no longer wins (was 1st, $70)",
        "**Bob** 2nd, $50 → 1st, **$60**",
        "**Cara** 3rd, $30 → 2nd, **$40**",
    ]
    _, _, more = final(ALICE, BOB, CARA, player("#D", "Dan", 2000, 5200))
    assert posts.winners_changes(posted, more) == ["**Dan** is new: 4th, **$20**"]


def test_what_makes_another_list_of_winners():
    def key(name="Alice", rank=219, trophies=5414, **kw):
        _, _, done = final(player("#A", name, rank, trophies), ev=event(**kw))
        return posts.winners_key(posts.winners_json(done))

    assert key() == key(name="New Name")
    others = (key(rank=220), key(trophies=5415), key(clan_prizes=(Bracket(1, 1, money(60)),)))
    assert key() not in others


def test_a_changed_prize_or_place_alone_is_a_change():
    ev, fx, before = final(ALICE, BOB)
    raised = evaluate(event(clan_prizes=(Bracket(1, 1, money(60)), *PLACES[1:])), fx)
    assert posts.winners_changes(posts.winners_json(before), raised) == ["**Alice** 1st, $70 → 1st, **$80**"]
    # The same prize for everyone: with Alice skipped, Bob moves up but wins as much as before.
    flat = event(clan_prizes=(Bracket(1, 5, money(10)),), rank_prizes=())
    _, _, before = final(ALICE, BOB, ev=flat)
    _, _, after = final(player("#A", "Alice", 219, 5414, decision=SKIP), BOB, ev=flat)
    assert "**Bob** 2nd, $10 → 1st, **$10**" in posts.winners_changes(posts.winners_json(before), after)


def test_a_new_name_alone_isnt_a_change():
    _, _, before = final(ALICE)
    _, _, after = final(player("#A", "Alice 2.0", 219, 5414))
    assert posts.winners_changes(posts.winners_json(before), after) == []


# ------------------------------------------------------------------ the preview


def test_the_preview_says_what_to_fix_and_what_it_would_cost():
    ev = event(id=None)
    fx = facts(ALICE, BOB, UNSURE, known_from=LATE_START)
    problems, warnings = ["“1st 50”: say what 50 is, like $50."], ["Listed twice: **Bob**."]
    e = checks(ev, fx, MID + timedelta(hours=1), problems, warnings)
    assert e.title == "Check before you post"
    assert "1st 50" in field(e, "Fix first")
    assert "Listed twice" in field(e, "Worth a look")
    money_line = field(e, "If the season had ended")
    assert "**$110**" in money_line and "2 players" in money_line and "**Unsure**" in money_line
    assert money_line.endswith("This counts players who can still reach 14 days.")
    assert "Someone new to the clan can't reach 14 days any more." in text_of(e)
    early = checks(ev, fx, SEASON.start + timedelta(days=3))
    assert "To reach 14 days, someone new has to join the clan before <t:" in text_of(early)


def test_the_preview_says_that_new_members_have_to_be_added():
    """Leaders would expect it to happen by itself."""
    told = "New members aren't in the event until you add them with `/pushevent add`."
    last = resets(SEASON)[-14]
    for days, now, there in (
        (14, last - timedelta(minutes=1), True),
        (14, last, False),  # nobody new can win any more
        (0, last, True),
        (0, OVER, False),
    ):
        e = checks(event(id=None, days_required=days), facts(ALICE), now)
        assert (told in e.description) is there


def test_the_preview_says_that_someone_who_moves_up_has_to_be_added():
    """The leagues change every Monday, and a list can be of Legend I players only."""
    told = "If a member who isn't in the event moves up into Legend I later, add them {}."
    same, late = told.format("the same way"), told.format("with `/pushevent add`")
    closed, last_monday = resets(SEASON)[-14], SEASON.end - timedelta(days=7)
    soon, unread = timedelta(minutes=1), Entrant("#N", "Never Read", in_clan=True)
    for now, others, line in (
        (SEASON.start - timedelta(days=2), (LOW,), same),  # for the next season
        (SEASON.start, (LOW, BOB), same),
        (SEASON.start, (BOB, unread), None),  # they're in it already, or nobody knows
        (closed, (LOW,), late),
        (last_monday - soon, (LOW,), late),
        (last_monday, (LOW,), None),  # nobody can move up before the season ends
        (OVER, (LOW,), None),
    ):
        said = checks(event(id=None), facts(ALICE, others=others), now).description
        assert [x for x in said.split("\n") if "moves up" in x] == ([line] if line else []), (now, others)


def test_the_preview_says_where_its_button_will_post():
    """The last moment to notice that the channels were mixed up."""
    here = dict(channel_id=100, leaders_channel_id=200)
    waits = " once the game has published the season's final ranking"  # as after pressing it
    for fx, now, said in (
        (facts(ALICE), MID, "; the leaders' results go to <#200> after the season."),
        (facts(ALICE, as_of=SEASON.end), OVER, f"; the leaders' results go to <#200>{waits}."),
        (facts(ALICE, as_of=SEASON.end, official=True), OVER, "; the leaders' results go to <#200>."),
    ):
        first, *_ = checks(event(id=None, **here), fx, now).description.split("\n")
        assert first == f"Only you can see this. **Post it** puts the standings in <#100>{said}"


def test_the_preview_of_an_edit_says_which_posts_would_move():
    saved = event(channel_id=100, leaders_channel_id=200, message_id=1)
    for change, posted, said in (
        ({}, saved, "updates the standings in <#100>."),
        ({"channel_id": 300}, saved, "moves the standings from <#100> to <#300>."),
        (
            {"leaders_channel_id": 400},
            saved,
            "updates the standings in <#100>; the leaders' results go to <#400> instead of <#200>.",
        ),
        ({}, replace(saved, message_id=None), "posts the standings in <#100> again."),
        ({"channel_id": 300}, replace(saved, message_id=None), "posts the standings in <#300> again."),
    ):
        e = checks(replace(posted, **change), facts(ALICE), MID, old=posted)
        assert e.title == "Check before you save"
        assert e.description.split("\n")[0] == f"Only you can see this. **Save** {said}"


def test_the_preview_doesnt_blame_the_days_when_nobody_has_a_rank():
    assert field(checks(event(id=None), facts(LOW), MID), "If the season") == "Nobody wins a prize."
    assert "can still reach 14 days." in field(checks(event(id=None), facts(LOW, BOB), MID), "If the season")


def test_the_preview_after_the_season_shows_the_result():
    e = checks(event(id=None), facts(ALICE, as_of=SEASON.end, official=True), OVER)
    assert field(e, "Result") == "**$70** to 1 player." and "reach" not in text_of(e)
    e = checks(event(id=None), facts(ALICE, as_of=SEASON.end), OVER)
    assert field(e, "By the bot's own numbers") == "**$70** to 1 player." and "reach" not in text_of(e)


def test_numbers_from_before_the_seasons_last_day_say_so():
    """The last nightly ranking was missed, and the game's own isn't out yet."""
    ev, day = event(), SEASON.end - timedelta(days=1)
    for as_of, told in ((day, True), (SEASON.end, False)):
        fx = facts(ALICE, as_of=as_of)
        for e in (standings(ev, fx, now=OVER), results(ev, fx, evaluate(ev, fx))[0]):
            assert "the bot's own numbers" in e.description
            assert (f"the bot's own numbers, as of the {ts(day, 'f')} reset" in e.description) is told


def test_the_preview_copes_with_prizes_as_long_as_they_can_be_typed():
    prizes = tuple(Bracket(i, i, (Part(text=f"{i} " + "x" * 290),)) for i in range(1, 5))
    everyone = [player(f"#P{i}", f"P{i}", 2000 + i, 5400 - i) for i in range(4)]
    e = checks(event(id=None, clan_prizes=prizes), facts(*everyone), MID)
    assert all(len(f.value) <= 1024 for f in e.fields)


def test_the_preview_names_the_last_moment_to_join():
    early = SEASON.start + timedelta(days=3)
    ev = event(id=None)
    fx = facts(ALICE, as_of=early)
    e = checks(ev, fx, early)
    assert ts(resets(SEASON)[-14], "f") in text_of(e)
    assert field(e, "Fix first") is None and field(e, "Worth a look") is None


def test_the_preview_and_the_post_fit_one_message_together():
    big = [player(f"#P{i}", "M" * 15, 100 + i, 5400 - i) for i in range(75)]
    ev = event(id=None, note="n" * 500)
    fx = facts(*big)
    below = checks(ev, fx, MID, [f"“line {i} {'x' * 80}” isn't a prize." for i in range(40)], ["w" * 900] * 3)
    post = posts.standings_embed(ev, fx, evaluate(ev, fx), CLAN, color=COLOR, now=MID, room=5800 - len(below))
    assert len(post) + len(below) <= 5800
    assert all(len(f.value) <= 1024 for e in (post, below) for f in e.fields)


# ------------------------------------------------------------------ the full results for everyone


def shared(ev, fx, done):
    return posts.shared_results_embed(ev, fx, done, CLAN, color=COLOR)


def test_everyone_sees_where_each_player_finished_and_who_isnt_counted():
    dave, eve = player("#D", "Dave", 1500, 5230), player("#E", "Eve", 2400, 5190)
    ev = event(clan_prizes=PLACES[:2], rank_prizes=(), cwl_check=True)
    ev, fx, done = final(ALICE, BOB, dave, eve, LATE, GONE, LOW, ev=ev)
    e = shared(ev, fx, done)
    assert e.title == "Push event results · Nov 30 – Dec 28, 2026" and e.author.name == CLAN.name
    head, cwl = e.description.split("\n\n")
    assert head == "**Final**, from the game's official ranking.\n🏆 **$90** to 2 players."
    assert cwl.endswith("Prizes are paid after January's CWL.")
    assert field(e, "Winners (2)").split("\n") == [
        f"🥇 {linked('Alice', '#A')} · **$50**",
        "-# 🏆 5,414 · global #219 · #A",
        f"🥈 {linked('Bob', '#B')} · **$40**",
        "-# 🏆 5,333 · global #551 · #B",
    ]
    assert field(e, "No prize (2)").split("\n") == [
        "**3rd** **Dave**",
        "-# 🏆 5,230 · global #1,500 · #D",
        "**4th** **Eve**",
        "-# 🏆 5,190 · global #2,400 · #E",
    ]
    out = field(e, "Not counted (2)")
    assert "**Late** · 8 of 14 days\n-# 🏆 5,400 · global #300 · #L" in out
    assert "**Gone** · not in the clan at the" in out
    assert "Low League" in field(e, "No rank (1)")


def test_what_only_leaders_should_read_isnt_in_the_results_for_everyone():
    at = datetime(2026, 12, 27, tzinfo=UTC)
    said = dict(decided_by=77, decided_at=at)
    skipped = player("#B", "Bob", 551, 5333, decision=SKIP, reason="missed CWL hits on an alt", **said)
    counted = player(
        "#L", "Late", 300, 5400, joined=LATE.moves[0].at, decision=COUNT, reason="on holiday", **said
    )
    owner = player("#A", "Alice", 219, 5414, linked_to=88)
    fx = facts(
        owner,
        skipped,
        counted,
        as_of=SEASON.end,
        official=True,
        others=(player("#X", "Outsider", 100, 5500),),
    )
    ev = event(posted="[]", winners_message_id=1, winners_channel_id=2)
    done = evaluate(ev, fx)
    seen = text_of(shared(ev, fx, done))
    assert "**Bob** · skipped by the leaders\n" in seen and "Counted by the leaders\n**Late**" in seen
    for private in ("missed CWL", "on holiday", "<@", "77", "88", "Outsider", "/pushevent", "since"):
        assert private not in seen, private
    # The leaders see all of it.
    theirs = text_of(results(ev, fx, done))
    assert all(x in theirs for x in ("missed CWL", "on holiday", "<@77>", "<@88>", "Outsider"))


def test_an_undecided_player_without_a_prize_is_in_the_results_for_everyone_by_place():
    ev = event(clan_prizes=PLACES[:1], rank_prizes=())
    ev, fx, done = final(ALICE, UNSURE, CARA, ev=ev, known_from=LATE_START)
    assert [x.entrant for x in done.undecided] == [UNSURE] and blocked(ev, fx, OVER) is None
    e = shared(ev, fx, done)
    assert f"**2nd** **{UNSURE.name}**" in field(e, "No prize (2)") and "ndecided" not in text_of(e)


@pytest.mark.parametrize("many", [30, 75])
@pytest.mark.parametrize("name", ["Hero", "*_WWWWWWWWWW_*", "👑👑👑👑👑👑👑"])
def test_the_results_for_everyone_are_one_message_with_every_player(many, name):
    who = [player(f"#Q{n:08d}", f"{name}{n}", 9000 + n, 5400 - n) for n in range(many)]
    ev, fx, done = final(*who)
    e = shared(ev, fx, done)
    assert len(e) <= 6000 and len(e.fields) <= 25 and all(len(f.value) <= 1024 for f in e.fields)
    text = text_of(e)
    if len(name) < 14:
        assert all(f"#Q{n:08d}" in text for n in range(many))
    assert "Winners (10)" in text and "#Q00000009" in text and "**11th**" in text


def test_a_long_list_gives_up_links_then_lines_before_players():
    """Only an event where nearly everyone wins something gets that long."""

    def of(many):
        who = [player(f"#Q{n:08d}", f"Player number {n}", 9000 + n, 5400 - n) for n in range(many)]
        ev, fx, done = final(*who, ev=event(clan_prizes=(Bracket(1, 75, money(10)),)))
        return text_of(shared(ev, fx, done))

    assert "OpenPlayerProfile" in of(20) and "-# 🏆 5,381" in of(20)
    assert "OpenPlayerProfile" not in of(40) and "-# 🏆 5,361" in of(40)
    long = of(72)
    assert "-# 🏆" not in long and "**72nd** **Player number 71** · **$10** · 5,329 · global #9,071" in long
    assert " more" not in long


@pytest.mark.parametrize(
    ("many", "places", "letters"), [(50, 20, 120), (50, 50, 120), (50, 10, 300), (75, 75, 40)]
)
def test_long_prizes_never_cost_a_winner_their_line(many, places, letters):
    """They give way first, as in the winners' post, and then the lists of those who won nothing."""
    prize = (Part(text="Gold Pass and a custom role in our server " * 8, cents=0),)
    prize = (replace(prize[0], text=prize[0].text[:letters].strip()),)
    who = [player(f"#Q{n:08d}", f"WWWWWWWWWWWWW{n:02d}", 9000 + n, 5400 - n) for n in range(many)]
    ev, fx, done = final(*who, ev=event(clan_prizes=(Bracket(1, places, prize),), rank_prizes=()))
    e = shared(ev, fx, done)
    assert len(e) <= 6000 and len(done.winners) == places
    assert all(x.entrant.name in text_of(e) for x in done.winners)


@pytest.mark.parametrize(("places", "letters"), [(10, 40), (75, 300)])
def test_when_nothing_else_helps_players_without_a_prize_are_cut_before_winners(places, letters):
    """It takes the most players an event can have, with names twice as long once they're escaped."""
    prize = (Part(text=("Gold Pass and a custom role in our server " * 8)[:letters].strip()),)
    who = [player(f"#Q{n:08d}", f"{'_' * 13}{n:02d}", 9000 + n, 5400 - n) for n in range(75)]
    ev, fx, done = final(
        *who, ev=event(clan_prizes=(Bracket(1, places, prize),), rank_prizes=(), cwl_check=True)
    )
    e = shared(ev, fx, done)
    winners, _, others = text_of(e).partition(f"No prize ({75 - places})")
    assert len(e) <= 6000 and " more" in (others or winners)
    if others:
        assert " more" not in winners and all(md_name(x.entrant.name) in winners for x in done.winners)
        assert others.count("global #") > 50
    else:
        assert winners.count("Gold Pass") > 65
