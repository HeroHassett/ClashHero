"""``/pushevent place``: one player's place in a push event, or every rule they broke, for whoever may
see the event."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

from test_push_embeds import (
    ALICE,
    BOB,
    CARA,
    CLAN,
    COLOR,
    GONE,
    LATE,
    LOW,
    MID,
    MISSED,
    OVER,
    SEASON,
    event,
    facts,
    field,
    money,
    player,
    text_of,
)

from clashhero.cogs import _push_place as place
from clashhero.cogs._push_views import Reading
from clashhero.cogs._roster_views import md_name
from clashhero.repos.push_rules import COUNT, SKIP, Bracket, Entrant, Move, Part, evaluate
from clashhero.utils.fmt import player_link, ts

# ------------------------------------------------------------------ the answer


def _dec(day, hour=5):
    return datetime(2026, 12, day, hour, tzinfo=UTC)


def one(who, ev, fx, *, now=None, leader=True):
    """The answer about one player, and everything it says."""
    now = now or (OVER if fx.official else MID + timedelta(hours=1))
    e = place.place_embed(Reading(ev, fx, evaluate(ev, fx), CLAN, COLOR), who, now, leader=leader)
    return e, text_of(e)


def test_a_player_in_the_running_sees_place_prize_and_numbers():
    e, shown = one(BOB, event(), facts(ALICE, BOB, CARA))
    assert e.title == "Push event · Nov 30 – Dec 28, 2026" and e.author.name == "Test *Clan*"
    link = f"**[Bob]({player_link('#B')})**"
    assert e.description.startswith(f"{link} is **2nd** of 3 and would win **$50** ($40 + $10).\n")
    assert "5,333 · global #551 · #B" in shown
    assert field(e, "Qualifies so far").split("\n") == [
        "✅ In Legend League I",
        "✅ In the clan at **24** daily resets so far, **14** needed",
        f"✅ In the clan at the {ts(MID, 'd')} reset",
    ]
    assert f"Season ends {ts(SEASON.end)} · as of the {ts(MID, 'f')} reset" in shown


def test_a_place_without_a_prize_says_so():
    few = event(clan_prizes=(Bracket(1, 1, money(50)),), rank_prizes=())
    _, shown = one(BOB, few, facts(ALICE, BOB))
    assert "is **2nd** of 2, which wins no prize." in shown
    _, shown = one(BOB, few, facts(ALICE, BOB, as_of=SEASON.end, official=True))
    assert "finished **2nd** of 2, which wins no prize." in shown


def test_a_final_place_says_what_was_won_and_what_can_still_cost_it():
    done = facts(ALICE, BOB, as_of=SEASON.end, official=True)
    e, shown = one(ALICE, event(cwl_check=True), done)
    assert "finished **1st** of 2 and wins **$70** ($50 + $20)." in shown
    assert "A missed attack in December's or January's CWL" in shown
    assert field(e, "Qualified").split("\n") == [
        "✅ In the game's final ranking of Legend League I",
        "✅ In the clan at **28** daily resets, **14** needed",
        "✅ In the clan when the season ended",
    ]
    assert "**Final standings**, from the game's official ranking." in shown
    assert "missed attack" not in one(ALICE, event(cwl_check=True, cwl_sent=True), done)[1]
    none = event(cwl_check=True, clan_prizes=(Bracket(1, 1, money(50)),), rank_prizes=())
    assert "missed attack" not in one(BOB, none, done)[1]


def test_whoever_is_out_reads_every_rule_they_broke():
    visits = (Move(True, _dec(3, 12)), Move(False, _dec(6, 12)), Move(True, _dec(20, 12)))
    twice = Entrant("#T", "Twice", (*visits, Move(False, _dec(23, 12))), rank=300, trophies=5400)
    ev, fx = event(), facts(ALICE, twice, as_of=SEASON.end, official=True)
    e, shown = one(twice, ev, fx)
    assert "**[Twice](" in shown and "has no place: they didn't qualify." in shown
    assert "Otherwise they'd have finished **2nd** and won **$55** ($40 + $15)." in shown
    d = [ts(_dec(n), "d") for n in range(1, 29)]
    assert field(e, "Didn't qualify").split("\n") == [
        "❌ In the clan at only **6** daily resets, **14** needed",
        f"-# There at the resets of {d[3]} – {d[5]}, {d[20]} – {d[22]}",
        "❌ Not in the clan when the season ended",
    ]


def test_whoever_left_can_come_back_while_the_season_runs():
    e, shown = one(GONE, event(), facts(ALICE, GONE))
    assert "has no place: they don't qualify right now." in shown
    assert "Otherwise they'd be **2nd** and win **$50** ($40 + $10)." in shown
    assert field(e, "Doesn't qualify").split("\n") == [
        f"❌ Not in the clan at the {ts(MID, 'd')} reset. "
        f"They can still count if they're back before the season ends, {ts(SEASON.end)}.",
        f"-# Last there at the {ts(_dec(22), 'd')} reset",
    ]


def test_whoever_left_too_early_reads_by_when_they_have_to_be_back():
    """There for 11 resets, 3 more needed: the last three are those of Dec 26, 27 and 28."""
    early = player("#E", "Early", 300, 5400)
    early = replace(early, moves=(Move(False, _dec(11, 12)),), in_clan=False)
    e, shown = one(early, event(), facts(ALICE, early))
    assert "has no place: they don't qualify right now." in shown
    assert field(e, "Doesn't qualify").split("\n") == [
        "⏱️ In the clan at **11** daily resets so far, **14** needed",
        f"❌ Not in the clan at the {ts(MID, 'd')} reset. "
        f"They can still count if they're back before the {ts(_dec(26), 'f')} reset and stay.",
        f"-# Last there at the {ts(_dec(11), 'd')} reset",
    ]
    _, shown = one(early, event(), facts(ALICE, early, as_of=_dec(26)), now=_dec(26, 12))
    assert "they can't qualify any more" in shown and "still count" not in shown


def test_days_the_bot_doesnt_know_may_be_enough_with_those_to_come():
    """There for 6 resets, 3 not known: with those, 5 more are needed, the last five of the season."""
    early = replace(player("#E", "Early", 300, 5400), moves=(Move(False, _dec(9, 12)),), in_clan=False)
    fx = facts(ALICE, early, as_of=_dec(23), known_from=_dec(3, 12))
    e, shown = one(early, event(), fx, now=_dec(23, 12))
    assert field(e, "Doesn't qualify").split("\n") == [
        "⚠️ In the clan at **6** daily resets so far, **14** needed. The bot can't tell about **3** more.",
        f"-# Not known: {ts(_dec(1), 'd')} – {ts(_dec(3), 'd')}",
        f"❌ Not in the clan at the {ts(_dec(23), 'd')} reset. "
        f"They can still count if they're back before the {ts(_dec(24), 'f')} reset and stay.",
        f"-# Last there at the {ts(_dec(9), 'd')} reset",
    ]
    _, shown = one(early, event(), fx, now=_dec(24, 6))  # that night's ranking is missing
    assert "Not in the clan at" in shown and "still count" not in shown


def test_nobody_is_told_to_come_back_who_wouldnt_count_then_either():
    """Out of the clan and of Legend League I: being back in the clan wouldn't be enough."""
    out = replace(GONE, legend_one=False)
    e, _ = one(out, event(), facts(ALICE, out))
    assert field(e, "Doesn't qualify").split("\n")[:2] == [
        "⚠️ No longer in Legend League I, so they drop out of the standings at the next reset",
        f"❌ Not in the clan at the {ts(MID, 'd')} reset",
    ]


