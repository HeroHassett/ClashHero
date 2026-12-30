from datetime import UTC, datetime, timedelta

import pytest

from clashhero.repos import roster_scoring as S
from clashhero.repos import roster_weights as W
from clashhero.repos.roster_weights import FACTORS, PRESETS
from clashhero.utils import ranked
from clashhero.utils.cwl_leagues import RULES

NOW = datetime(2026, 11, 7, 12, tzinfo=UTC)
CWL_FIRST = PRESETS["cwl_first"][1]
ONLY_STRENGTH = {f: (100 if f == "strength" else 0) for f in FACTORS}


# ------------------------------------------------------------------ math


def test_shrink_and_activity():
    assert S.shrink(None, 0, 0.4) == 0.4
    assert S.shrink(0.9, 0, 0.4) == 0.4
    assert S.shrink(1.0, 4, 0.5, k=4) == pytest.approx(0.75)
    assert S.shrink(0.0, 1000, 0.5) < 0.01

    assert S.activity_score(None) == S.NEUTRAL
    assert S.activity_score(0.5) == 1.0
    assert S.activity_score(S.INACTIVE_DAYS) == 0.0
    assert S.activity_score(7.5) == pytest.approx(0.5)
    assert S.days_since("2026-11-06T12:00:00+00:00", NOW) == pytest.approx(1.0)
    assert S.days_since(None, NOW) is None


def test_attack_value_properties():
    av = S.attack_value
    assert av(3, 100, 15, 16) > av(3, 100, 15, 15) > av(3, 100, 15, 14)  # hitting up counts most
    assert av(2, 95, 15, 15) > av(2, 55, 15, 15)  # destruction counts at equal stars
    assert av(0, 40, 15, 15) == 0 and av(3, 100, 16, 18) <= 1.0
    assert av(3, 100, 16, 18) == pytest.approx(1.0)  # the best possible attack
    assert av(3, 100, None, None) == av(3, 100, 15, 15)  # unknown TH counts as equal
    assert av(1, 100, 15, 15) < av(2, 50, 15, 15) < av(3, 100, 15, 15)
    assert all(0 <= av(s, d, 15, t) <= 1 for s in range(4) for d in (0, 50, 100) for t in range(10, 19))


def test_history_rates():
    h = S.History(war_used=2, war_available=2, cwl_used=0, cwl_available=1)
    assert h.reliability == 0.5  # a missed CWL attack counts as two misses
    assert S.History().reliability is None and S.History().cwl_avg_stars is None
    h = S.History(cwl_attacks=4, cwl_value=3.0, cwl_stars=10, war_attacks=2, war_value=1.0)
    assert h.cwl_avg_stars == 2.5
    assert S.History().empty and not h.empty


def test_strength_score():
    assert S.strength_score(16, 0.9, 0.1, (14, 16)) == pytest.approx(0.94)
    assert S.strength_score(14, None, None, (14, 16)) == pytest.approx(0.3)  # unknown: 0.5 sub-parts
    assert S.strength_score(16, 1.0, 0.0, (16, 16)) == 1.0  # one TH in the pool
    assert S.strength_score(None, 0.9, 0.1, (14, 16)) is None  # Town Hall unknown: not measured


# ------------------------------------------------------------------ history from seeded wars


class Seeder:
    def __init__(self, db):
        self.db = db
        self.order = 0

    async def war(self, type_="random", season=None, prep="2026-10-01", state="warEnded", clan="#C"):
        apm = 1 if type_ == "cwl" else 2
        return await self.db.execute(
            "INSERT INTO wars (clan_tag, war_type, cwl_season, state, preparation_start, "
            "attacks_per_member, result) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                clan,
                type_,
                season,
                state,
                f"{prep}T00:00:00+00:00",
                apm,
                "win" if state == "warEnded" else None,
            ),
        )

    async def member(self, war_id, tag, th=16, opponent=0):
        await self.db.execute(
            "INSERT INTO war_members (war_id, player_tag, name, town_hall, map_position, is_opponent) "
            "VALUES (?, ?, ?, ?, 1, ?)",
            (war_id, tag, tag[1:], th, opponent),
        )

    async def attack(self, war_id, tag, stars, a_th=16, d_th=16, opponent=0, destruction=None):
        self.order += 1
        destruction = destruction if destruction is not None else (100 if stars == 3 else 60)
        await self.db.execute(
            "INSERT INTO war_attacks (war_id, attack_order, attacker_tag, defender_tag, stars, "
            "destruction, is_fresh, attacker_th, defender_th, is_opponent, seen_at) "
            "VALUES (?, ?, ?, '#D', ?, ?, 1, ?, ?, ?, 'x')",
            (war_id, self.order, tag, stars, destruction, a_th, d_th, opponent),
        )


