import io
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import pytest
from PIL import Image
from test_cards import open_png

from clashhero.cogs import cwl as cwl_mod
from clashhero.cogs.cwl import (
    CWL,
    RoundPlace,
    current_round,
    cwl_movement,
    our_newest_round,
    season_title,
    wars_won,
)
from clashhero.repos import war as war_repo
from clashhero.services import cards
from clashhero.utils.cwl_leagues import place_medals
from clashhero.utils.fmt import player_link

SIZE = 5
A, B, C, D = "#2PP", "#2YY", "#2LL", "#2QQ"
GROUP = (A, B, C, D, "#2CC", "#2GG", "#2JJ", "#2UU")  # the last four have no wars in these tests


def war(a, b, a_stars, b_stars, a_dest, b_dest, state="warEnded", tag=None):
    return {
        "war_tag": tag,
        "clan_tag": a,
        "clan_name": f"Clan {a}",
        "clan_stars": a_stars,
        "clan_destruction": a_dest,
        "clan_attacks": SIZE,
        "opp_tag": b,
        "opp_name": f"Clan {b}",
        "opp_stars": b_stars,
        "opp_destruction": b_dest,
        "opp_attacks": SIZE,
        "team_size": SIZE,
        "state": state,
    }


# After round 1: A 13, C 12, D 2, B 1. After round 2: C 25, B 14 (140%), A 14 (120%), D 2.
ROUND_1 = [war(A, B, 3, 1, 90, 40), war(C, D, 2, 2, 60, 50)]
ROUND_2 = [war(A, C, 1, 3, 30, 100), war(B, D, 3, 0, 100, 10)]
ROUND_3 = [war(A, D, 3, 0, 100, 0, state="inWar"), war(B, C, 0, 0, 0, 0, state="inWar")]
ROUND_4 = [war(A, B, 0, 0, 0, 0, state="preparation")]


def test_movement_compares_the_last_two_finished_rounds():
    moves = {C: "up", B: "up", A: "down", D: "down"}
    assert cwl_movement([ROUND_1, ROUND_2]) == moves
    assert cwl_movement([ROUND_1, ROUND_2, ROUND_4]) == moves  # the next round hasn't started yet


def test_movement_on_battle_day_is_since_the_last_round_ended():
    # The place shown is live. After round 2: C, B, A, D; now A has 17 stars and passed B.
    moves = {C: "same", A: "up", B: "down", D: "same"}
    assert cwl_movement([ROUND_1, ROUND_2, ROUND_3]) == moves
    assert cwl_movement([ROUND_1, ROUND_2, ROUND_3, ROUND_4]) == moves
    nobody_attacked = [war(A, D, 0, 0, 0, 0, state="inWar"), war(B, C, 0, 0, 0, 0, state="inWar")]
    assert set(cwl_movement([ROUND_1, ROUND_2, nobody_attacked]).values()) == {"same"}


def test_movement_in_round_two_compares_with_the_end_of_round_one():
    # After round 1: A 13, C 12, D 2, B 1. Now B has 4 stars and passed D.
    round_2 = [war(A, C, 1, 1, 30, 30, state="inWar"), war(B, D, 3, 0, 100, 10, state="inWar")]
    assert cwl_movement([ROUND_1, round_2]) == {A: "same", C: "same", B: "up", D: "down"}


def test_movement_is_unknown_without_an_earlier_standing():
    assert cwl_movement([]) == {}
    assert cwl_movement([ROUND_1]) == {}
    assert cwl_movement([ROUND_3]) == {}  # round 1's battle day: nothing before it
    assert cwl_movement([ROUND_1, ROUND_4]) == {}  # round 2 is only being prepared


def test_movement_same_when_order_holds():
    round_2 = [war(A, C, 3, 0, 100, 0), war(B, D, 1, 2, 30, 50)]
    moves = cwl_movement([ROUND_1, round_2])
    assert moves[A] == "same"
    assert set(moves.values()) <= {"up", "down", "same"}


def test_current_round_and_season_title():
    assert current_round([ROUND_1, ROUND_2, ROUND_3, ROUND_4]) == 3
    assert current_round([ROUND_4]) == 0
    assert current_round([]) == 0
    assert season_title("2026-11") == "November 2026"
    assert season_title("soon") == "soon"