def test_resets_after_the_last_one_they_were_there_that_arent_known_are_named():
    """The bot was away from Dec 21 to Dec 23, and at its first look after that they had left."""
    left = replace(BOB, moves=(Move(False, _dec(23, 12)),), in_clan=False)
    fx = replace(facts(ALICE, left), gaps=((_dec(20, 12), _dec(23, 12)),))
    e, _ = one(left, event(), fx)
    first, last, after = (ts(_dec(day), "d") for day in (20, 23, 21))
    shown = field(e, "Doesn't qualify").split("\n")[-1]
    assert shown == f"-# Last there at the {first} reset. Not known: {after} – {last}"


def test_until_the_last_reset_is_judged_nothing_is_said_as_final():
    """The season is over, but these standings are still those of the day before."""
    now, back = (
        SEASON.end + timedelta(minutes=2),
        replace(GONE, moves=(*GONE.moves, Move(True, _dec(27, 12)))),
    )
    fx = facts(ALICE, back, as_of=_dec(27))
    e, shown = one(ALICE, event(), fx, now=now, leader=False)
    assert "qualifies so far. Their place, and whether" in shown and field(e, "Qualifies so far")
    e, shown = one(back, event(), fx, now=now, leader=False)
    assert "they don't qualify right now." in shown and field(e, "Doesn't qualify")
    fx = facts(ALICE, back, as_of=SEASON.end)
    e, shown = one(ALICE, event(), fx, now=OVER, leader=False)
    assert "qualifies. Their place, and whether" in shown and field(e, "Qualified")