async def seed(db):
    s = Seeder(db)
    # CWL: 2026-07 is outside the last 3 seasons (and CWL never counts as a regular war)
    for season, stars in (("2026-07", 0), ("2026-09", 2), ("2026-10", 3)):
        w = await s.war("cwl", season, prep=f"{season}-02")
        await s.member(w, "#ACE")
        await s.attack(w, "#ACE", stars)
    dip = await s.war("cwl", "2026-10", prep="2026-10-03")
    await s.member(dip, "#ACE")
    await s.attack(dip, "#ACE", 3, a_th=16, d_th=15)  # a dip counts, for less
    await s.member(dip, "#MISS")  # in the lineup, never attacked
    live = await s.war("cwl", "2026-11", prep="2026-11-02", state="inWar")
    await s.member(live, "#ACE")
    await s.attack(live, "#ACE", 3)  # counts for quality; availability only once ended

    regular = await s.war("random", prep="2026-10-20")
    for tag in ("#ACE", "#MISS"):
        await s.member(regular, tag)
    await s.attack(regular, "#ACE", 3)
    await s.attack(regular, "#ACE", 3)
    await s.attack(regular, "#MISS", 1)
    await s.attack(regular, "#OPP", 3, opponent=1)  # their side

    ongoing = await s.war("random", prep="2026-11-06", state="inWar")
    await s.member(ongoing, "#MISS")  # no attacks yet, war not over

    friendly = await s.war("friendly", prep="2026-10-25")
    await s.member(friendly, "#ACE")
    await s.attack(friendly, "#ACE", 3)
    await s.attack(friendly, "#ACE", 3)

    old = await s.war("random", prep="2025-01-01")
    await s.member(old, "#ACE")
    await s.attack(old, "#ACE", 0)

    # another tracked clan's war where #ACE was the opponent
    theirs = await s.war("random", prep="2026-10-21", clan="#OTHER")
    await s.member(theirs, "#ACE", opponent=1)
    await s.attack(theirs, "#ACE", 0, opponent=1)


async def test_a_cwl_round_in_preparation_isnt_one_of_the_seasons(db):
    s = Seeder(db)
    await s.war("cwl", "2026-10", prep="2026-10-02")
    await s.war("cwl", "2026-11", prep="2026-11-02", state="preparation")
    assert await S.recent_cwl_seasons(db, 3) == ["2026-10"]  # nobody could attack yet


async def test_load_histories_from_seeded_wars(db):
    av = S.attack_value
    await seed(db)
    assert await S.recent_cwl_seasons(db, 3) == ["2026-11", "2026-10", "2026-09"]
    hist, seasons = await S.load_histories(db, ["#ACE", "#MISS", "#NOBODY"], cwl_seasons=3, now=NOW)
    assert seasons == ["2026-11", "2026-10", "2026-09"]
    ace = hist["#ACE"]
    # CWL: 09, 10, the dip and the live war (not 07: too old); no friendlies
    assert (ace.cwl_attacks, ace.cwl_triples, ace.cwl_stars) == (4, 3, 11)
    assert ace.cwl_value == pytest.approx(av(2, 60, 16, 16) + 2 * av(3, 100, 16, 16) + av(3, 100, 16, 15))
    assert (ace.cwl_used, ace.cwl_available) == (3, 3)  # ended CWL wars only
    # regular wars: only the random war in the window (no CWL, friendly, old or opponent attacks)
    assert (ace.war_attacks, ace.war_triples, ace.war_stars) == (2, 2, 6)
    assert ace.war_value == pytest.approx(2 * av(3, 100, 16, 16))
    assert ace.war_levels == {16: S.Attacks(2, 2, 6, 200, ace.war_value)} and ace.war_avg_level == 16
    assert (ace.war_used, ace.war_available) == (2, 2)
    miss = hist["#MISS"]
    assert (miss.cwl_attacks, miss.cwl_used, miss.cwl_available) == (0, 0, 1)
    assert (miss.war_attacks, miss.war_stars, miss.war_used, miss.war_available) == (1, 1, 1, 2)
    assert miss.reliability == pytest.approx(1 / 4)
    assert "#NOBODY" not in hist and "#OPP" not in hist

    hist1, seasons1 = await S.load_histories(db, ["#ACE"], cwl_seasons=1, now=NOW)
    assert seasons1 == ["2026-11"]
    assert (hist1["#ACE"].cwl_attacks, hist1["#ACE"].cwl_available) == (1, 0)


async def test_another_clans_new_cwl_doesnt_push_out_the_last_one_of_these_players(db):
    s = Seeder(db)
    for season in ("2026-11", "2026-12"):
        w = await s.war("cwl", season, prep=f"{season}-02")
        await s.member(w, "#ACE")
        await s.attack(w, "#ACE", 3)
    january = await s.war("cwl", "2027-01", prep="2027-01-01", state="inWar", clan="#OTHER")
    await s.member(january, "#NEW")
    now = datetime(2027, 1, 3, 6, tzinfo=UTC)
    hist, seasons = await S.load_histories(db, ["#ACE"], cwl_seasons=1, now=now)
    assert seasons == ["2026-12"] and hist["#ACE"].cwl_attacks == 1
    # someone who already plays the new one brings it in
    _, seasons = await S.load_histories(db, ["#ACE", "#NEW"], cwl_seasons=2, now=now)
    assert seasons == ["2027-01", "2026-12"]


async def test_a_cwl_a_player_was_only_an_opponent_in_isnt_one_of_theirs(db):
    """Their attacks there aren't counted, so it would push out a CWL that is."""
    s = Seeder(db)
    await s.member(await s.war("cwl", "2026-12", prep="2026-12-02"), "#ACE")
    january = await s.war("cwl", "2027-01", prep="2027-01-02", clan="#OTHER")
    await s.member(january, "#ACE", opponent=1)
    now = datetime(2027, 1, 12, tzinfo=UTC)
    _, seasons = await S.load_histories(db, ["#ACE"], cwl_seasons=1, now=now)
    assert seasons == ["2026-12"]


async def test_load_histories_empty_db(db):
    hist, seasons = await S.load_histories(db, ["#A"], now=NOW)
    assert hist == {} and seasons == []


# ------------------------------------------------------------------ scoring


def cand(tag, th=16, heroes=300, seen=NOW, **kw):
    return S.Candidate(tag, tag[1:], th, heroes, seen.isoformat() if seen else None, **kw)


def score(cands, hist=None, weights=CWL_FIRST, clan="#CLAN", tracked=True):
    return S.score_candidates(cands, hist or {}, NOW, weights, roster_clan_tag=clan, clan_tracked=tracked)