def test_our_newest_round_is_the_one_being_fought():
    """What "Round 3" under the standings opens: like /cwl round, no round in preparation if it can."""
    assert our_newest_round([ROUND_1, ROUND_2, ROUND_3, ROUND_4], A) == 3
    assert our_newest_round([ROUND_4], A) == 1  # none has begun yet
    assert our_newest_round([ROUND_1, ROUND_2, []], A) == 2  # round 3 didn't load
    assert our_newest_round([ROUND_1, [war(B, C, 3, 1, 90, 40)]], A) == 1  # a round without an opponent
    assert our_newest_round([[], []], A) is None


# ------------------------------------------------------------------ /cwl stats


def coc_war(w, war_tag):
    def side(prefix):
        return NS(
            tag=w[f"{prefix}_tag"],
            name=w[f"{prefix}_name"],
            stars=w[f"{prefix}_stars"],
            destruction=w[f"{prefix}_destruction"],
            attacks_used=SIZE,
        )

    return NS(
        war_tag=war_tag,
        clan=side("clan"),
        opponent=side("opp"),
        team_size=SIZE,
        state=w["state"],
    )


class FakeCoc:
    def __init__(self):
        rounds = [ROUND_1, ROUND_2, ROUND_3]
        self.wars = {
            f"#W{r}{i}": coc_war(w, f"#W{r}{i}") for r, rnd in enumerate(rounds) for i, w in enumerate(rnd)
        }
        self.group = NS(
            season="2026-11",
            number_of_rounds=7,
            rounds=[[f"#W{r}{i}" for i in range(len(rnd))] for r, rnd in enumerate(rounds)],
            clans=[
                NS(
                    tag=t,
                    name=f"Clan {t}",
                    badge=NS(medium=f"https://api-assets.clashofclans.com/b/{t[1:]}.png"),
                    members=[NS(town_hall=th) for th in (17, 16, 16)],
                )
                for t in GROUP
            ],
        )

    async def get_league_group(self, tag):
        return self.group

    async def get_league_wars(self, tags):
        for t in reversed(tags):  # order shouldn't matter: wars are matched to rounds by war tag
            yield self.wars[t]

    async def get_clan(self, tag):
        return NS(war_league=NS(name="Crystal League I"))


class FakeFollowup:
    def __init__(self):
        self.sent = []

    async def send(self, **kwargs):
        self.sent.append(kwargs)


class FakeResponse:
    def __init__(self):
        self.sent = []

    def is_done(self):
        return False

    async def defer(self, **kwargs):
        pass

    async def send_message(self, *args, **kwargs):
        self.sent.append(kwargs)


def fake_interaction(db):
    bot = NS(db=db, coc=FakeCoc())
    return NS(
        client=bot,
        guild_id=1,
        channel_id=10,
        user=NS(id=99, display_name="Ann"),
        response=FakeResponse(),
        followup=FakeFollowup(),
    )


async def run_stats(db):
    interaction = fake_interaction(db)
    await CWL.stats.callback(CWL(interaction.client), interaction, A)
    [msg] = interaction.followup.sent
    return msg


async def test_stats_attaches_the_card(db, monkeypatch):
    seen = {}

    async def no_badges(urls):
        urls = list(urls)
        seen["urls"] = urls
        return dict.fromkeys(urls)

    real_render = cards.render_cwl_standings

    def render(**kwargs):
        seen["render"] = kwargs
        return real_render(**kwargs)

    monkeypatch.setattr(cards, "fetch_badges", no_badges)
    monkeypatch.setattr(cards, "render_cwl_standings", render)
    msg = await run_stats(db)

    assert msg["embed"].image.url == "attachment://cwl.png"
    assert msg["file"].filename == "cwl.png"
    assert open_png(msg["file"].fp.read()).size == (1000, cards.card_height(8))
    e = msg["embed"]
    assert e.title == "CWL standings · November 2026"
    assert (e.author.name, e.author.icon_url) == (
        f"Clan {A}",
        "https://api-assets.clashofclans.com/b/2PP.png",
    )
    assert e.description.split("\n")[:3] == [
        "**Crystal League I** · Round **3**/7",  # round 3 is on its battle day
        "🏆 **2nd** of 8 · ▲ promotion spot",
        "★ **17** stars · moved up",  # 3rd when round 2 ended
    ]
    assert seen["urls"] == [f"https://api-assets.clashofclans.com/b/{t[1:]}.png" for t in GROUP]

    kw = seen["render"]
    assert (kw["season"], kw["round_label"], kw["league"], kw["highlight"]) == (
        "November 2026",
        "3/7",
        "Crystal League I",
        A,
    )
    assert [(r.rank, r.tag, r.zone) for r in kw["rows"]][:2] == [(1, C, "up"), (2, A, "up")]
    assert [r.zone for r in kw["rows"]][2:] == ["same"] * 4 + ["down", "down"]
    assert kw["final"] is False
    assert kw["medals"] == f"Medals projected: {place_medals('Crystal League I', 2):,}"