def test_whoever_has_joined_since_the_last_reset_only_has_to_wait_for_the_next_one():
    """New in the clan or back in it: they aren't told to come back."""
    new = player("#N", "New", 300, 5400, joined=_dec(10, 12))
    back = replace(new, moves=(Move(False, _dec(9, 12)), Move(True, _dec(10, 12))))
    for who in (new, back):
        e, shown = one(who, event(), facts(ALICE, who, as_of=_dec(10)), now=_dec(10, 14))
        assert "has no place: they don't qualify right now." in shown
        last = field(e, "Doesn't qualify").split("\n")[1]
        assert last == (
            f"❌ Not in the clan at the {ts(_dec(10), 'd')} reset. "
            "They're in the clan now: if they stay, they can count from the next one on."
        )


def test_too_few_days_that_cant_be_made_up_any_more():
    e, shown = one(LATE, event(), facts(ALICE, LATE))
    assert "they can't qualify any more." in shown
    assert field(e, "Doesn't qualify").split("\n") == [
        "❌ In the clan at only **4** daily resets so far, **14** needed: **8** is the most they can reach",
        f"-# There at the resets of {ts(_dec(21), 'd')} – {ts(_dec(24), 'd')}",
    ]
    new = player("#N", "New", 300, 5400, joined=_dec(24, 6))
    e, _ = one(new, event(), facts(ALICE, new))
    assert field(e, "Doesn't qualify").split("\n") == [
        "❌ In the clan at only **0** daily resets so far, **14** needed: **4** is the most they can reach",
        f"❌ Not in the clan at the {ts(MID, 'd')} reset",
    ]


def test_days_that_can_still_be_reached_arent_broken():
    soon = player("#S", "Soon", 300, 5400, joined=_dec(12, 12))
    e, shown = one(soon, event(), facts(ALICE, soon, as_of=_dec(20)), now=_dec(20, 6))
    assert "is **2nd** of 2 and would win" in shown
    assert "⏱️ In the clan at **8** daily resets so far, **14** needed" in field(e, "Qualifies so far")


def test_days_the_bot_missed_that_wouldnt_be_enough_are_named():
    """Joined on Dec 20, in a clan the bot has read since Dec 4: three resets before that are unknown."""
    late = replace(player("#U", "Unsure", 300, 5400, joined=_dec(19, 12)), moves=())
    moved = replace(late, moves=(Move(False, _dec(5)), Move(True, _dec(19, 12))))
    fx = facts(ALICE, moved, as_of=SEASON.end, official=True, known_from=_dec(3, 12))
    e, _ = one(fx.entrants[1], event(), fx)
    assert field(e, "Didn't qualify").split("\n") == [
        "❌ In the clan at only **10** daily resets, **14** needed. "
        "The **3** that the bot doesn't know about wouldn't be enough.",
        f"-# There at the resets of {ts(_dec(4), 'd')}, {ts(_dec(20), 'd')} – {ts(_dec(28), 'd')}",
        f"-# Not known: {ts(_dec(1), 'd')} – {ts(_dec(3), 'd')}",
    ]