def by_tag(scored, factor):
    return {s.candidate.tag: s.parts[factor] for s in scored}


def test_empty_history_pool_is_neutral_and_flagged():  # Review Focus 1
    out = score([cand("#A", th=16), cand("#B", th=15)])
    for s in out:
        assert all(s.parts[f] == 0.5 for f in ("cwl", "war", "reliability"))
        assert {"cwl", "war", "reliability"} <= s.no_data
    assert [s.candidate.tag for s in out] == ["#A", "#B"]


def test_history_factors_rank_proven_over_unknown_over_poor():
    hist = {
        "#VET": S.History(cwl_attacks=14, cwl_value=13.0, war_attacks=40, war_value=34.0,
                          cwl_used=14, cwl_available=14, war_used=40, war_available=40),
        "#BAD": S.History(cwl_attacks=14, cwl_value=6.0, war_attacks=40, war_value=20.0,
                          cwl_used=10, cwl_available=14, war_used=30, war_available=40),
        "#LUCKY": S.History(cwl_attacks=1, cwl_value=1.0, war_attacks=1, war_value=1.0,
                            cwl_used=1, cwl_available=1, war_used=1, war_available=1),
    }  # fmt: skip
    ranked = score([cand("#BAD"), cand("#NEW"), cand("#LUCKY"), cand("#VET")], hist)
    order = [s.candidate.tag for s in ranked]
    assert order[0] == "#VET" and order[-1] == "#BAD" and order.index("#LUCKY") > order.index("#VET")
    new = next(s for s in ranked if s.candidate.tag == "#NEW")
    assert new.history.empty and {"cwl", "war", "reliability"} <= new.no_data
    assert not ({"cwl", "war", "reliability"} & ranked[0].no_data)
    for f in ("cwl", "war", "reliability"):  # no history = the pool's typical value
        values = sorted(s.parts[f] for s in ranked if s.candidate.tag != "#NEW")
        assert values[0] <= new.parts[f] <= values[-1]
    assert all(0 <= v <= 1 for s in ranked for v in s.parts.values())
    assert all(0 <= s.score <= 100 for s in ranked)


def cwl_attacks(**players):
    """Histories from CWL attacks: tag -> [(league, stars, destruction), ...]."""
    rows = [
        {"attacker_tag": f"#{tag}", "stars": stars, "destruction": destruction, "attacker_th": 18,
         "defender_th": 18, "war_type": "cwl", "cwl_season": "2026-10", "preparation_start": None,
         "league": league}
        for tag, attacks in players.items() for league, stars, destruction in attacks
    ]  # fmt: skip
    return S.build_histories(rows, [], cwl_seasons=["2026-10"], since=NOW)


def cwl_parts(*without, **players):
    pool = [cand(f"#{tag}") for tag in (*players, *without)]
    return by_tag(score(pool, cwl_attacks(**players)), "cwl")


LEGEND, TITAN_1, CRYSTAL_1 = "Legend League", "Titan League I", "Crystal League I"
PERFECT_WEEK, AVERAGE_WEEK = [(3, 100)] * 7, [(3, 100)] * 4 + [(2, 80)] * 3


def week(league, attacks):
    return [(league, *attack) for attack in attacks]


@pytest.mark.parametrize("lower", [*list(RULES)[:-1], "Unranked"])
def test_20_stars_in_legend_league_beat_21_in_any_lower_one(lower):
    twenty = [(3, 100)] * 6 + [(2, 50)]  # the least that 20 stars can be
    parts = cwl_parts(TOP=week(LEGEND, twenty), LOW=week(lower, PERFECT_WEEK))
    assert parts["#TOP"] > parts["#LOW"]


def test_cwl_goes_by_the_average_day_not_the_total():
    parts = cwl_parts(
        SIX=week(TITAN_1, [(3, 100)] * 6),  # 18 stars in 6 days
        SEVEN=week(TITAN_1, [(3, 100)] * 6 + [(2, 90)]),  # 20 in 7
        ONE=week(TITAN_1, [(3, 100)]),  # one perfect day proves less
        **{name: week(TITAN_1, AVERAGE_WEEK) for name in ("AVG1", "AVG2", "AVG3")},
    )
    assert parts["#SIX"] > parts["#SEVEN"] > parts["#ONE"]


def test_more_destruction_wins_at_the_same_stars():
    def attacks(destruction):
        return week(LEGEND, [(3, 100)] * 3 + [(2, destruction)] * 2)  # 2.6 stars a day

    parts = cwl_parts(HIGH=attacks(95), LOW=attacks(70))
    assert parts["#HIGH"] > parts["#LOW"]


def test_the_league_makes_no_difference_when_all_played_in_the_same():
    def pool(league):
        return cwl_parts("NEW", A=week(league, PERFECT_WEEK), B=week(league, [(2, 80)] * 7))

    assert pool(LEGEND) == pytest.approx(pool(CRYSTAL_1))
    assert pool(LEGEND) == pytest.approx(pool(None))


def test_each_cwl_attack_counts_in_its_own_league():
    parts = cwl_parts(
        TOP=week(LEGEND, PERFECT_WEEK),
        BOTH=week(LEGEND, [(3, 100)] * 4) + week(CRYSTAL_1, [(3, 100)] * 3),
        LOW=week(CRYSTAL_1, PERFECT_WEEK),
    )
    assert parts["#TOP"] > parts["#BOTH"] > parts["#LOW"]


def test_good_days_in_a_lower_league_never_hurt():
    parts = [
        cwl_parts(TOP=week(LEGEND, AVERAGE_WEEK), LOW=week(CRYSTAL_1, [(3, 100)] * n))["#LOW"]
        for n in range(1, 8)
    ]
    assert parts == sorted(parts) and parts[0] < parts[-1]