@pytest.mark.parametrize(("clans", "league"), [(6, "Crystal League I"), (8, "Unranked")])
async def test_the_card_has_no_zones_where_they_arent_known(db, monkeypatch, clans, league):
    """In a group of fewer than eight clans, and in a league without rules of its own."""

    async def no_badges(urls):
        return dict.fromkeys(urls)

    async def get_clan(tag):
        return NS(war_league=NS(name=league))

    rows = []
    monkeypatch.setattr(cards, "fetch_badges", no_badges)
    monkeypatch.setattr(cards, "render_cwl_standings", lambda **kw: rows.extend(kw["rows"]) or b"png")
    interaction = fake_interaction(db)
    interaction.client.coc.get_clan = get_clan
    del interaction.client.coc.group.clans[clans:]
    await CWL.stats.callback(CWL(interaction.client), interaction, A)
    assert [(r.rank, r.zone) for r in rows] == [(place, None) for place in range(1, clans + 1)]


async def test_stats_card_shows_the_league_badge_and_the_games_star(db, monkeypatch, tmp_path):
    from clashhero.services import icons

    badge = io.BytesIO()
    Image.new("RGBA", (64, 64), (200, 120, 40, 255)).save(badge, "PNG")
    (tmp_path / "cwl_crystal_i.png").write_bytes(badge.getvalue())
    (tmp_path / "ui_cwl_star.png").write_bytes(b"star")
    monkeypatch.setenv(icons.ICON_DIR_ENV, str(tmp_path))
    monkeypatch.setattr(icons, "icon_cache", icons.IconCache())
    seen = {}
    real_render = cards.render_cwl_standings

    def render(**kwargs):
        seen.update(kwargs)
        return real_render(**kwargs)

    async def no_badges(urls):
        return dict.fromkeys(urls)

    monkeypatch.setattr(cards, "fetch_badges", no_badges)
    monkeypatch.setattr(cards, "render_cwl_standings", render)
    msg = await run_stats(db)

    assert msg["file"].filename == "cwl.png"
    assert (seen["league"], seen["league_icon"]) == ("Crystal League I", badge.getvalue())
    assert seen["star_icon"] == b"star"


async def test_stats_falls_back_to_text_when_the_card_fails(db, monkeypatch, caplog):
    async def no_badges(urls):
        return dict.fromkeys(urls)

    def broken(**kwargs):
        raise RuntimeError("no fonts")

    monkeypatch.setattr(cards, "fetch_badges", no_badges)
    monkeypatch.setattr(cards, "render_cwl_standings", broken)
    msg = await run_stats(db)

    assert "file" not in msg
    assert msg["embed"].image.url is None
    assert "Round **3**/7" in msg["embed"].description
    assert any("standings card" in r.message for r in caplog.records)