def test_whoever_left_before_the_end_reads_when_they_were_last_there():
    left = replace(BOB, moves=(Move(False, _dec(27, 12)),), in_clan=False)
    e, _ = one(left, event(), facts(ALICE, left, as_of=SEASON.end, official=True))
    assert field(e, "Didn't qualify").split("\n") == [
        "❌ Not in the clan when the season ended",
        f"-# Last there at the {ts(_dec(27), 'd')} reset",
    ]


def test_no_days_needed_leaves_the_rule_out():
    e, _ = one(LATE, event(days_required=0), facts(ALICE, LATE))
    assert "daily resets" not in field(e, "Qualifies so far")


def test_what_the_bot_cant_tell_is_up_to_the_leaders():
    away = player("#U", "Unsure", 300, 5400, joined=_dec(20, 12))
    fx = facts(ALICE, replace(away, moves=()), as_of=SEASON.end, official=True, known_from=_dec(20))
    e, shown = one(fx.entrants[1], event(), fx)
    assert "would be **2nd** and win **$55** ($40 + $15), if the leaders count them." in shown
    assert field(e, "Not certain").split("\n") == [
        "✅ In the game's final ranking of Legend League I",
        "⚠️ In the clan at **9** daily resets, **14** needed. The bot can't tell about **19** more.",
        f"-# Not known: {ts(_dec(1), 'd')} – {ts(_dec(19), 'd')}",
        "✅ In the clan when the season ended",
    ]
    fx = facts(ALICE, BOB, as_of=SEASON.end, official=True, known_until=SEASON.end - timedelta(hours=1))
    e, _ = one(BOB, event(), fx)
    assert "⚠️ The bot can't tell whether they were in the clan when the season ended" in field(e, "Not")


def test_a_clan_the_bot_didnt_read_that_season_has_no_days_to_count():
    """0 days would read as if nobody had been there: the standings say it the same way."""
    fx = facts(ALICE, BOB, as_of=SEASON.end, official=True, known_from=OVER)
    e, _ = one(BOB, event(), fx, now=OVER + timedelta(days=1))
    assert field(e, "Not certain").split("\n") == [
        "✅ In the game's final ranking of Legend League I",
        "⚠️ **14** daily resets in the clan needed. "
        "The bot didn't read this clan that season, so it can't count them.",
        "⚠️ The bot can't tell whether they were in the clan when the season ended",
    ]
    fx = facts(ALICE, BOB, as_of=_dec(3), known_from=_dec(3, 12))
    e, _ = one(BOB, event(), fx, now=_dec(3, 13))
    assert field(e, "Not certain").split("\n")[1] == (
        "⏱️ **14** daily resets in the clan needed. The bot can't tell about the **3** so far."
    )


def test_whoever_dropped_out_of_the_league_reads_what_comes_of_it():
    """Leagues change on Mondays, the standings at the next reset. At the season's end it's no news: they
    change on that Monday too, and whoever is in the last ranking finished in Legend League I."""
    out = replace(BOB, legend_one=False)
    e, shown = one(out, event(), facts(ALICE, out))
    assert "is **2nd** of 2" in shown
    assert field(e, "Qualifies so far").split("\n")[0] == (
        "⚠️ No longer in Legend League I, so they drop out of the standings at the next reset"
    )
    for as_of in (SEASON.end, _dec(27)):  # the last reset's standings come a few minutes later
        e, _ = one(out, event(), facts(ALICE, out, as_of=as_of), now=SEASON.end + timedelta(minutes=3))
        assert "✅ In Legend League I when the season ended" in text_of(e)


def test_a_player_without_a_rank_reads_why():
    ev, fx = event(), facts(ALICE, LOW, MISSED)
    e, shown = one(LOW, ev, fx)
    assert "has no place: they have no rank." in shown and "-# #LOW" in shown
    assert field(e, "Doesn't qualify") == "❌ Not in Legend League I"
    e, shown = one(MISSED, ev, fx)
    assert "has no place yet: they have no rank." in shown
    assert field(e, "Not certain").startswith("⚠️ In Legend League I, but not in the last ranking")
    unread = replace(MISSED, legend_one=None)
    e, _ = one(unread, ev, facts(ALICE, unread))
    assert field(e, "Not certain").startswith("⚠️ The bot hasn't read their league yet")
    e, shown = one(MISSED, ev, facts(ALICE, MISSED, as_of=SEASON.end, official=True))
    assert "has no place: they have no rank." in shown
    assert field(e, "Didn't qualify") == "❌ Not in the game's final ranking of Legend League I"