def test_nobody_without_cwl_attacks_beats_a_good_record():
    """They count as average in the lowest league the others played in."""
    top = {"A": week(LEGEND, AVERAGE_WEEK), "B": week(LEGEND, AVERAGE_WEEK)}
    parts = cwl_parts("NEW", GOOD=week(CRYSTAL_1, PERFECT_WEEK), **top)
    assert parts["#A"] > parts["#GOOD"] > parts["#NEW"]
    same = cwl_parts("NEW", BAD=week(LEGEND, [(2, 60)] * 7), **top)  # all in one league
    assert same["#NEW"] == pytest.approx(same["#A"]) and same["#NEW"] > same["#BAD"]


def test_a_league_nobody_knows_counts_as_a_usual_one():
    players = dict(
        A=week(LEGEND, PERFECT_WEEK), B=week(LEGEND, PERFECT_WEEK), C=week(CRYSTAL_1, PERFECT_WEEK)
    )
    parts = cwl_parts(X=week(None, PERFECT_WEEK), Y=week("Diamond League", PERFECT_WEEK), **players)
    assert parts["#X"] == parts["#Y"] == pytest.approx(parts["#A"])


def war_parts(*without, **players):
    """The War factor of each player, from (stars, destruction, own Town Hall, Town Hall hit) per attack."""
    rows = [
        {"attacker_tag": f"#{tag}", "stars": stars, "destruction": destruction, "attacker_th": own,
         "defender_th": hit, "war_type": "random", "cwl_season": None, "preparation_start": NOW,
         "league": None}
        for tag, attacks in players.items() for stars, destruction, own, hit in attacks
    ]  # fmt: skip
    pool = [cand(f"#{tag}") for tag in (*players, *without)]
    return by_tag(score(pool, S.build_histories(rows, [], cwl_seasons=[], since=NOW)), "war")


def test_a_war_attack_counts_less_the_lower_the_town_hall_it_hit():
    same = [(3, 100), (2, 85), (2, 78), (3, 100)]
    parts = war_parts(**{f"TH{th}": [(*a, th, th) for a in same] for th in (19, 18, 17)})
    assert parts["#TH18"] == pytest.approx(0.85 * parts["#TH19"])
    assert parts["#TH17"] == pytest.approx(0.85 * parts["#TH18"])


def test_somewhat_better_wars_against_a_lower_town_hall_dont_win():
    parts = war_parts(
        LOWER=[(3, 100, 18, 18)] * 5 + [(2, 90, 18, 18)] * 3,
        TOP=[(3, 100, 19, 19)] * 4 + [(2, 85, 19, 19)] * 4,
    )
    assert parts["#TOP"] > parts["#LOWER"]


def test_the_town_hall_hit_makes_no_difference_when_all_hit_the_same():
    good, fair = [(3, 100, 16, 16)] * 8, [(3, 100, 16, 16)] * 4 + [(2, 80, 16, 16)] * 4
    parts = war_parts(GOOD=good, FAIR=fair)
    value = S.attack_value(3, 100, 16, 16)
    assert parts["#GOOD"] > parts["#FAIR"] and parts["#GOOD"] == pytest.approx(value, abs=0.06)


def test_more_destruction_wins_in_wars_at_the_same_stars():
    parts = war_parts(HIGH=[(2, 95, 19, 19)] * 8, LOW=[(2, 60, 19, 19)] * 8)
    assert parts["#HIGH"] > parts["#LOW"]


def test_few_war_attacks_dont_hide_that_they_hit_low_town_halls():
    top = {f"T{n}": [(3, 100, 19, 19)] * 4 + [(2, 80, 19, 19)] * 4 for n in range(3)}
    parts = war_parts(ONE=[(3, 100, 15, 15)], **top)
    assert parts["#ONE"] < 0.65 * parts["#T0"]


def test_no_war_attacks_count_as_the_usual_ones_here():
    top = {f"T{n}": [(3, 100, 19, 19)] * 4 + [(2, 80, 19, 19)] * 4 for n in range(3)}
    parts = war_parts("NONE", LOW=[(3, 100, 15, 15)] * 8, **top)
    assert parts["#NONE"] == pytest.approx(parts["#T0"])  # not pulled down by the one who hits TH15


LEGEND_ONE, LEGEND_TWO, LEGEND_THREE = "Legend League I", "Legend League II", "Legend League III"


def in_league(league, *attacks):
    """Ranked attacks made in ``league`` (None: below Legend League I, not known in which)."""
    out = S.Attacks()
    for stars, destruction in attacks:
        out.add(stars, destruction, S.attack_quality(stars, destruction))
    return {league: out}


GOOD, FAIR = [(3, 100)] * 6 + [(2, 90)] * 2, [(3, 100)] * 4 + [(2, 80)] * 4


def test_legend_goes_by_attacks_only():
    pool = [cand(t, league="Legend League I") for t in ("#GOOD", "#FAIR", "#LOWPCT")]
    hist = {
        "#GOOD": S.History(ranked=in_league(LEGEND_ONE, *GOOD)),
        "#FAIR": S.History(ranked=in_league(LEGEND_ONE, *FAIR)),
        "#LOWPCT": S.History(ranked=in_league(LEGEND_ONE, *[(3, 100)] * 4, *[(2, 55)] * 4)),  # the same stars
    }
    parts = by_tag(score(pool, hist, PRESETS["legends"][1]), "legend")
    assert parts["#GOOD"] > parts["#FAIR"] > parts["#LOWPCT"]