async def add_cwl_season(db):
    await db.add_guild_clan(1, A)
    await db.execute(
        "INSERT INTO clans (clan_tag, name, badge_url, updated_at) "
        "VALUES (?, 'Heroes', 'https://b/h.png', 'x')",
        (A,),
    )
    for rnd in (1, 2):
        w = await db.execute(
            "INSERT INTO wars (clan_tag, opponent_tag, opponent_name, war_type, cwl_season, cwl_round, "
            "state, team_size, attacks_per_member, preparation_start, result) "
            "VALUES (?, ?, 'Opp', 'cwl', '2026-11', ?, 'warEnded', 1, 1, ?, 'win')",
            (A, B, rnd, f"2026-11-0{rnd}T00:00:00+00:00"),
        )
        await db.execute(
            "INSERT INTO war_members (war_id, player_tag, name, town_hall, map_position, is_opponent) "
            "VALUES (?, '#2PQ', 'Pat', 17, 1, 0), (?, '#2EE', 'Enemy', 17, 1, 1)",
            (w, w),
        )
        if rnd == 1:
            await db.execute(
                "INSERT INTO war_attacks (war_id, attack_order, attacker_tag, defender_tag, stars, "
                "destruction, is_fresh, new_stars, attacker_th, defender_th, is_opponent, seen_at) "
                "VALUES (?, 1, '#2PQ', '#2EE', 3, 100.0, 1, 3, 17, 17, 0, 'x')",
                (w,),
            )


async def test_season_tables_show_the_clan_and_a_summary(db, monkeypatch):
    monkeypatch.setattr(cwl_mod, "cwl_season_id", lambda: "2026-11")
    await add_cwl_season(db)
    interaction = fake_interaction(db)
    cog = CWL(interaction.client)
    await CWL.attacks.callback(cog, interaction, A, season="2026-11")
    await CWL.stars_.callback(cog, interaction, A, season="2026-11")
    attacks, stars = (m["embed"] for m in interaction.response.sent)
    assert attacks.title == "CWL attacks · November 2026" and stars.title == "CWL stars · November 2026"
    for e in (attacks, stars):
        assert (e.author.name, e.author.icon_url) == ("Heroes", "https://b/h.png")
    assert attacks.description.startswith("⚔️ **1**/2 attacks used · ▼ **1** missed\n```")
    assert stars.description.startswith("★ **3** stars · ★★★ **1** triples · **100%** destruction\n```")


async def test_history_titles_the_player(db):
    await add_cwl_season(db)
    interaction = fake_interaction(db)
    await CWL.history.callback(CWL(interaction.client), interaction, "#2PQ", None, "2026-11")
    [msg] = interaction.response.sent
    [e] = msg["embeds"]
    assert (e.title, e.url) == ("Pat (#2PQ)", player_link("#2PQ"))
    assert e.description.split("\n")[:4] == [
        "🏆 **CWL history** · November 2026",
        "",
        "🏆 **Nov 2026**",
        "Heroes · TH17 · map position **1**",
    ]


# ------------------------------------------------------------------ place after a round


class CountingCoc(FakeCoc):
    def __init__(self, rounds=None):
        super().__init__()
        self.fetched = []
        if rounds is not None:
            self.wars = {
                f"#W{r}{i}": coc_war(w, f"#W{r}{i}")
                for r, rnd in enumerate(rounds)
                for i, w in enumerate(rnd)
            }
            self.group.rounds = [[f"#W{r}{i}" for i in range(len(rnd))] for r, rnd in enumerate(rounds)]

    async def get_league_wars(self, tags):
        self.fetched += list(tags)
        async for w in super().get_league_wars(tags):
            yield w


def place_cog(coc_api, db):
    return CWL(NS(db=db, coc=coc_api))


async def place(cog, round_no) -> str:
    return (await cog.place_after_round(A, round_no)).line


async def test_place_after_round_counts_only_finished_rounds(db):
    # Round 3 ended, round 4 is under way with stars that must not count.
    r3 = [war(A, D, 3, 0, 100, 0), war(B, C, 0, 0, 0, 0)]
    r4 = [war(A, B, 3, 3, 100, 100, state="inWar"), war(C, D, 3, 0, 100, 0, state="inWar")]
    cog = place_cog(CountingCoc([ROUND_1, ROUND_2, r3, r4]), db)
    line = await place(cog, 3)
    # A: 3+1+3 = 7 stars and wins in rounds 1 and 3 (+20) = 27; round 4's 3 stars aren't counted.
    assert "**1st** of 8" in line and "**27** stars" in line
    assert "**1st** of 8" in await place(cog, 3)
    # Round 4 isn't over: no place for it.
    assert await place(cog, 4) == ""