def test_someone_without_a_rank_reads_the_other_rules_they_broke_too():
    gone = replace(LOW, moves=(Move(False, _dec(5, 12)),), in_clan=False)
    e, _ = one(gone, event(), facts(ALICE, gone, as_of=SEASON.end, official=True))
    assert [x[0] for x in field(e, "Didn't qualify").split("\n")] == ["❌", "❌", "-", "❌"]


def test_a_skipped_player_reads_who_decided_only_as_a_leader():
    skipped = replace(ALICE, decision=SKIP, reason="sold *it*", decided_by=77, decided_at=_dec(20))
    ev, fx = event(), facts(skipped, BOB)
    e, shown = one(skipped, ev, fx)
    assert "has no place: they don't qualify." in shown and "Otherwise they'd be **1st**" in shown
    assert field(e, "Doesn't qualify") == f"❌ Skipped by <@77> {ts(_dec(20), 'd')}: {md_name('sold *it*')}"
    e, shown = one(skipped, ev, fx, leader=False)
    assert field(e, "Doesn't qualify") == "❌ Skipped by the leaders"
    assert "77" not in shown and "sold" not in shown


def test_a_skipped_player_reads_the_rules_they_broke_too():
    """But not the days they still need: having them wouldn't change anything."""
    skipped = replace(GONE, decision=SKIP)
    e, _ = one(skipped, event(), facts(ALICE, skipped))
    assert field(e, "Doesn't qualify").split("\n") == [
        "❌ Skipped by a leader",
        f"❌ Not in the clan at the {ts(MID, 'd')} reset",
        f"-# Last there at the {ts(_dec(22), 'd')} reset",
    ]
    soon = replace(player("#S", "Soon", 300, 5400, joined=_dec(12, 12)), decision=SKIP)
    e, _ = one(soon, event(), facts(ALICE, soon, as_of=_dec(20)), now=_dec(20, 6))
    assert field(e, "Doesn't qualify") == "❌ Skipped by a leader"


def test_whoever_left_both_the_clan_and_legend_one_reads_both():
    gone = replace(GONE, rank=None, trophies=None, legend_one=False)
    e, shown = one(gone, event(), facts(ALICE, gone))
    assert field(e, "Doesn't qualify").split("\n") == [
        "❌ Not in Legend League I",
        f"❌ Not in the clan at the {ts(MID, 'd')} reset",
        f"-# Last there at the {ts(_dec(22), 'd')} reset",
    ]


def test_a_player_the_leaders_count_keeps_the_place():
    counted = replace(LATE, decision=COUNT, reason="was on vacation", decided_by=77, decided_at=OVER)
    ev, fx = event(), facts(counted, as_of=SEASON.end, official=True)
    e, shown = one(counted, ev, fx)
    assert "finished **1st** of 1 and wins" in shown
    first, *rest = field(e, "Counted by the leaders").split("\n")
    assert first == f"✅ Counted by <@77> {ts(OVER, 'd')}: was on vacation"
    assert rest[1] == "❌ In the clan at only **8** daily resets, **14** needed"
    e, shown = one(counted, ev, fx, leader=False)
    assert field(e, "Counted by the leaders") == "✅ Whatever the rules say"
    assert "vacation" not in shown and "77" not in shown and "❌" not in shown


def test_a_counted_player_without_a_rank_reads_that_the_rank_is_missing():
    counted = replace(MISSED, decision=COUNT, reason="was on vacation", decided_by=77, decided_at=OVER)
    fx = facts(ALICE, counted, as_of=SEASON.end, official=True)
    e, shown = one(counted, event(), fx, leader=False)
    assert "has no place: they have no rank." in shown
    assert field(e, "Counted by the leaders").split("\n") == [
        "✅ Whatever the rules say",
        "❌ Not in the game's final ranking of Legend League I",
    ]
    late = replace(counted, moves=(Move(True, _dec(22, 12)),))  # short of days too, which doesn't matter
    e, _ = one(late, event(), facts(ALICE, late), leader=False)
    assert field(e, "Counted by the leaders").split("\n") == [
        "✅ Whatever the rules say",
        "⚠️ In Legend League I, but not in the last ranking",
    ]