def test_the_same_legend_attacks_count_less_in_a_lower_league():
    leagues = ("Legend I", "Legend League II", "Legend League III", "Electro League 33", "Dragon League 28")
    pool = [cand(f"#{n}", league=league) for n, league in enumerate(leagues)]
    hist = {c.tag: S.History(ranked=in_league(None, *FAIR)) for c in pool[1:]}
    hist["#0"] = S.History(ranked=in_league(LEGEND_ONE, *FAIR))
    parts = [by_tag(score(pool, hist), "legend")[c.tag] for c in pool]
    assert parts == sorted(parts, reverse=True) and len(set(parts)) == 5 and parts[-1] > 0
    assert parts[1] == pytest.approx(0.75 * parts[0])


def test_ranked_attacks_count_at_the_league_they_were_made_in():
    """Not at the one the player is in now: moving up alone adds nothing, and dropping out takes nothing."""
    pool = [
        cand("#TOP", league=LEGEND_ONE),
        cand("#UP", league=LEGEND_ONE),  # just promoted, no attack there yet
        cand("#TWO", league=LEGEND_TWO),
        cand("#DOWN", league=LEGEND_THREE),  # dropped out of Legend League I
        cand("#BOTH", league=LEGEND_ONE),  # half before and half after the promotion
    ]
    made = {
        "#TOP": in_league(LEGEND_ONE, *FAIR),
        "#UP": in_league(LEGEND_TWO, *FAIR),
        "#TWO": in_league("Legend II", *FAIR),  # as it was called before
        "#DOWN": in_league(LEGEND_ONE, *FAIR),
        "#BOTH": in_league(LEGEND_ONE, *FAIR[::2]) | in_league(LEGEND_TWO, *FAIR[1::2]),
    }
    parts = by_tag(score(pool, {tag: S.History(ranked=r) for tag, r in made.items()}), "legend")
    assert parts["#DOWN"] == pytest.approx(parts["#TOP"])
    assert parts["#UP"] == pytest.approx(parts["#TWO"]) == pytest.approx(0.75 * parts["#TOP"])
    assert parts["#BOTH"] == pytest.approx((parts["#TOP"] + parts["#UP"]) / 2)


def test_somebody_moving_up_changes_nobodys_points():
    """Until they attack there: what counts in full is the highest league with attacks."""
    pool = [cand("#UP", league=LEGEND_TWO), cand("#TWO", league=LEGEND_TWO), cand("#3", league=LEGEND_THREE)]
    hist = {c.tag: S.History(ranked=in_league(c.league, *FAIR)) for c in pool}
    before = by_tag(score(pool, hist), "legend")
    moved_up = [cand("#UP", league=LEGEND_ONE), *pool[1:]]
    assert by_tag(score(moved_up, hist), "legend") == before
    newcomer = [*pool, cand("#NEW", league=LEGEND_ONE)]  # an average attack in their own league
    after = by_tag(score(newcomer, hist), "legend")
    assert after["#TWO"] == pytest.approx(0.75 * before["#TWO"]) and after["#NEW"] > after["#TWO"]


def test_ranked_attacks_of_an_unknown_league_count_as_the_current_one():
    pool = [cand("#UP", league=LEGEND_ONE), cand("#TWO", league=LEGEND_TWO), cand("#3", league=LEGEND_THREE)]
    hist = {c.tag: S.History(ranked=in_league(None, *FAIR)) for c in pool}
    hist["#3"].ranked |= in_league(LEGEND_THREE, *FAIR)
    parts = by_tag(score(pool, hist), "legend")
    assert parts["#UP"] == pytest.approx(parts["#TWO"])  # moved up from there
    assert {k: a.count for k, a in S.ranked_attacks(LEGEND_THREE, hist["#3"]).items()} == {LEGEND_THREE: 16}


def test_recorded_attacks_still_count_after_a_drop_to_a_league_that_is_not_recorded():
    pool = [
        cand("#TOP", league="Legend League I"),
        cand("#LOW", league="Titan League 27"),
        cand("#NO", league=None),
    ]
    hist = {c.tag: S.History(ranked=in_league(None, *FAIR)) for c in pool[1:]}
    hist["#TOP"] = S.History(ranked=in_league(LEGEND_ONE, *FAIR))
    parts = by_tag(score(pool, hist), "legend")
    lowest = ranked.attack_share("Dragon League 28")
    assert parts["#LOW"] == parts["#NO"] == pytest.approx(lowest * parts["#TOP"])


def test_legend_without_attacks():
    pool = [
        cand("#A", league="Legend League I"),
        cand("#NEW", league="Legend League I"),  # none recorded: the usual attacks in their league
        cand("#LOW", league="Titan League 27"),  # its battles aren't recorded
        cand("#UNREAD", league=None),  # like the lowest league the others attacked in
    ]
    out = {s.candidate.tag: s for s in score(pool, {"#A": S.History(ranked=in_league(LEGEND_ONE, *FAIR))})}
    assert out["#NEW"].parts["legend"] == pytest.approx(out["#A"].parts["legend"])
    assert "legend" in out["#NEW"].no_data and "legend" not in out["#A"].no_data
    low = ranked.attack_share("Titan League 27")
    assert out["#LOW"].parts["legend"] == pytest.approx(low * out["#NEW"].parts["legend"])
    assert "legend" in out["#LOW"].no_data
    assert out["#UNREAD"].parts["legend"] == out["#NEW"].parts["legend"]
    assert "legend" in out["#UNREAD"].no_data
    nobody = {s.candidate.tag: s for s in score(pool)}  # no attacks at all: only the league counts
    assert all("legend" in s.no_data for s in nobody.values())
    assert nobody["#A"].parts["legend"] == 0.5
    assert nobody["#LOW"].parts["legend"] == nobody["#UNREAD"].parts["legend"] == pytest.approx(0.5 * low)