async def test_the_place_after_the_last_round_still_says_whether_the_clan_moved(db):
    cog = place_cog(CountingCoc([ROUND_1, ROUND_2, [war(A, D, 3, 0, 100, 0), war(B, C, 0, 0, 0, 0)]]), db)
    cog.coc.group.state, cog.coc.group.number_of_rounds = "ended", 3
    place = await cog.place_after_round(A, 3)
    assert place.line.split("\n")[0] == "🏆 **1st** of 8 · moved up"  # 3rd when round 2 ended


async def test_place_after_round_waits_for_every_war_of_the_round(db):
    r3 = [war(A, D, 3, 0, 100, 0), war(B, C, 0, 0, 0, 0, state="inWar")]
    cog = place_cog(CountingCoc([ROUND_1, ROUND_2, r3]), db)
    assert await place(cog, 3) == ""
    assert await place(cog, 2) != ""
    assert await cog.place_after_round(A, 0) == RoundPlace()
    assert await cog.place_after_round(A, 9) == RoundPlace()


async def test_place_after_round_says_when_the_last_war_is_over(db):
    api = CountingCoc([ROUND_1, ROUND_2, ROUND_3])
    end = datetime(2026, 11, 5, 9, 12, tzinfo=UTC)
    api.wars["#W20"].end_time = NS(time=end.replace(tzinfo=None))  # the game's times come without a zone
    api.wars["#W21"].end_time = NS(time=(end + timedelta(minutes=5)).replace(tzinfo=None))
    assert await place_cog(api, db).place_after_round(A, 3) == RoundPlace(over_at=end + timedelta(minutes=5))


OVER = [war(A, D, 3, 0, 100, 0), war(B, C, 0, 0, 0, 0)]  # round 3: A is 1st with 27 stars


@pytest.mark.parametrize(("rounds", "final"), [(3, True), (5, False), (7, False)])
async def test_the_place_after_the_groups_last_round_is_final(db, rounds, final):
    """Eight clans play seven rounds, six play five."""
    api = CountingCoc([ROUND_1, ROUND_2, OVER])
    api.group.number_of_rounds = rounds
    cog = CWL(NS(db=db, coc=api))
    place = await cog.place_after_round(A, 3)
    assert place.final is final
    # in lines of their own: beside the opponent's badge a phone has no room for both
    assert place.line.split("\n")[1] == ("▲ promoted" if final else "▲ promotion spot")
    first = await cog.place_after_round(A, 1)
    assert first.final is False and first.line.split("\n")[1] == "▲ promotion spot"


@pytest.mark.parametrize("page", ["stats", "members"])
@pytest.mark.parametrize(
    ("last", "rounds", "state", "over"),
    [
        (OVER, 3, "ended", True),
        (OVER, 3, "inWar", True),  # the game calls the season over a while after its last war
        (OVER, 7, "inWar", False),
        ([OVER[0], {**OVER[1], "state": "inWar"}], 3, "inWar", False),
    ],
)
async def test_the_pages_say_promoted_once_the_last_round_is_over(db, page, last, rounds, state, over):
    await war_repo.record_season_league(db, A, "2026-11", "Crystal League I")
    interaction = fake_interaction(db)
    api = interaction.client.coc = CountingCoc([ROUND_1, ROUND_2, last])
    api.group.number_of_rounds, api.group.state = rounds, state
    await getattr(CWL, page).callback(CWL(interaction.client), interaction, A)
    text = interaction.followup.sent[0]["embed"].description
    assert ("▲ promoted" in text, "promotion spot" in text) == (over, not over)
    assert ("Final standings" in text) == (over and page == "stats")


async def test_place_after_round_reuses_finished_wars(db):
    api = CountingCoc([ROUND_1, ROUND_2, [war(A, D, 3, 0, 100, 0), war(B, C, 0, 0, 0, 0, state="inWar")]])
    cog = place_cog(api, db)
    assert await place(cog, 2) != ""
    assert sorted(api.fetched) == ["#W00", "#W01", "#W10", "#W11"]
    api.fetched.clear()
    assert await place(cog, 2) != ""
    assert api.fetched == []  # everything was remembered
    assert await place(cog, 3) == ""
    assert sorted(api.fetched) == ["#W20", "#W21"]  # only the new round
    api.fetched.clear()
    assert await place(cog, 3) == ""
    assert api.fetched == ["#W21"]  # asked again: only the war that was still on
    assert cog._ended == {}  # the /cwl pages' cache isn't filled by group wars


