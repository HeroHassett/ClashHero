"""Signups' CWL seasons that the bot didn't record, looked up in a public archive."""

import json
from datetime import UTC, datetime, timedelta
from urllib.parse import unquote

import pytest

from clashhero.cogs import _roster_views as views
from clashhero.repos import roster_scoring as scoring
from clashhero.repos import roster_weights as weights_mod
from clashhero.services import cwl_lookup
from clashhero.services.privacy import purge_old_data

NOW = datetime(2026, 12, 28, 12, tzinfo=UTC)
URL = "https://archive.test"


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(cwl_lookup, "RETRY_AFTER", (0, 0))


class Answer:
    def __init__(self, status, body):
        self.status, self.body = status, body
        self.content = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def iter_chunked(self, size):
        for i in range(0, len(self.body), 50):  # in pieces, like a long answer over the network
            yield self.body[i : i + 50]


class Archive:
    """Answers from ``pages`` (path -> data, or an HTTP status) and notes what it was asked."""

    def __init__(self, *pages, broken=False, hiccups=0):
        self.pages = {path: data for page in pages for path, data in page.items()}
        self.broken = broken
        self.hiccups = hiccups  # so many requests fail first
        self.asked = []

    def __call__(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    def get(self, url, *, params, **options):
        assert options == {"allow_redirects": False}, "nothing else is sent, and to nobody else"
        path = unquote(url.removeprefix(URL)) + "".join(f"&{v}" for k, v in params.items() if k != "limit")
        self.asked.append(path)
        if self.broken:
            raise OSError("no route to host")
        if len(self.asked) <= self.hiccups:
            return Answer(503, b"")
        data = self.pages.get(path, {"items": []} if path.startswith("/v2/player") else 404)
        return Answer(data, b"") if isinstance(data, int) else Answer(200, json.dumps(data).encode())


def player(tag, *seasons):
    """A player's CWL history: (season as the game dates it, clan, attacks made)."""
    items = [
        {"season": s, "clan": {"tag": clan, "name": "Elsewhere"}, "attacks": [{}] * made, "missedAttacks": 0}
        for s, clan, made in seasons
    ]
    return {f"/v2/player/{tag}/cwl/history": {"items": items}}


def war(clan, attacks, *, state="warEnded", stars=None, sides_swapped=False):
    """One CWL war of ``clan``: tag -> (stars, destruction, Town Hall hit), or None for a missed attack."""
    ours = [
        {
            "tag": tag,
            "townhallLevel": 18,
            "attacks": a and [{"defenderTag": f"#D{i}", "stars": a[0], "destructionPercentage": a[1]}],
        }  # fmt: skip
        for i, (tag, a) in enumerate(attacks.items())
    ]
    levels = [a[2] if a else 18 for a in attacks.values()]
    theirs = [{"tag": f"#D{i}", "townhallLevel": th, "attacks": None} for i, th in enumerate(levels)]
    made = [a for a in attacks.values() if a]
    total = sum(a[0] for a in made) if stars is None else stars
    side = {"tag": clan, "name": "Elsewhere", "attacks": len(made), "stars": total, "members": ours}
    other = {"tag": "#FOE", "name": "Foe", "attacks": 0, "stars": 0, "members": theirs}
    first, second = (other, side) if sides_swapped else (side, other)
    return {"state": state, "clan": first, "opponent": second}


def group(clan, season, *wars, league="Master League I"):
    rounds = [
        {"warTags": [{"state": "warEnded", "clan": {"tag": "#X"}, "opponent": {"tag": "#Y"}}, w]}
        for w in wars
    ]
    return {f"/v2/cwl/{clan}/group&{season}": {"warLeague": {"id": 1, "name": league}, "rounds": rounds}}


async def own_round(db, tag, season):
    war_id = await db.execute(
        "INSERT INTO wars (clan_tag, war_type, cwl_season, state, preparation_start, attacks_per_member, "
        "result, clan_attacks) VALUES ('#C', 'cwl', ?, 'warEnded', ?, 1, 'win', 1)",
        (season, f"{season}-05T08:00:00+00:00"),
    )
    await db.execute(
        "INSERT INTO war_members (war_id, player_tag, name, town_hall, map_position, is_opponent) "
        "VALUES (?, ?, 'p', 18, 1, 0)",
        (war_id, tag),
    )
    await db.execute(
        "INSERT INTO war_attacks (war_id, attack_order, attacker_tag, defender_tag, stars, destruction, "
        "is_fresh, attacker_th, defender_th, is_opponent, seen_at) "
        "VALUES (?, 1, ?, '#D', 1, 50, 1, 18, 18, 0, 'x')",
        (war_id, tag),
    )


def lookup(db, archive):
    return cwl_lookup.CwlLookup(db, URL, session_factory=archive)


async def history(db, tag, now=NOW):
    histories, seasons = await scoring.load_histories(db, [tag], cwl_seasons=2, now=now)
    return histories.get(tag, scoring.History()), seasons


async def test_a_season_played_elsewhere_counts(db):
    archive = Archive(
        player("#P", ("2026-12-02", "#E", 2)),
        group(
            "#E",
            "2026-12",
            war("#E", {"#P": (3, 100, 18), "#Q": (1, 40, 18)}),
            war("#E", {"#P": (2, 80, 18)}, sides_swapped=True),
            war("#E", {"#P": None}),
        ),
    )
    await lookup(db, archive).fill_gaps(["#P"], 2, NOW)
    h, seasons = await history(db, "#P")
    assert seasons == ["2026-12"]
    assert (h.cwl_attacks, h.cwl_avg_stars, h.cwl_avg_destruction, h.cwl_triples) == (2, 2.5, 90, 1)
    assert (h.cwl_used, h.cwl_available) == (2, 3)
    assert list(h.cwl_leagues) == ["Master League I"]
    assert h.cwl_elsewhere == {"2026-12": "Elsewhere"}


async def test_only_tags_are_sent_and_a_clan_is_read_once(db):
    archive = Archive(
        player("#P", ("2026-12-02", "#E", 1)),
        player("#Q", ("2026-12-02", "#E", 1)),
        group("#E", "2026-12", war("#E", {"#P": (3, 100, 18), "#Q": (2, 70, 18)})),
    )
    await lookup(db, archive).fill_gaps(["#P", "#Q"], 2, NOW)
    assert sorted(archive.asked) == [
        "/v2/cwl/#E/group&2026-12",
        "/v2/player/#P/cwl/history",
        "/v2/player/#Q/cwl/history",
    ]


async def test_the_bots_own_rounds_come_first(db):
    archive = Archive(
        player("#P", ("2026-12-02", "#E", 1), ("2026-11-03", "#E", 1)),
        group("#E", "2026-12", war("#E", {"#P": (3, 100, 18)})),
        group("#E", "2026-11", war("#E", {"#P": (3, 90, 18)})),
    )
    await own_round(db, "#P", "2026-12")
    await lookup(db, archive).fill_gaps(["#P"], 2, NOW)
    assert "/v2/cwl/#E/group&2026-12" not in archive.asked
    h, seasons = await history(db, "#P")
    assert seasons == ["2026-12", "2026-11"]
    assert (h.cwl_attacks, h.cwl_stars, h.cwl_elsewhere) == (2, 4, {"2026-11": "Elsewhere"})
    await own_round(db, "#P", "2026-11")  # recorded after all: the looked-up season steps back
    h, _ = await history(db, "#P")
    assert (h.cwl_attacks, h.cwl_stars, h.cwl_elsewhere) == (2, 2, {})


async def test_nobody_is_asked_about_with_both_seasons_on_record(db):
    archive = Archive()
    await own_round(db, "#P", "2026-12")
    await own_round(db, "#P", "2026-11")
    await lookup(db, archive).fill_gaps(["#P"], 2, NOW)
    assert archive.asked == []


@pytest.mark.parametrize("bad", [{"stars": 5}, {"state": "inWar"}])
async def test_a_war_that_isnt_complete_doesnt_count(db, bad):
    archive = Archive(
        player("#P", ("2026-12-02", "#E", 2)),
        group("#E", "2026-12", war("#E", {"#P": (3, 100, 18)}), war("#E", {"#P": (1, 30, 18)}, **bad)),
    )
    await lookup(db, archive).fill_gaps(["#P"], 2, NOW)
    h, _ = await history(db, "#P")
    assert (h.cwl_attacks, h.cwl_stars, h.cwl_available) == (1, 3, 1)


async def test_a_found_season_is_kept_and_a_missing_one_asked_for_again_the_next_day(db):
    archive = Archive(
        player("#P", ("2026-12-02", "#E", 1)), group("#E", "2026-12", war("#E", {"#P": (3, 100, 18)}))
    )
    service = lookup(db, archive)
    await service.fill_gaps(["#P"], 2, NOW)
    archive.asked.clear()
    await service.fill_gaps(["#P"], 2, NOW + timedelta(hours=2))
    assert archive.asked == []
    archive.pages.clear()  # the archive forgot everything
    await service.fill_gaps(["#P"], 2, NOW + timedelta(days=2))
    assert archive.asked == ["/v2/player/#P/cwl/history"]  # November again, December is known
    h, _ = await history(db, "#P")
    assert h.cwl_attacks == 1


@pytest.mark.parametrize("trouble", ["broken", 500, "nonsense"])
async def test_an_archive_in_trouble_changes_nothing_and_isnt_asked_again_right_away(db, trouble):
    archive = Archive(broken=trouble == "broken")
    if trouble != "broken":
        archive.pages["/v2/player/#P/cwl/history"] = trouble if trouble == 500 else {"items": [{"clan": 7}]}
    service = lookup(db, archive)
    await service.fill_gaps(["#P"], 2, NOW)
    assert await history(db, "#P") == (scoring.History(), [])
    archive.asked.clear()
    assert (
        await service.fill_gaps(["#P"], 2, NOW + timedelta(seconds=30)) == 1
    )  # still nobody asked about them
    assert archive.asked == []
    archive.broken, archive.pages = False, {}
    assert await service.fill_gaps(["#P"], 2, NOW + timedelta(minutes=2)) == 0
    assert len(archive.asked) == 1


async def test_a_hiccup_is_tried_again(db):
    archive = Archive(
        player("#P", ("2026-12-02", "#E", 1)),
        group("#E", "2026-12", war("#E", {"#P": (3, 100, 18)})),
        hiccups=2,
    )
    assert await lookup(db, archive).fill_gaps(["#P"], 2, NOW) == 0
    assert (await history(db, "#P"))[0].cwl_attacks == 1


async def test_a_dead_archive_isnt_asked_about_everybody(db):
    archive = Archive(broken=True)
    tags = [f"#P{i}" for i in range(40)]
    assert await lookup(db, archive).fill_gaps(tags, 2, NOW) == 40
    assert len(archive.asked) <= 3 * (cwl_lookup.AT_ONCE + cwl_lookup.MAX_FAILURES)


async def test_a_season_the_archive_names_no_clan_for_is_skipped(db):
    history_page = {"items": [{"season": "2026-12-02", "clan": None, "attacks": [{}], "missedAttacks": 0}]}
    archive = Archive({"/v2/player/#P/cwl/history": history_page})
    assert await lookup(db, archive).fill_gaps(["#P"], 2, NOW) == 0


async def test_trouble_with_one_clan_keeps_what_was_found_in_the_others(db):
    archive = Archive(
        player("#P", ("2026-12-02", "#E", 1)),
        player("#Q", ("2026-12-02", "#F", 1)),
        group("#E", "2026-12", war("#E", {"#P": (3, 100, 18)})),
        {"/v2/cwl/#F/group&2026-12": 503},
    )
    assert await lookup(db, archive).fill_gaps(["#P", "#Q"], 2, NOW) == 1  # nobody answered for #Q
    assert (await history(db, "#P"))[0].cwl_attacks == 1
    assert (await history(db, "#Q"))[0].cwl_attacks == 0


def test_only_finished_seasons_are_looked_up():
    assert cwl_lookup.finished_seasons(NOW, 2) == ["2026-12", "2026-11"]
    assert cwl_lookup.finished_seasons(datetime(2027, 1, 5, tzinfo=UTC), 2) == ["2026-12", "2026-11"]
    assert cwl_lookup.finished_seasons(datetime(2027, 1, 20, tzinfo=UTC), 3) == [
        "2027-01",
        "2026-12",
        "2026-11",
    ]


async def test_old_looked_up_seasons_are_deleted(db):
    for season in ("2025-01", "2026-12"):
        await db.execute(
            "INSERT INTO cwl_lookups (player_tag, season, rounds, looked_up_at) VALUES ('#P', ?, '[]', 'x')",
            (season,),
        )
    await purge_old_data(db, NOW)
    rows = await db.fetchall("SELECT season FROM cwl_lookups")
    assert [r["season"] for r in rows] == ["2026-12"]


def scored(**known):
    c = scoring.Candidate(tag="#P", name="Someone", town_hall=18, league="Legend League I")
    h = scoring.History(cwl_attacks=1, cwl_value=1.0, cwl_stars=3, cwl_destruction=100, **known)
    h.cwl_leagues["Master League I"] = scoring.Attacks()
    h.cwl_leagues["Master League I"].add(3, 100, 1.0)
    weights = weights_mod.PRESETS["cwl_first"][1]
    return scoring.score_candidates([c], {"#P": h}, NOW, weights, roster_clan_tag="#C", clan_tracked=True)[0]


def test_the_suggestion_credits_the_archive():
    credit = "-# More CWL for 1 player from [ClashKing](https://clashk.ing)"
    assert credit in views.suggestion_head([scored(cwl_elsewhere={"2026-12": "E*lse"})], (0, 0), 15, 0)
    assert not any("ClashKing" in line for line in views.suggestion_head([scored()], (0, 0), 15, 0))


def test_why_names_the_clan_they_played_for():
    def why(s):
        setting = weights_mod.ScoringSetting("cwl_first", s.weights)
        return views.breakdown_embed(
            s, rank=1, setting=setting, elsewhere=[], seasons=["2026-12"], color=None
        ).description

    text = why(scored(cwl_elsewhere={"2026-12": "E*lse", "2026-11": "Other"}))
    assert r"-# CWL with Other (Nov 2026) and E\*lse (Dec 2026), from [ClashKing](https://clashk.ing)" in text
    assert "ClashKing" not in why(scored())


@pytest.mark.parametrize(
    ("weights", "asked"), [({"cwl": 100}, 1), ({"reliability": 100}, 1), ({"legend": 100}, 0)]
)
async def test_a_suggestion_asks_only_when_cwl_counts(db, monkeypatch, weights, asked):
    calls = []

    class Lookup:
        async def fill_gaps(self, tags, count, now):
            calls.append((list(tags), count, now))
            return 1

    bot = type("Bot", (), {"cwl_lookup": Lookup()})()
    assert await views.look_up_cwl(bot, ["#P"], 2, weights, NOW) == asked
    assert await views.look_up_cwl(object(), ["#P"], 2, weights, NOW) == 0  # turned off: nothing to ask
    assert calls == [(["#P"], 2, NOW)] * asked


@pytest.mark.parametrize(
    ("unanswered", "for_managers", "shown"), [(5, True, True), (0, True, False), (5, False, False)]
)
def test_managers_see_when_the_archive_didnt_answer(unanswered, for_managers, shown):
    setting = weights_mod.ScoringSetting("cwl_first", weights_mod.PRESETS["cwl_first"][1])
    embeds = views.render_suggestion_embeds(
        {"name": "January CWL", "clan_tag": "#C"},
        [scored()],
        [],
        size=15,
        substitutes=5,
        setting=setting,
        counts=(0, 0),
        seasons=[],
        locked_confirmed=0,
        color=None,
        show_scoring=for_managers,
        cwl_unanswered=unanswered,
    )
    note = "ClashKing didn't answer for 5 players. Suggest again in a minute to include their CWL."
    assert (note in embeds[0].description) is shown