def test_the_highest_ranked_league_among_the_players_counts_in_full():
    pool = [cand("#D30", league="Dragon League 30"), cand("#D28", league="Dragon League 28")]
    parts = by_tag(score(pool, {c.tag: S.History(ranked=in_league(None, *FAIR)) for c in pool}), "legend")
    legend = [cand("#D30", league="Legend League I")]
    full = by_tag(score(legend, {"#D30": S.History(ranked=in_league(LEGEND_ONE, *FAIR))}), "legend")
    assert parts["#D30"] == pytest.approx(full["#D30"]) and parts["#D28"] == pytest.approx(
        0.9625 * 0.97 * parts["#D30"]
    )


def test_home_clan_credit():
    pool = [
        cand("#J15", clan_tag="#CLAN", joined_at=(NOW - timedelta(days=15)).isoformat()),
        cand("#J40", clan_tag="#CLAN", joined_at=(NOW - timedelta(days=40)).isoformat()),
        cand("#OLD", clan_tag="#CLAN"),
        cand("#OUT", clan_tag="#ELSE", joined_at=(NOW - timedelta(days=99)).isoformat()),
        cand("#NONE"),
    ]
    assert by_tag(score(pool), "home") == pytest.approx(
        {"#J15": 0.75, "#J40": 1.0, "#OLD": 1.0, "#OUT": 0.0, "#NONE": 0.0}
    )
    untracked = score(pool, tracked=False)
    assert all(s.parts["home"] == 0.5 and "home" in s.no_data for s in untracked)


def test_strength_mix():
    pool = [
        cand("#T16", th=16, hero_pct=0.9, rushed_pct=0.1),
        cand("#T14", th=14),
        cand("#T15", th=15, hero_pct=1.0, rushed_pct=0.0),
    ]
    assert by_tag(score(pool), "strength") == pytest.approx({"#T16": 0.94, "#T14": 0.3, "#T15": 0.8})


def test_unknown_town_hall_gets_the_pool_typical_strength():
    pool = [
        cand("#T16", th=16, hero_pct=0.9, rushed_pct=0.1),
        cand("#T14", th=14),
        cand("#T15", th=15, hero_pct=1.0, rushed_pct=0.0),
        cand("#NOTH", th=None),
    ]
    out = {s.candidate.tag: s for s in score(pool)}
    assert out["#NOTH"].parts["strength"] == pytest.approx(0.8)  # median of 0.94, 0.3 and 0.8
    assert "strength" in out["#NOTH"].no_data and "strength" not in out["#T14"].no_data
    (alone,) = score([cand("#NOTH", th=None)])
    assert alone.parts["strength"] == S.NEUTRAL and "strength" in alone.no_data


def test_activity_unknown_is_flagged():
    out = {s.candidate.tag: s for s in score([cand("#SEEN"), cand("#NEVER", seen=None)])}
    assert out["#SEEN"].parts["activity"] == 1.0 and "activity" not in out["#SEEN"].no_data
    assert out["#NEVER"].parts["activity"] == S.NEUTRAL and "activity" in out["#NEVER"].no_data


def test_weights_drive_the_score():
    s = score([cand("#A", hero_pct=0.7, rushed_pct=0.2)], weights=ONLY_STRENGTH)[0]
    assert s.score == pytest.approx(100 * s.parts["strength"])
    assert s.weights == ONLY_STRENGTH


def test_ties_break_on_town_hall_heroes_then_name():
    pool = [cand("#B"), cand("#A"), cand("#H", heroes=400), cand("#T", th=17)]
    ranked = score(pool, weights={**ONLY_STRENGTH, "strength": 0, "activity": 100})
    assert [s.candidate.tag for s in ranked] == ["#T", "#H", "#A", "#B"]


# ------------------------------------------------------------------ picking

GROUPS = S.Lineup(1, None, 2)  # not a CWL roster: test_roster_rotators.py has those


def test_pick_by_score():
    ranked = score([cand(f"#P{i}", th=10 + i) for i in range(6)], weights=ONLY_STRENGTH)
    top, _, subs = S.pick(ranked, 3, 2, groups=GROUPS)
    assert [s.candidate.tag for s in top] == ["#P5", "#P4", "#P3"]
    assert [s.candidate.tag for s in subs] == ["#P2", "#P1"]


def test_pick_keeps_locked_players_where_they_are():
    pool = [cand(f"#P{i}", th=10 + i) for i in range(2, 6)] + [
        cand("#X", th=9, locked=True, group_id=1),  # locked in Confirmed, lowest score
        cand("#Y", th=17, locked=True, group_id=3),  # locked elsewhere, best score
        cand("#Z", th=8, locked=True, group_id=2),  # locked in Substitutes
    ]
    ranked = score(pool, weights=ONLY_STRENGTH)
    conf, _, subs = S.pick(ranked, 3, 1, groups=GROUPS)
    assert [s.candidate.tag for s in conf] == ["#X", "#P5", "#P4"]
    assert [s.candidate.tag for s in subs] == ["#Z"]
    conf, _, subs = S.pick(ranked, 3, 2, groups=GROUPS)
    assert [s.candidate.tag for s in subs] == ["#Z", "#P3"]


def test_pick_more_locked_than_size_keeps_all():  # Review Focus 3
    locked = [cand(f"#L{i}", th=10, locked=True, group_id=1) for i in range(4)]
    ranked = score(locked + [cand("#FREE", th=17)], weights=ONLY_STRENGTH)
    conf, _, subs = S.pick(ranked, 3, 1, groups=GROUPS)
    assert len(conf) == 4 and all(s.candidate.locked for s in conf)
    assert [s.candidate.tag for s in subs] == ["#FREE"]