async def test_place_after_round_cache_is_an_lru_cleared_by_season(db):
    api = CountingCoc([ROUND_1, ROUND_2])
    cog = place_cog(api, db)
    cog.PLACE_CACHE_SIZE = 3
    assert await place(cog, 2) != ""  # four wars needed, more than the cap
    assert len(cog._place_rows) == 3  # oldest evicted one by one, no wholesale clear
    assert list(cog._place_rows) == ["#W01", "#W10", "#W11"]
    api.group.season = "2027-01"
    cog._sync_season(api.group)
    assert len(cog._place_rows) == 0


async def test_place_after_round_never_raises(db):
    import coc

    api = CountingCoc()

    async def not_found(tag):
        raise coc.NotFound(type("R", (), {"status": 404, "reason": "x"})(), "x")

    api.get_league_group = not_found
    assert await place_cog(api, db).place_after_round(A, 1) == RoundPlace()

    async def broken(tags):
        raise RuntimeError("boom")
        yield

    api2 = CountingCoc()
    api2.get_league_wars = broken
    assert await place_cog(api2, db).place_after_round(A, 1) == RoundPlace()


# ------------------------------------------------------------------ zones, medals, final standings


def test_wars_won_keeps_the_one_still_on_apart():
    won = [[war(A, B, 3, 1, 90, 40)], [war(C, A, 0, 2, 0, 50)], [war(A, D, 3, 0, 100, 0)]]
    lost = [[war(A, B, 0, 3, 0, 90)]]
    assert wars_won([*won, *lost], A) == (3, False)  # round 2: A is the opponent and won
    ahead = [*won, [war(A, B, 2, 1, 60, 50, state="inWar")]]
    assert wars_won(ahead, A) == (3, True)
    assert wars_won(ahead, B) == (0, False)
    behind = [*won, [war(A, B, 1, 2, 60, 50, state="inWar")]]
    assert wars_won(behind, A) == (3, False)
    tied = [*won, [war(A, B, 2, 2, 50, 50, state="inWar")]]
    assert wars_won(tied, A) == (3, False)
    assert wars_won([[war(A, B, 3, 0, 90, 0, state="preparation")]], A) == (0, False)


async def test_standings_use_the_league_the_season_was_played_in(db):
    await db.execute(
        "INSERT INTO clans (clan_tag, name, war_league, updated_at) VALUES (?, ?, ?, 'x')",
        (A, "Clan A", "Master League III"),
    )
    await war_repo.record_season_league(db, A, "2026-11", "Crystal League I")
    interaction = fake_interaction(db)
    interaction.client.coc.group.state = "ended"
    await CWL.stats.callback(CWL(interaction.client), interaction, A)
    [msg] = interaction.followup.sent
    text = msg["embed"].description
    assert "**Crystal League I**" in text and "Master League" not in text
    assert "**Final standings**" in text
    assert "top 2 promoted" in text and "bottom 2 demoted" in text


async def test_season_league_falls_back_to_the_current_league_only_while_running(db):
    await db.execute(
        "INSERT INTO clans (clan_tag, name, war_league, updated_at) VALUES (?, ?, ?, 'x')",
        (A, "Clan A", "Master League III"),
    )
    cog = CWL(fake_interaction(db).client)
    assert await cog._season_league(A, "2026-11", running=True) == "Master League III"
    assert await cog._season_league(A, "2026-11", running=False) is None
    await war_repo.record_season_league(db, A, "2026-11", "Crystal League I")
    assert await cog._season_league(A, "2026-11", running=False) == "Crystal League I"


async def test_ended_season_with_nothing_recorded_shows_no_zones_or_medals(db):
    await db.execute(
        "INSERT INTO clans (clan_tag, name, war_league, updated_at) VALUES (?, ?, ?, 'x')",
        (A, "Clan A", "Master League III"),
    )
    interaction = fake_interaction(db)
    interaction.client.coc.group.state = "ended"
    await CWL.stats.callback(CWL(interaction.client), interaction, A)
    [msg] = interaction.followup.sent
    text = msg["embed"].description
    assert "promoted" not in text and "demoted" not in text and "medals" not in text and "Master" not in text