def test_places_that_arent_final_are_for_leaders_only():
    """Once the season is over, the standings show no places until the game has published its ranking."""
    fx, now = facts(ALICE, GONE, as_of=SEASON.end), OVER
    _, shown = one(ALICE, event(), fx, now=now)
    assert "is **1st** of 1 and would win" in shown and "The season is over" in shown
    _, shown = one(ALICE, event(), fx, now=now, leader=False)
    assert (
        "qualifies. Their place, and whether it wins a prize, comes with the game's final ranking." in shown
    )
    assert "1st" not in shown and "$" not in shown.split("Season")[0]
    _, shown = one(GONE, event(), fx, now=now, leader=False)
    assert "has no place: they didn't qualify." in shown and "Otherwise" not in shown
    unsure = facts(ALICE, as_of=SEASON.end, known_until=SEASON.end - timedelta(hours=1))
    _, shown = one(ALICE, event(), unsure, now=now, leader=False)
    assert "The leaders still have to decide whether they count." in shown and "1st" not in shown


def test_before_the_first_standings_there_is_no_place():
    e, shown = one(ALICE, event(), facts(ALICE, as_of=None), now=SEASON.start + timedelta(hours=2))
    assert "is in the event, but there are no standings yet." in shown
    assert "First standings after" in shown and not e.fields


def test_what_the_leaders_decided_shows_before_the_first_standings_too():
    skipped = replace(ALICE, decision=SKIP, reason="second account", decided_by=77, decided_at=_dec(1, 0))
    counted = replace(BOB, decision=COUNT, reason="on vacation", decided_by=77, decided_at=_dec(1, 0))
    fx, now = facts(skipped, counted, as_of=None), SEASON.start + timedelta(hours=2)
    when = ts(_dec(1, 0), "d")
    for who, theirs, leaders in (
        (skipped, "❌ Skipped by the leaders", f"❌ Skipped by <@77> {when}: second account"),
        (
            counted,
            "✅ Counted by the leaders, whatever the rules say",
            f"✅ Counted by <@77> {when}: on vacation",
        ),
    ):
        for leader, line in ((False, theirs), (True, leaders)):
            e, _ = one(who, event(), fx, now=now, leader=leader)
            assert e.description.split("\n")[1] == line


def test_what_everyone_reads_doesnt_link_to_a_post_only_leaders_see():
    posted = {"posted": "[]", "winners_channel_id": 200, "winners_message_id": 5}
    fx = facts(ALICE, as_of=SEASON.end, official=True)
    secret = event(channel_id=200, **posted)
    assert "discord.com/channels" in one(ALICE, secret, fx)[1]
    _, shown = one(ALICE, secret, fx, leader=False)
    assert "discord.com/channels" not in shown and "still have to confirm" not in shown
    assert "from the game's official ranking" in shown
    public = event(**{**posted, "winners_channel_id": 100})
    assert "[See the winners](" in one(ALICE, public, fx, leader=False)[1]


def test_the_answer_about_a_player_fits_whatever_happened():
    """Someone who came and went every day, with the longest name and reason there can be."""
    moves = [Move(i % 2 == 0, SEASON.start + timedelta(hours=12 * i)) for i in range(55)]
    moves = tuple(replace(m, at=m.at + timedelta(days=i // 2)) for i, m in enumerate(moves))
    who = Entrant("#LLLLLLLLL", "*" * 15, moves, rank=1, trophies=6000, decision=SKIP, decided_by=7)
    who = replace(who, reason="_" * 200, decided_at=OVER)
    long = tuple(Bracket(1, 1, (Part(text="x" * 40, count=n),)) for n in range(2, 3))
    e, _ = one(who, event(clan_prizes=long), facts(who, as_of=SEASON.end, official=True))
    assert len(e) <= 6000 and all(len(f.value) <= 1024 for f in e.fields) and len(e.description) <= 4096