def test_pick_without_groups_places_no_locked_player():
    ranked = score([cand("#L", th=17, locked=True, group_id=1), cand("#F")], weights=ONLY_STRENGTH)
    conf, _, subs = S.pick(ranked, 1, 1, groups=S.Lineup(None, None, None))
    assert [s.candidate.tag for s in conf] == ["#F"] and subs == []


# ------------------------------------------------------------------ eligibility and rows


def test_split_eligible():
    roster = {"min_th": 14, "max_th": None, "min_heroes": None, "allow_unlinked": 0, "allow_multi_signup": 0}
    cands = [cand("#LOWTH", th=13), cand("#NOLINK"), cand("#ELSEWHERE"), cand("#OK")]
    ok, excluded = S.split_eligible(
        roster, cands, linked={"#LOWTH", "#ELSEWHERE", "#OK"}, other_rosters={"#ELSEWHERE": "CWL 2"}
    )
    assert [c.tag for c in ok] == ["#OK"]
    reasons = {c.tag: r for c, r in excluded}
    assert reasons["#LOWTH"].startswith("needs TH14")
    assert reasons["#NOLINK"] == "not linked to a Discord user"
    assert reasons["#ELSEWHERE"] == "already on CWL 2"

    relaxed = {**roster, "allow_unlinked": 1, "allow_multi_signup": 1}
    ok, excluded = S.split_eligible(relaxed, cands, linked=set(), other_rosters={"#ELSEWHERE": "x"})
    assert len(ok) == 3 and [c.tag for c, _ in excluded] == ["#LOWTH"]


def test_candidate_from_row():
    row = {
        "player_tag": "#A",
        "name": None,
        "town_hall": 16,
        "heroes_total": 320,
        "last_seen": None,
        "user_id": 5,
        "group_name": "Confirmed",
    }
    c = S.Candidate.from_row(row)
    assert (c.name, c.town_hall, c.heroes, c.user_id, c.group) == (
        "#A",
        16,
        320,
        5,
        "Confirmed",
    )
    assert (c.locked, c.group_id, c.hero_pct, c.league) == (False, None, None, None)
    full = S.Candidate.from_row(
        {**row, "group_id": 3, "locked": 1, "clan_tag": "#C", "league": "Legend League I",
         "hero_pct": 0.8, "rushed_pct": 0.05}
    )  # fmt: skip
    assert (full.group_id, full.locked, full.clan_tag) == (3, True, "#C")
    assert (full.league, full.hero_pct, full.rushed_pct) == ("Legend League I", 0.8, 0.05)


# ------------------------------------------------------------------ pool loaders


async def test_ranked_attacks_of_the_last_weeks_without_today(db):
    """It's November 7, 12:00 UTC: that day's attacks may not all be made yet."""
    rows = [
        ("2026-11-07", "attack", 0, 20, "legend"),  # today
        ("2026-11-06", "attack", 3, 100, "legend"),
        ("2026-11-06", "defense", 0, 10, "legend"),  # what others did to them never counts
        ("2026-10-10", "attack", 2, 80, "ranked"),  # before a promotion
        ("2026-10-09", "attack", 0, 20, "ranked"),  # over four weeks ago
        ("2026-11-05", "attack", None, None, "legend"),  # only the trophies are known
    ]
    for day, kind, stars, destruction, battle in rows:
        await db.execute(
            "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, trophies_after, "
            "occurred_at, battle_type, stars, destruction) VALUES ('#A', ?, 's', ?, 30, 5000, ?, ?, ?, ?)",
            (day, kind, f"{day}T10:00:00+00:00", battle, stars, destruction),
        )

    async def made(now=NOW, **kw):
        h = (await S.load_histories(db, ["#A", "#B"], now=now, **kw))[0].get("#A") or S.History()
        return {league: (a.count, a.stars, a.destruction, a.value) for league, a in h.ranked.items()}

    assert await made() == {LEGEND_ONE: (1, 3, 100, 1.0), None: (1, 2, 80, pytest.approx(0.7))}
    assert (await made(ranked_weeks=5))[None] == (
        2,
        2,
        100,
        pytest.approx(0.7),
    )  # without a star: worth nothing
    assert await made(ranked_weeks=1) == {LEGEND_ONE: (1, 3, 100, 1.0)}
    early = datetime(2026, 11, 7, 4, 59, tzinfo=UTC)  # still the legend day of the 6th
    assert LEGEND_ONE not in await made(early)


async def test_the_league_of_a_cwl_attack(db):
    """The one recorded for that season, else for the next season on record, else the clan's league now."""
    s = Seeder(db)
    for clan, now in (("#C", "Titan League I"), ("#OTHER", "Crystal League I"), ("#NEW", None)):
        await db.execute(
            "INSERT INTO clans (clan_tag, name, war_league, updated_at) VALUES (?, ?, ?, 'x')",
            (clan, clan, now),
        )
    for season, league in (("2026-10", "Legend League"), ("2026-11", "Titan League II")):
        await db.execute("INSERT INTO cwl_season_leagues VALUES ('#C', ?, ?, 'x')", (season, league))
    for season, clan, stars in (("2026-09", "#C", 1), ("2026-10", "#C", 3), ("2026-11", "#C", 2),
                                ("2026-10", "#OTHER", 3), ("2026-10", "#NEW", 2)):  # fmt: skip
        war = await s.war("cwl", season, prep=f"{season}-02", clan=clan)
        await s.member(war, "#ACE")
        await s.attack(war, "#ACE", stars)
    h = (await S.load_histories(db, ["#ACE"], now=NOW))[0]["#ACE"]
    assert {league: (a.count, a.stars) for league, a in h.cwl_leagues.items()} == {
        "Legend League": (2, 4), "Titan League II": (1, 2), "Crystal League I": (1, 3), None: (1, 2),
    }  # fmt: skip


async def test_clan_joins_is_the_start_of_the_stay_in_that_clan(db):
    events = [
        ("#CLAN", "#A", "join", "2026-09-01T00:00:00+00:00"),
        ("#CLAN", "#A", "leave", "2026-09-10T00:00:00+00:00"),
        ("#CLAN", "#A", "join", "2026-10-01T00:00:00+00:00"),
        ("#CLAN", "#A", "leave", "2026-10-20T18:00:00+00:00"),  # out for an hour
        ("#CLAN", "#A", "join", "2026-10-20T19:00:00+00:00"),
        ("#OTHER", "#A", "join", "2026-11-01T00:00:00+00:00"),  # another clan
        ("#OTHER", "#B", "join", "2026-11-01T00:00:00+00:00"),
    ]
    for e in events:
        await db.execute(
            "INSERT INTO clan_membership_events (clan_tag, player_tag, kind, occurred_at) VALUES (?,?,?,?)", e
        )
    assert await S.clan_joins(db, "#CLAN", ["#A", "#B"]) == {"#A": "2026-10-01T00:00:00+00:00"}


async def test_history_counts(db):
    await seed(db)
    seasons = await S.recent_cwl_seasons(db, 3)
    since = NOW - timedelta(days=S.WAR_LOOKBACK_DAYS)
    # CWL: 09, 10, the dip, the live 11 war; regular: the random war and the ongoing one (#MISS)
    assert await S.history_counts(db, ["#ACE", "#MISS"], seasons, since) == (4, 2)
    prep = await Seeder(db).war("random", prep="2026-11-07", state="preparation")
    await Seeder(db).member(prep, "#ACE")  # a war that hasn't started is no history yet
    assert await S.history_counts(db, ["#ACE"], seasons, since) == (4, 1)  # not the opponent war
    assert await S.history_counts(db, ["#NOBODY"], seasons, since) == (0, 0)
    assert await S.history_counts(db, [], seasons, since) == (0, 0)


async def test_wars_in_preparation_arent_history(db):
    """Nobody could attack in them yet, so the suggestion doesn't stand on them."""
    await seed(db)
    seasons = await S.recent_cwl_seasons(db, 3)
    since = NOW - timedelta(days=S.WAR_LOOKBACK_DAYS)
    before = await S.history_counts(db, ["#ACE"], seasons, since)
    s = Seeder(db)
    await s.member(await s.war("cwl", "2026-11", prep="2026-11-03", state="preparation"), "#ACE")
    await s.member(await s.war("random", prep="2026-11-07", state="preparation"), "#ACE")
    assert await S.history_counts(db, ["#ACE"], seasons, since) == before


def test_locked_signups_stay_eligible():
    roster = {"min_th": 14, "max_th": None, "min_heroes": None, "allow_unlinked": 0, "allow_multi_signup": 0}
    pinned = cand("#PIN", th=12, locked=True, group_id=1, group="Confirmed")
    sitting = cand("#SIT", locked=True, group_id=5, group="Not participating")
    ok, excluded = S.split_eligible(roster, [pinned, sitting], linked=set(), other_rosters={})
    assert [c.tag for c in ok] == ["#PIN"]  # a manager's lock beats the rules
    assert [c.tag for c, _ in excluded] == ["#SIT"]  # sitting out stays out


# ------------------------------------------------------------------ all weights in one form


@pytest.mark.parametrize("preset", W.PRESETS)
def test_the_weights_in_the_form_read_back_as_they_were(preset):
    weights = W.PRESETS[preset][1]
    text = W.as_text(weights)
    assert text.split("\n")[0] == f"CWL: {weights['cwl']}" and len(text.split("\n")) == len(W.FACTORS)
    assert W.read_text(text) == weights


@pytest.mark.parametrize(
    "text, counted",
    [
        ("CWL: 60\nWar: 40", {"cwl": 60, "war": 40}),  # what isn't listed doesn't count
        ("  cwl 60%\n\nWAR = 40 %\nActivity:", {"cwl": 60, "war": 40}),
        ("home clan: 10, Home clan", None),
        ("home: 10; legend: 90", {"home": 10, "legend": 90}),
        ("CWL: 50\nWar: 50\nStrength: 50", {"cwl": 34, "war": 33, "strength": 33}),  # scaled to 100
        ("CWL: 4\nWar: 1", {"cwl": 80, "war": 20}),
    ],
)
def test_typed_weights_are_read_and_add_up_to_100(text, counted):
    if counted is None:
        with pytest.raises(ValueError, match="twice"):
            W.read_text(text)
        return
    weights = W.read_text(text)
    assert weights == dict.fromkeys(W.FACTORS, 0) | counted and sum(weights.values()) == 100


@pytest.mark.parametrize(
    "text, says",
    [
        ("CWL: 50\nSpeed: 50", "Speed: 50"),
        ("CWL: 12.5", "CWL: 12.5"),
        ("CWL: -5", "CWL: -5"),
        ("CWL: many", "CWL: many"),
        ("CWL: 0\nWar: 0", "above 0"),
        ("", "above 0"),
    ],
)
def test_weights_that_cant_be_read_are_refused(text, says):
    with pytest.raises(ValueError) as e:
        W.read_text(text)
    assert says in str(e.value)


def test_typed_weights_that_are_a_preset_have_its_name():
    assert W.typed_setting("cwl_first", dict(W.PRESETS["legends"][1])).label == "Ranked first"
    assert W.typed_setting("legends", W.read_text("CWL: 100")).label == "Custom (from Ranked first)"
