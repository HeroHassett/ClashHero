"""Players ClashHero doesn't follow: somebody who left the linked clans, or was never in one. Their stored
profile is old or missing, so what a page says about now is read from the game, or it says of when it is."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import coc
import pytest
from PIL import ImageDraw
from test_legend_alert_buttons import api_battle, click, drawn, ids, log_of, week_card  # noqa: F401
from test_legend_day_card import _interaction
from test_legend_phone_tables import week_rows, week_totals

from clashhero.cogs import legends as cog
from clashhero.repos import ranks
from clashhero.services import cards
from clashhero.utils.fmt import STORED_NOTICE
from clashhero.utils.resolve import ResolveError
from clashhero.utils.seasons import game_season

TAG, OTHER = "#2PQ8VLYC0", "#8LQ2PYVGJ"
NOW = datetime(2026, 12, 24, 10, 25, tzinfo=UTC)  # a Thursday; the season runs from Nov 30 to Dec 28
TODAY, YESTERDAY, LEFT = "2026-12-24", "2026-12-23", "2026-12-10"
SEASON = "2026-11-30"
LEFT_AT = f"{LEFT}T14:00:00+00:00"
A_MOMENT_AGO = "2026-12-24T10:24:30+00:00"
NO_RECORD = "ClashHero has no record of **Alice** {}. It follows members of linked clans and linked accounts."
NO_ANSWER = "⚠️ The Clash of Clans API didn't answer"
DOWN = f"{NO_ANSWER}: shown from the bot's records"


class Api:
    """The game's API with one player and their battle log. ``error``: what every read raises."""

    base_url = "https://api.test/v1"

    def __init__(self, items=(), *, trophies=5341, league="Legend League I", name="Alice", error=None):
        self.items, self.error, self.reads = list(items), error, 0
        self.player = NS(
            tag=TAG,
            name=name,
            town_hall=18,
            trophies=trophies,
            clan=NS(tag="#2PY0", name="New Clan"),
            _raw_data={"leagueTier": {"name": league}},
        )
        self.http = self

    async def _answer(self, what):
        self.reads += 1
        if self.error is not None:
            raise self.error
        return what

    async def get_player(self, tag):
        return await self._answer(self.player)

    async def request(self, route):
        return await self._answer({"items": self.items})

    async def get_clan(self, tag):
        return NS(name="New Clan", badge=None)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    monkeypatch.setattr(cog, "_now", lambda: NOW)


@pytest.fixture
def season(monkeypatch):
    """What each season card was drawn from; the real picture is still made."""
    seen = []
    real = cards.render_legend_season
    monkeypatch.setattr(cards, "render_legend_season", lambda c: seen.append(c) or real(c))
    return seen


@pytest.fixture
def texts(monkeypatch):
    """Every text that's drawn on a card."""
    seen = []
    draw = ImageDraw.ImageDraw.text
    monkeypatch.setattr(ImageDraw.ImageDraw, "text", lambda *a, **kw: seen.append(a[2]) or draw(*a, **kw))
    return seen


async def store_player(db, *, trophies=5206, read=LEFT_AT, league="Legend League I", tag=TAG, name="Alice"):
    await db.execute(
        "INSERT OR IGNORE INTO clans (clan_tag, name, updated_at) VALUES ('#2PQ', 'Old Clan', 'x')"
    )
    await db.execute(
        "INSERT INTO players (player_tag, name, town_hall, trophies, league, clan_tag, updated_at) "
        "VALUES (?, ?, 17, ?, ?, '#2PQ', ?)",
        (tag, name, trophies, league, read),
    )
    await db.execute("INSERT INTO player_names VALUES (?, ?, '2026-11-01T12:00:00+00:00')", (tag, name))


async def store_day(db, day, start, end, attacks=(), defenses=(), battle_type="legend", tag=TAG):
    await db.execute(
        "INSERT INTO legend_days (player_tag, legend_day, season_id, start_trophies, end_trophies) "
        "VALUES (?, ?, ?, ?, ?)",
        (tag, day, SEASON, start, end),
    )
    for i, (kind, t) in enumerate([("attack", t) for t in attacks] + [("defense", t) for t in defenses]):
        await db.execute(
            "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, trophies_after, "
            "occurred_at, battle_type, stars, destruction) VALUES (?, ?, ?, ?, ?, 0, ?, ?, 2, 80)",
            (tag, day, SEASON, kind, t, f"{day}T06:{i:02d}:00+00:00", battle_type),
        )


@pytest.fixture
async def left(db):
    """Alice left the linked clans on Dec 10, at 5,206 trophies and halfway through that day. ClashHero's
    own ranking has had her every night since, last at 5,324."""
    await store_player(db)
    await store_day(db, "2026-12-09", 5100, 5180, attacks=[40, 40])
    await store_day(db, LEFT, 5180, 5206, attacks=[26])
    await ranks.store_full_ranking(db, "2026-12-22", [(TAG, 700, 5300)])
    await ranks.store_full_ranking(db, YESTERDAY, [(TAG, 606, 5324)])
    return db


def today_log(attacks=2, defenses=2):
    """Today's battles (+40 and -12 each) after a whole day of them yesterday."""
    log = [api_battle(f"{TODAY}T06:{i:02d}") for i in range(attacks)]
    log += [api_battle(f"{TODAY}T07:{i:02d}", attack=False, stars=1, pct=71) for i in range(defenses)]
    return log + log_of({YESTERDAY: 8, "2026-12-22": 2})


async def logs(db, api, view="season", day=TODAY, tag=TAG):
    embed, _ = await cog.render_legend_view(NS(db=db, coc=api), None, view, tag, day)
    return embed


def season_rows(embed):
    """The table of /legends logs by day: attacks, defenses, net, end and rank."""
    rows = [line.split(" ") for line in embed.description.splitlines() if line.startswith("`")]
    rows = [[cell.strip("`\N{NO-BREAK SPACE}") for cell in row] for row in rows]
    return {row[0]: row[1:] for row in rows[1:]}


def trophies_line(embed):
    return next(line for line in embed.description.splitlines() if "** trophies" in line)


# ------------------------------------------------------------------ /legends logs: what's called current


@pytest.mark.parametrize("day", [TODAY, "2026-12-09"])  # as Legend Logs under an older card opens it
async def test_the_season_page_has_the_trophies_of_now(left, season, day):
    embed = await logs(left, Api(today_log(), trophies=5380), day=day)
    [card] = season
    assert (card.trophies, card.trophies_day) == (5380, None)
    assert card.days[card.today].end == 5380
    assert "**5,380** trophies" in trophies_line(embed) and "Town Hall 18" in trophies_line(embed)


async def test_the_season_page_has_the_battles_of_today(left, season):
    """It said "Today so far 0/8" for somebody nobody had looked at for two weeks."""
    await logs(left, Api(today_log(attacks=2, defenses=2), trophies=5380))
    today = season[0].days[season[0].today]
    assert (today.attacks, today.offense, today.defenses, today.defense) == (2, 80, 2, -24)


async def test_the_season_page_has_the_clan_they_are_in_now(left, season):
    await logs(left, Api(today_log()))
    assert season[0].clan_name == "New Clan"


async def test_followed_players_are_not_read_again(db, season):
    await store_player(db, read=A_MOMENT_AGO)
    await store_day(db, TODAY, 5180, 5206, attacks=[26])
    api = Api()
    embed = await logs(db, api)
    assert api.reads == 0
    assert (season[0].trophies, season[0].clan_name) == (5206, "Old Clan")
    assert "**5,206** trophies" in trophies_line(embed)


async def test_without_the_api_the_trophies_are_those_of_the_last_ranking(left, season):
    """5,206 stood beside #606, which belongs to last night's 5,324."""
    embed = await logs(left, Api(error=coc.Maintenance()))
    [card] = season
    assert (card.trophies, card.trophies_day.isoformat()) == (5324, YESTERDAY)
    assert (card.rank, card.rank_day.isoformat()) == (606, YESTERDAY)
    assert "**5,324** trophies on Dec 23" in trophies_line(embed)


async def test_a_profile_newer_than_the_last_ranking(left, season):
    await left.execute("UPDATE players SET updated_at = '2026-12-24T04:50:00+00:00', trophies = 5333")
    await left.execute("DELETE FROM legend_day_full_ranks WHERE legend_day = ?", (YESTERDAY,))
    embed = await logs(left, Api(error=TimeoutError()))
    [card] = season
    assert (card.trophies, card.trophies_day.isoformat(), card.rank) == (5333, YESTERDAY, None)
    assert "**5,333** trophies on Dec 23" in trophies_line(embed)


async def test_an_api_break_during_the_day_changes_nothing(db, season):
    """Followed players' last read is from today, and nobody can play during maintenance."""
    await store_player(db, read="2026-12-24T09:00:00+00:00")
    await store_day(db, TODAY, 5180, 5206, attacks=[26])
    await logs(db, Api(error=coc.Maintenance()))
    [card] = season
    assert (card.trophies, card.trophies_day) == (5206, None)
    assert card.shown[-1].attacks == 1


async def test_the_last_known_trophies_are_on_the_chart(left, season):
    """The season's peak, 5,206, was below the trophies in the headline."""
    await logs(left, Api(error=coc.Maintenance()))
    [card] = season
    assert (card.shown[-1].day.isoformat(), card.shown[-1].end, card.peak) == (YESTERDAY, 5324, 5324)


async def test_a_day_known_only_from_the_ranking_has_no_battles(left, season, texts):
    """Nobody knows what Dec 23 brought: the card said 0, from 0 attacks and 0 defenses."""
    await logs(left, Api(error=coc.Maintenance()))
    assert "5,324" in texts and "+26/−0" in texts  # Dec 23's trophies, and the battles of Dec 10
    assert "+0/−0" not in texts and "0/0" not in texts


async def test_trophies_of_today_without_its_battles(db, season, texts):
    """Read this morning, in a league whose battles ClashHero doesn't record."""
    await store_player(db, read="2026-12-24T09:00:00+00:00", league="Crystal League 12", trophies=300)
    await logs(db, Api(error=coc.Maintenance()))
    assert (season[0].trophies, season[0].trophies_day) == (300, None)
    assert "300" in texts and "attacks" not in texts and "0/0" not in texts


async def test_a_day_nobody_could_read_is_left_out(left, season, monkeypatch):
    labels = []
    real = cards._tracked
    monkeypatch.setattr(cards, "_tracked", lambda *a: labels.append(a[3]) or real(*a))
    await logs(left, Api(error=coc.Maintenance()))
    assert season[0].shown[-1].day.isoformat() == YESTERDAY
    assert "TROPHIES ON DEC 23" in labels and "CURRENT TROPHIES" not in labels
    assert not {"TODAY SO FAR", "LAST DAY"} & set(labels)

    await logs(left, Api(today_log()))
    assert "CURRENT TROPHIES" in labels and "TODAY SO FAR" in labels


async def test_known_maintenance_is_not_asked_again(left, season):
    api = Api()
    collector = NS(in_maintenance=True, maintenance_since=None, outage=False)
    embed, _ = await cog.render_legend_view(
        NS(db=left, coc=api, collector=collector), None, "season", TAG, TODAY
    )
    assert api.reads == 0
    assert embed.author.name.startswith("🛠️ Clash of Clans API maintenance")
    assert season[0].trophies == 5324


async def test_an_account_that_is_gone(left, season):
    """The API did answer: there's no such player any more."""
    embed = await logs(left, Api(error=coc.NotFound(NS(status=404), {})))
    assert embed.author.name != STORED_NOTICE
    assert "**5,324** trophies on Dec 23" in trophies_line(embed)


async def test_a_season_that_is_over_keeps_its_final_trophies(left, season):
    await logs(left, Api(today_log()), day="2026-11-29")
    assert season[0].trophies != 5341 and season[0].today is None


async def test_the_season_page_of_a_player_never_seen(db, season):
    embed = await logs(db, Api(today_log(), name="Zoe"))
    assert embed.title == f"Zoe ({TAG})"
    assert (season[0].player_name, season[0].trophies) == ("Zoe", 5341)


async def test_a_player_never_seen_while_the_api_is_down(db):
    with pytest.raises(coc.Maintenance):
        await logs(db, Api(error=coc.Maintenance()))


# ------------------------------------------------------------------ /legends logs: Today


async def test_today_is_read_live(left):
    embed = await logs(left, Api(today_log(), trophies=5380), "day")
    assert "No attacks yet" not in embed.description
    assert "**Attacks 2/8**" in embed.description and "**Defenses 2/8**" in embed.description
    assert "**5,380** trophies" in trophies_line(embed)


async def test_today_when_nobody_can_say(left):
    """It said "Attacks 0/8, No attacks yet", and then "shown from the bot's records" above a line that
    they have nothing."""
    embed = await logs(left, Api(error=TimeoutError()), "day")
    assert embed.author.name == NO_ANSWER
    assert embed.description == NO_RECORD.format("on Dec 24")


async def test_the_trophies_of_now_are_certain(db):
    """Also when the day has no end on record: they were read a moment ago."""
    await store_player(db, read=A_MOMENT_AGO)
    await store_day(db, TODAY, 5180, None, attacks=[26])
    embed = await logs(db, Api(), "day")
    assert "**5,206** trophies" in trophies_line(embed)


async def test_todays_week_below_legend_one(db, season):
    """Left on Tuesday: Monday from ClashHero's records, the rest from the battle log, which no longer has
    Monday. The total is the player's trophies."""
    await store_player(db, trophies=100, read="2026-12-22T14:00:00+00:00", league="Legend League II")
    await store_day(db, "2026-12-21", 0, 80, attacks=[40, 40], battle_type="ranked")
    log = [api_battle(f"{TODAY}T06:{i:02d}", kind="ranked") for i in range(16)]
    embed = await logs(db, Api(log, trophies=720, league="Legend League II"), "day")
    assert "**Attacks 18/30**" in embed.description and "**720** trophies" in trophies_line(embed)
    assert season[0].days[season[0].today].attacks == 16


async def test_a_lost_defense_below_legend_one(db):
    """Defenses earn trophies there, so it's +0; read from the battle log, the page said -0."""
    log = [
        api_battle(f"{TODAY}T06:00", attack=False, kind="ranked"),
        api_battle(f"{TODAY}T07:00", kind="ranked"),
    ]
    embed = await logs(db, Api(log, trophies=40, league="Legend League II"), "day")
    [lost] = [line for line in embed.description.splitlines() if "★★★" in line and "+40" not in line]
    assert "+0" in lost and "-0" not in embed.description


async def test_a_monday_morning_below_legend_one(db, season, monkeypatch):
    """Until the first battle, from 17:00 UTC on, the game still shows last week's count."""
    monkeypatch.setattr(cog, "_now", lambda: datetime(2026, 12, 21, 10, tzinfo=UTC))
    api = Api(log_of({"2026-12-20": 3}, kind="ranked"), trophies=1094, league="Legend League II")
    embed = await logs(db, api, day="2026-12-21")
    assert "**0** trophies" in trophies_line(embed)
    assert (season[0].trophies, season[0].days[season[0].today].end) == (0, 0)


@pytest.mark.parametrize(
    ("monday", "count"),
    [("2026-12-28", 5344), ("2026-12-21", 4856)],  # a new season | after a week that ended under 5000
)
async def test_a_monday_morning_in_legend_one(db, season, monkeypatch, monday, count):
    """Before the first read after the reset there's no day on record yet for somebody ClashHero follows,
    and the game can still show the count from before it."""
    now = datetime.fromisoformat(f"{monday}T05:00:30+00:00")
    monkeypatch.setattr(cog, "_now", lambda: now)
    await store_player(db, trophies=count, read=(now - timedelta(minutes=1)).isoformat())
    embed = await logs(db, Api(log_of({"2026-12-20": 3}), trophies=count), day=monday)
    assert "**5,000** trophies" in trophies_line(embed)
    assert season_rows(embed)[f"{now:%m/%d}"][3] == "5000"
    assert (season[0].trophies, season[0].days[season[0].today].end) == (5000, 5000)


@pytest.fixture
async def member(db):
    """Alice is in a linked clan, since yesterday."""
    await store_player(db, read=A_MOMENT_AGO)
    await db.execute("UPDATE players SET clan_tag = '#2PY0'")
    await db.add_guild_clan(1, "#2PY0")
    await store_day(db, YESTERDAY, 5180, 5206, attacks=[26])
    return db


@pytest.mark.parametrize(
    ("league", "why"),
    [
        ("Legend League I", ""),
        ("Titan League 27", " It records ranked battles from Dragon League 28 up."),
        ("Unranked", " It records ranked battles from Dragon League 28 up."),
    ],
)
async def test_a_member_is_not_told_that_only_members_are_followed(member, league, why):
    embed = (await week(member, Api(league=league), weeks_ago=2))["embed"]
    assert embed.description == f"ClashHero has no record of **Alice** in the week of Dec 7.{why}"


async def test_a_linked_account_is_not_told_that_only_those_are_followed(left):
    await left.link_player(TAG, 1)
    embed = await logs(left, Api(today_log()), "def", "2026-12-15")
    assert embed.description == "ClashHero has no record of **Alice** on Dec 15."


async def test_a_new_day_that_nobody_can_read_yet(member):
    embed = await logs(member, Api(error=TimeoutError()), "def")
    assert (embed.author.name, embed.description) == (
        NO_ANSWER,
        "ClashHero has no record of **Alice** on Dec 24 yet.",
    )


async def test_an_older_week_when_nobody_can_say(db):
    """Their total is from Tuesday, when they were last read."""
    await store_player(db, trophies=80, read="2026-12-22T14:00:00+00:00", league="Legend League II")
    await store_day(db, "2026-12-21", 0, 80, attacks=[40, 40], battle_type="ranked")
    embed = await logs(db, Api(error=TimeoutError()), "day")
    assert embed.author.name == STORED_NOTICE
    assert "**80** trophies on Dec 22" in trophies_line(embed)


async def test_an_earlier_day_says_when_the_api_did_not_answer(db):
    """Followed since yesterday, so only the battle log could have Tuesday."""
    await store_player(db, read=A_MOMENT_AGO)
    await store_day(db, YESTERDAY, 5180, 5206, attacks=[26])
    await store_day(db, TODAY, 5206, 5206)
    embed = await logs(db, Api(error=TimeoutError()), "day", "2026-12-22")
    assert (embed.author.name, embed.description) == (NO_ANSWER, NO_RECORD.format("on Dec 22"))


# ------------------------------------------------------------------ /legends armies and /legends week


async def test_armies_are_read_live(left):
    for day, count in ((TODAY, "**2/8** defenses"), (YESTERDAY, "**8/8** defenses")):
        embed = await logs(left, Api(today_log()), "def", day)
        assert count in embed.description


async def test_the_armies_of_a_week_are_read_live(db):
    """She has fought on since she left on Wednesday."""
    await left_on_wednesday(db)
    api = Api(wins(YESTERDAY, 4) + wins(TODAY, 2, hour=6), trophies=640, league="Legend League II")
    assert "🏆 **640** · **16/30** attacks" in (await logs(db, api, "att")).description


async def test_the_armies_of_a_week_nobody_recorded(db):
    await store_player(db, trophies=80, league="Legend League II")
    api = Api(wins(TODAY, 2, hour=6), trophies=80, league="Legend League II")
    embed = await logs(db, api, "def", "2026-12-16")
    assert embed.description == NO_RECORD.format("in the week of Dec 14")


async def buttons_under(db, api, view, day=TODAY):
    """The names of the buttons under a page of /legends logs or /legends armies."""
    inter = _interaction(db)
    inter.client = NS(db=db, coc=api)
    await cog._send_view(inter, view, TAG, day)
    [msg] = inter.followup.sent
    return [b.item.label for b in msg["view"].children]


@pytest.mark.parametrize(
    ("league", "kind", "label"),
    [("Legend League III", "ranked", "This Week"), ("Legend League I", "legend", "Today")],
)
async def test_the_button_to_the_page_of_a_strangers_day(db, league, kind, label):
    """In a weekly league it opens the whole week. Only the game knows which league they're in."""
    api = Api([api_battle(f"{TODAY}T06:00", kind=kind)], league=league)
    assert (await buttons_under(db, api, "def"))[0] == label
    assert api.reads == 2  # their profile and battle log, once for the page and its buttons


@pytest.mark.parametrize("view", ["season", "def"])
@pytest.mark.parametrize(
    ("before", "league", "kind", "label"),
    [
        ("Legend League II", "Legend League I", "legend", "Today"),
        ("Legend League I", "Legend League II", "ranked", "This Week"),
    ],
)
async def test_the_button_to_the_page_of_somebody_who_changed_leagues_since_they_left(
    db, view, before, league, kind, label
):
    """ClashHero still has the league from before, and the page behind the button the one of now."""
    await store_player(db, league=before)
    api = Api([api_battle(f"{TODAY}T06:00", kind=kind)], league=league)
    assert (await buttons_under(db, api, view))[0] == label


async def test_the_buttons_of_a_followed_player_need_no_answer(db):
    await store_player(db, trophies=80, read=A_MOMENT_AGO, league="Legend League II")
    await store_day(db, TODAY, 0, 80, attacks=[40, 40], battle_type="ranked")
    api = Api()
    assert (await buttons_under(db, api, "def"))[0] == "This Week" and api.reads == 0


async def test_a_game_that_does_not_answer_is_asked_once(left):
    """The page and the name of its button are from the records then."""
    api = Api(error=TimeoutError())
    assert (await buttons_under(left, api, "def"))[0] == "Today" and api.reads == 1


async def week(db, api, weeks_ago=0):
    inter = _interaction(db)
    await cog.Legends.legends_week.callback(cog.Legends(NS(db=db, coc=api)), inter, TAG, None, weeks_ago)
    [msg] = inter.followup.sent
    return msg


async def test_the_week_below_legend_one_is_read_live(db, week_card):  # noqa: F811
    log = [api_battle(f"{day}T06:00", kind="ranked") for day in ("2026-12-21", "2026-12-22", TODAY)]
    embed = (await week(db, Api(log, trophies=120, league="Legend League II", name="Zoe")))["embed"]
    assert embed.title == f"Zoe ({TAG})" and week_totals(embed)[0].startswith("⚔️ **3/30** attacks")
    shown = week_rows(embed)
    assert [shown[f"Dec {d}"][:2] for d in (21, 22, 23, 24)] == [
        ["0", "40"],
        ["40", "80"],
        ["80", "80"],
        ["80", "120"],
    ]
    assert week_card[-1]["trophies"] == 120


async def test_the_week_in_legend_one_has_the_battles_of_today(left):
    embed = (await week(left, Api(today_log(), trophies=5380)))["embed"]
    assert week_rows(embed)["Dec 24"] == ["5324", "5380", "+80²", "-24²", "+56"]


async def test_the_week_in_a_league_without_records(db, week_card):  # noqa: F811
    """ClashHero reads them every few minutes, but doesn't track battles that far down."""
    await store_player(db, trophies=300, read=A_MOMENT_AGO, league="Golem League 10")
    log = [api_battle(f"{TODAY}T0{hour}:00", kind="ranked") for hour in (6, 7)]
    embed = (await week(db, Api(log, trophies=80, league="Golem League 10")))["embed"]
    assert week_totals(embed)[0].startswith("⚔️ **2") and week_card[-1]["trophies"] == 80


async def test_the_week_page_of_a_stranger_has_no_buttons(db, week_card):  # noqa: F811
    """As their day card: the battle log rarely reaches back to last week, and there's no season history."""
    api = Api([api_battle(f"{TODAY}T06:00", kind="ranked")], trophies=40, league="Legend League II")
    assert "view" not in await week(db, api) and "view" not in await week(db, api, weeks_ago=1)


async def test_the_week_page_of_somebody_who_left_has_the_buttons(left):
    """Also under a week that nobody recorded, which was the end of the way."""
    api = Api(today_log())
    this, last = await week(left, api), await week(left, api, weeks_ago=1)
    assert [b.item.label for b in this["view"].children] == ["Last Week", "Legend Logs"]
    assert last["embed"].description == NO_RECORD.format("in the week of Dec 14")
    assert [b.item.label for b in last["view"].children] == ["This Week", "Legend Logs"]


async def test_last_weeks_count_after_mondays_first_battle(db, week_card, monkeypatch):  # noqa: F811
    monkeypatch.setattr(cog, "_now", lambda: datetime(2026, 12, 21, 17, 10, tzinfo=UTC))
    log = [api_battle(f"{day}T17:05", kind="ranked") for day in ("2026-12-20", "2026-12-21")]
    embed = (await week(db, Api(log, trophies=995, league="Legend League II")))["embed"]
    assert week_card[-1]["trophies"] == 40 and "ℹ️" not in embed.description


async def test_a_week_nobody_recorded(db):
    api = Api(today_log())
    msg = await week(db, api, weeks_ago=2)
    assert "file" not in msg and msg["embed"].author.name is None
    assert msg["embed"].description == NO_RECORD.format("in the week of Dec 7")


async def test_a_week_nobody_recorded_while_the_api_is_down(left):
    embed = (await week(left, Api(error=TimeoutError()), weeks_ago=3))["embed"]
    assert (embed.author.name, embed.description) == (NO_ANSWER, NO_RECORD.format("in the week of Nov 30"))


@pytest.mark.parametrize("view", ["day", "def"])
async def test_known_maintenance_above_a_day_nobody_recorded(left, view):
    """Its line is there once."""
    down = NS(in_maintenance=True, maintenance_since=None, outage=False)
    bot = NS(db=left, coc=Api(), collector=down)
    embed, _ = await cog.render_legend_view(bot, None, view, TAG, TODAY)
    assert embed.author.name.startswith("🛠️ Clash of Clans API maintenance")
    assert embed.description == NO_RECORD.format("on Dec 24") and not embed.footer.text


# ------------------------------------------------------------------ what ClashHero recorded before they left


@pytest.fixture
async def left_this_morning(db):
    """Followed until 05:10, so Dec 23 has its Auto Defense, and the night's ranking has it too by then."""
    await store_player(db, trophies=5324, read="2026-12-24T05:10:00+00:00")
    await store_day(db, "2026-12-22", 5076, 5100, attacks=[40], defenses=[-16])
    await store_day(db, YESTERDAY, 5100, 5324, attacks=[40] * 8, defenses=[-12] * 7)
    await db.execute(
        "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, trophies_after, "
        f"occurred_at, battle_type) VALUES ('{TAG}', '{YESTERDAY}', '{SEASON}', 'defense', -12, 5324, "
        f"'{TODAY}T04:59:59+00:00', 'autofill')"
    )
    await store_day(db, TODAY, 5324, 5324)
    await ranks.store_full_ranking(db, YESTERDAY, [(TAG, 606, 5324)])
    return db


def yesterday_log(defenses):
    log = [api_battle(f"{YESTERDAY}T06:{i:02d}") for i in range(8)]
    log += [api_battle(f"{YESTERDAY}T07:{i:02d}", attack=False, stars=1, pct=71) for i in range(defenses)]
    return [
        *log,
        api_battle("2026-12-22T06:00"),
        api_battle("2026-12-22T07:00", attack=False, stars=2, pct=50),
    ]


async def test_a_day_followed_to_its_end_stays_as_recorded(left_this_morning):
    """The log has as many battles, but not the Auto Defense: it said 5088 to 5324 with 7 defenses, and
    that Dec 22 ended at 5088."""
    api = Api(yesterday_log(defenses=7), trophies=5324)
    shown = week_rows((await week(left_this_morning, api))["embed"])
    assert shown["Dec 23"] == ["5100", "5324", "+320⁸", "-96⁸", "+224"]
    assert shown["Dec 22"][:2] == ["5076", "5100"]


async def test_a_battle_that_reached_the_log_after_they_left(left_this_morning):
    await left_this_morning.execute("DELETE FROM legend_events WHERE battle_type = 'autofill'")
    api = Api(yesterday_log(defenses=8), trophies=5324)
    shown = week_rows((await week(left_this_morning, api))["embed"])
    assert shown["Dec 23"][3:] == ["-96⁸", "+224"]


async def left_on_wednesday(db, *, league="Legend League II", attacks=1):
    """An idle Monday, 400 trophies on Tuesday, one more win (or more) on Wednesday morning before they
    left."""
    count = 400 + 40 * attacks
    await store_player(db, trophies=count, read="2026-12-23T10:00:00+00:00", league=league)
    await store_day(db, "2026-12-21", 0, 0)
    await store_day(db, "2026-12-22", 0, 400, attacks=[40] * 10, battle_type="ranked")
    await store_day(db, YESTERDAY, 400, count, attacks=[40] * attacks, battle_type="ranked")


def wins(day, n, hour=12):
    return [api_battle(f"{day}T{hour + i // 6:02d}:{i % 6}0", kind="ranked") for i in range(n)]


async def test_battles_missing_after_they_left_change_nothing_before(db, week_card):  # noqa: F811
    """Of 19 attacks since, the log has the last 16. Dec 21 was all dashes, and Dec 22 ended at 560."""
    await left_on_wednesday(db)
    api = Api(wins(YESTERDAY, 9)[-6:] + wins(TODAY, 10, hour=6), trophies=1200, league="Legend League II")
    embed = (await week(db, api))["embed"]
    shown = week_rows(embed)
    assert shown["Dec 21"][:2] == ["0", "0"] and shown["Dec 22"][:2] == ["0", "400"]
    assert shown["Dec 23"][:2] == ["400", "800*"] and shown["Dec 24"][:2] == ["800", "1200"]
    assert week_totals(embed)[0] == "ℹ️ Some battles of this week are missing here."
    assert week_card[-1]["trophies"] == 1200


async def test_the_season_page_has_the_ends_from_before_they_left(db, season):
    await left_on_wednesday(db)
    api = Api(wins(YESTERDAY, 9)[-6:] + wins(TODAY, 10, hour=6), trophies=1200, league="Legend League II")
    await logs(db, api)
    ends = {p.day.isoformat()[5:]: p.end for p in season[0].days if p.end is not None}
    assert ends == {"12-21": 0, "12-22": 400, "12-23": 800, "12-24": 1200}


async def test_the_season_page_has_as_much_of_the_day_they_left_as_the_week(db):
    """ClashHero saw 1 of its attacks, the log still has 6. The row had the 1 beside the end after all 10."""
    await left_on_wednesday(db)
    api = Api(wins(YESTERDAY, 9)[-6:] + wins(TODAY, 10, hour=6), trophies=1200, league="Legend League II")
    assert week_rows((await week(db, api))["embed"])["Dec 23"][2] == "+240⁶"
    assert season_rows(await logs(db, api))["12/23"] == ["+240⁶", "+0⁰", "+240", "*800", "—"]


async def test_a_day_the_records_have_more_of_than_the_log(db):
    """ClashHero saw 9 of its attacks. Of all 11 the log still has the last 6."""
    await left_on_wednesday(db, attacks=9)
    api = Api(wins(YESTERDAY, 11)[-6:] + wins(TODAY, 10, hour=6), trophies=1240, league="Legend League II")
    assert week_rows((await week(db, api))["embed"])["Dec 23"][:3] == ["400", "840*", "+360⁹"]
    assert season_rows(await logs(db, api))["12/23"] == ["+360⁹", "+0⁰", "+360", "*840", "—"]


async def test_a_whole_day_missing_after_they_left(db):
    """The log only has today's: nobody knows what Dec 23 ended with."""
    await left_on_wednesday(db)
    api = Api(wins(TODAY, 16, hour=6), trophies=1400, league="Legend League II")
    shown = week_rows((await week(db, api))["embed"])
    assert shown["Dec 22"][:2] == ["0", "400"] and shown["Dec 23"][:2] == ["400", "—"]
    assert shown["Dec 24"][:2] == ["—", "1400"]


async def test_somebody_who_was_only_followed_for_a_day(db):
    """Joined on Tuesday, when the log had lost 4 of Monday's battles, and left on Wednesday."""
    await store_player(db, trophies=800, read="2026-12-23T10:00:00+00:00", league="Legend League II")
    await db.execute("UPDATE player_names SET first_seen = '2026-12-22T14:00:00+00:00'")
    await store_day(db, "2026-12-21", 760, 800, attacks=[40] * 10, battle_type="ranked")
    await store_day(db, "2026-12-22", 560, 800, attacks=[40] * 6, battle_type="ranked")
    await store_day(db, YESTERDAY, 800, 800)
    api = Api(wins(YESTERDAY, 4) + wins(TODAY, 12, hour=6), trophies=1600, league="Legend League II")
    shown = week_rows((await week(db, api))["embed"])
    assert [shown[f"Dec {d}"][:2] for d in (22, 23, 24)] == [
        ["560", "800"],
        ["800", "1120*"],
        ["1120", "1600"],
    ]
    assert shown["Dec 21"][:2] == ["0", "560*"]


async def left_last_week(db):
    """On Thursday Dec 17, with 200 trophies at that moment."""
    await store_player(db, trophies=200, read="2026-12-17T10:00:00+00:00", league="Legend League II")
    await store_day(db, "2026-12-14", 0, 80, attacks=[40, 40], battle_type="ranked")
    await store_day(db, "2026-12-15", 80, 80)
    await store_day(db, "2026-12-16", 80, 160, attacks=[40, 40], battle_type="ranked")
    await store_day(db, "2026-12-17", 160, 200, attacks=[40], battle_type="ranked")


async def test_a_past_week_they_left_in(db, week_card):  # noqa: F811
    """What it ended with, nobody knows; the days before they left are as they were."""
    await left_last_week(db)
    api = Api(wins("2026-12-20", 10) + wins(TODAY, 6, hour=6), trophies=240, league="Legend League II")
    embed = (await week(db, api, weeks_ago=1))["embed"]
    shown = week_rows(embed)
    assert [shown[f"Dec {d}"][:2] for d in (14, 15, 16)] == [["0", "80"], ["80", "80"], ["80", "160"]]
    assert shown["Dec 17"][:2] == ["160", "—"] and shown["Dec 20"][:2] == ["—", "—"]
    assert week_card[-1]["trophies"] is None
    assert week_totals(embed)[0] == "ℹ️ Only part of this week is still in **Alice**'s battle log."


async def test_the_armies_of_a_past_week_they_left_in(db):
    """Those until Wednesday are all there."""
    await left_last_week(db)
    api = Api(wins("2026-12-20", 10) + wins(TODAY, 6, hour=6), trophies=240, league="Legend League II")
    week, until_wednesday = [(await logs(db, api, "att", f"2026-12-{d}")).description for d in (20, 16)]
    assert week.endswith("ℹ️ Only part of this week is still in **Alice**'s battle log.")
    assert until_wednesday.endswith("\n🏆 **160** · **4/30** attacks · ▲ **+160**")


@pytest.fixture
async def joined_and_left(db):
    """The same week, but ClashHero only followed them from Tuesday on, and they came with 80 trophies:
    of their Monday nothing is recorded."""
    await left_last_week(db)
    for table in ("legend_events", "legend_days"):
        await db.execute(f"DELETE FROM {table} WHERE legend_day = '2026-12-14'")
    await db.execute("UPDATE player_names SET first_seen = '2026-12-15T14:00:00+00:00'")
    return db


async def test_a_past_week_they_joined_and_left_in(joined_and_left):
    """It was all dashes, as nobody knows how it began."""
    db = joined_and_left
    api = Api(wins("2026-12-20", 10) + wins(TODAY, 6, hour=6), trophies=240, league="Legend League II")
    shown = week_rows((await week(db, api, weeks_ago=1))["embed"])
    assert [shown[f"Dec {d}"][1] for d in (14, 15, 16, 17)] == ["—", "80", "160", "—"]
    assert [shown[f"Dec {d}"][0] for d in (16, 17, 18)] == ["80", "160", "—"]
    rows = season_rows(await logs(db, api))
    assert [rows[f"12/{d}"][3] for d in (15, 16, 17)] == ["80", "160", "—"]


async def test_a_past_week_nobody_knows_the_beginning_of(joined_and_left, week_card):  # noqa: F811
    """The last read before they left had the trophies of a battle that wasn't in the log yet, so what they
    came with can't be told. The log has all since, but its battles alone (240) aren't the week's total."""
    db = joined_and_left
    await db.execute("DELETE FROM legend_events WHERE legend_day = '2026-12-17'")
    api = Api(wins("2026-12-17", 1) + wins("2026-12-20", 3), trophies=0, league="Legend League II")
    shown = week_rows((await week(db, api, weeks_ago=1))["embed"])
    assert shown["Dec 20"][:3] == ["—", "—", "+120³"]
    assert week_card[-1]["trophies"] is None


async def test_the_week_they_joined_and_left_in(joined_and_left, monkeypatch):
    monkeypatch.setattr(cog, "_now", lambda: datetime(2026, 12, 20, 20, tzinfo=UTC))
    log = wins("2026-12-19", 6) + wins("2026-12-20", 10, hour=6)
    api = Api(log, trophies=1000, league="Legend League II")
    shown = week_rows((await week(joined_and_left, api))["embed"])
    assert [shown[f"Dec {d}"][1] for d in range(15, 21)] == ["80", "160", "—", "—", "600", "1000"]


async def test_the_card_of_a_week_whose_beginning_is_missing_says_so(joined_and_left, week_card, monkeypatch):  # noqa: F811
    """The log has every battle since they left, but nobody has those of their Monday (80 of the 320)."""
    monkeypatch.setattr(cog, "_now", lambda: datetime(2026, 12, 20, 20, tzinfo=UTC))
    api = Api(wins("2026-12-17", 1) + wins("2026-12-20", 3), trophies=320, league="Legend League II")
    msg = await day_command(joined_and_left, api)
    assert (week_card[-1]["trophies"], len(week_card[-1]["attacks"])) == (320, 6)
    assert msg["content"] == "ℹ️ Only part of this week is still in **Alice**'s battle log."


async def test_the_season_page_of_a_past_week_they_left_in(db, season):
    """The day ClashHero last read them had the trophies of that moment as its end."""
    await left_last_week(db)
    api = Api(wins("2026-12-20", 10) + wins(TODAY, 6, hour=6), trophies=240, league="Legend League II")
    rows = season_rows(await logs(db, api))
    assert [rows[f"12/{d}"][3] for d in (14, 15, 16, 17)] == ["80", "80", "160", "—"]
    assert rows["12/17"][0] == "+40¹" and "12/20" not in rows  # of the 20th the log has lost some
    assert {p.day.day: p.end for p in season[0].days if p.end is not None and p.day.day > 15} == {
        16: 160,
        21: 0,
        22: 0,
        23: 0,
        24: 240,
    }


async def test_the_season_page_has_the_last_days_of_a_past_week(db):
    """The log has all of Dec 20, but what it ended with, nobody knows."""
    await left_last_week(db)
    api = Api(wins("2026-12-19", 6) + wins("2026-12-20", 10), trophies=0, league="Legend League II")
    rows = season_rows(await logs(db, api))
    assert rows["12/20"] == ["+400¹⁰", "+0⁰", "+400", "—", "—"] and "12/19" not in rows
    assert rows["12/17"][3] == "—" and rows["12/21"][3] == rows["12/24"][3] == "0"


async def test_the_season_page_of_a_player_never_followed_has_last_week_too(db):
    api = Api(wins("2026-12-19", 6) + wins("2026-12-20", 10), trophies=0, league="Legend League II")
    assert list(season_rows(await logs(db, api))) == ["12/20", "12/21", "12/22", "12/23", "12/24"]


async def test_the_season_page_when_the_log_has_all_since_they_left(db):
    await left_last_week(db)
    api = Api(wins("2026-12-17", 1) + wins("2026-12-20", 3), trophies=0, league="Legend League II")
    rows = season_rows(await logs(db, api))
    assert [rows[f"12/{d}"][3] for d in range(16, 22)] == ["160", "200", "200", "200", "320", "0"]


# ------------------------------------------------------------------ a day whose end isn't certain


@pytest.fixture
async def after_the_reset(db, monkeypatch):
    """12 minutes into Thursday the count doesn't have the 2 defenses yet that the game filled in for
    Wednesday, so what they cost is an average (-28 each), and Wednesday's end about 4,952."""
    monkeypatch.setattr(cog, "_now", lambda: datetime(2026, 12, 24, 5, 12, tzinfo=UTC))
    await ranks.store_full_ranking(db, "2026-12-22", [(TAG, 7, 5000)])
    await ranks.store_full_ranking(db, YESTERDAY, [(TAG, 2, 5008)])
    log = [api_battle("2026-12-20T07:00", kind="homeVillage")]
    log += [api_battle(f"2026-12-22T06:{i:02d}", attack=False) for i in range(8)]
    log += [api_battle(f"{YESTERDAY}T06:{i:02d}") for i in range(2)]
    log += [api_battle(f"{YESTERDAY}T07:{i:02d}", attack=False, stars=1, pct=71) for i in range(6)]
    return Api(log, trophies=5008)


async def test_the_armies_of_a_day_with_an_uncertain_end(db, after_the_reset, texts):
    """They came with the 5,000 the day began with."""
    embed = await logs(db, after_the_reset, "def", YESTERDAY)
    assert "**~4,952**" in embed.description
    assert "~4,952" in texts and texts.count("~\N{MINUS SIGN}28") == 2


async def test_the_battles_of_a_day_with_an_uncertain_end(db, after_the_reset):
    embed = await logs(db, after_the_reset, "day", YESTERDAY)
    assert "**~4,952** trophies" in trophies_line(embed)
    [change] = [line for line in embed.description.splitlines() if line.startswith("TROPHIES")]
    assert change.split()[1:] == ["5000", "→", "~4952"]


# ------------------------------------------------------------------ a day the log only has part of


def cut_log(kind="legend"):
    """The last 16 attacks and 16 defenses, as the API has them: 6 of each are from the 22nd."""
    return log_of({TODAY: 2, YESTERDAY: 8, "2026-12-22": 6}, kind=kind)


async def test_the_week_leaves_out_a_day_the_log_only_has_part_of(left):
    """It ended with what Dec 23 began with. The nightly ranking, read before its last battles, has 5,300."""
    shown = week_rows((await week(left, Api(cut_log(), trophies=5324)))["embed"])
    assert shown["Dec 22"] == ["—", "5324", "—", "—", "—"]
    assert shown["Dec 23"][:3] == ["5324", "5324", "+320⁸"]


async def test_the_day_before_the_ones_in_the_log(left):
    """Its end is known. Its battles aren't, also when the log is shorter than it could be."""
    for battles in (8, 2):
        log = log_of({TODAY: battles, YESTERDAY: 8})
        shown = week_rows((await week(left, Api(log, trophies=5324)))["embed"])
        assert shown["Dec 22"] == ["—", "5324", "—", "—", "—"]


async def test_the_day_before_while_the_count_may_be_behind(left):
    """After a battle five minutes ago, one that Dec 22's reading missed, and without a reading of Dec 23,
    nobody can work out what Dec 22 ended with: it stays the reading's."""
    await left.execute("DELETE FROM legend_day_full_ranks WHERE legend_day = ?", (YESTERDAY,))
    log = [api_battle("2026-12-24T10:20"), *cut_log()[1:-2], api_battle(f"{YESTERDAY}T04:50", attack=False)]
    shown = week_rows((await week(left, Api(log, trophies=5324)))["embed"])
    assert shown["Dec 22"][:2] == ["—", "5300"]


async def test_today_when_the_log_has_lost_some_of_it(db):
    """After 48 normal attacks it has the last 2 battles. They left this morning with 3 on record: those
    stay, and the day stands at the trophies of now."""
    log = log_of({TODAY: 1}) + [api_battle(f"{TODAY}T09:{i:02d}", kind="homeVillage") for i in range(48)]
    shown = week_rows((await week(db, Api(log, trophies=5380)))["embed"])
    assert shown["Dec 24"][:3] == ["—", "5380", "+40¹"]

    await store_player(db, read="2026-12-24T09:00:00+00:00")
    await store_day(db, TODAY, 5300, 5420, attacks=[40] * 3)
    shown = week_rows((await week(db, Api(log, trophies=5380)))["embed"])
    assert shown["Dec 24"][:3] == ["5300", "5380", "+120³"]


async def test_the_day_they_left_ended_where_the_next_one_began(db):
    """They left on Tuesday at noon, and the log has lost that morning."""
    await store_player(db, trophies=5340, read="2026-12-22T12:00:00+00:00")
    await store_day(db, "2026-12-22", 5300, 5310, attacks=[40])
    shown = week_rows((await week(db, Api(cut_log(), trophies=5324)))["embed"])
    assert shown["Dec 22"] == ["5300", "5324*", "+40¹", "-0⁰", "+40"]


async def test_the_armies_of_a_day_the_log_only_has_part_of(left):
    embed = await logs(left, Api(cut_log()), "def", "2026-12-22")
    assert "**6/8** defenses" in embed.description
    assert embed.description.endswith("ℹ️ Only part of this day is still in **Alice**'s battle log.")
    embed = await logs(left, Api(cut_log()), "def", YESTERDAY)
    assert "ℹ️" not in embed.description


async def test_the_battles_of_a_day_the_log_only_has_part_of(left):
    """Nor do they lead to its end from where the ranking has Dec 21, but one line about it is enough."""
    await ranks.store_full_ranking(left, "2026-12-21", [(TAG, 800, 5250)])
    embed = await logs(left, Api(cut_log()), "day", "2026-12-22")
    assert embed.description.startswith("ℹ️ Only part of this day is still in **Alice**'s battle log.\n")
    assert "Attacks 6/8" in embed.description and embed.description.count("ℹ️") == 1


@pytest.mark.parametrize("before", [4, 0])  # battles of Dec 22 that the log still has
@pytest.mark.parametrize("attacks", [0, 5])
async def test_a_whole_day_after_an_evening_of_auto_defenses(db, before, attacks):
    """The nightly ranking is read before those: Dec 22 ended at 5264, where the battles of Dec 23 begin. The
    day page said that only part of it was recorded."""
    log = [api_battle(f"{YESTERDAY}T09:{i:02d}") for i in range(attacks)]
    log += [api_battle(f"{YESTERDAY}T07:{i:02d}", attack=False, stars=1, pct=71) for i in range(3)]
    log += log_of({"2026-12-22": before}) or [api_battle("2026-12-22T08:00", kind="homeVillage")]
    api = Api([api_battle(f"{TODAY}T06:00"), *log], trophies=5264 - 36 + 40 * attacks + 40)
    for day, trophies in (("2026-12-21", 5250), ("2026-12-22", 5300), (YESTERDAY, 5228 + 40 * attacks)):
        await ranks.store_full_ranking(db, day, [(TAG, 700, trophies)])
    text = (await logs(db, api, "day", YESTERDAY)).description
    assert f"5264 → {5228 + 40 * attacks}" in text and "ℹ️" not in text
    assert "*" not in season_rows(await logs(db, api))["12/23"][3]
    assert "*" not in week_rows((await week(db, api))["embed"])["Dec 23"][1]


async def test_a_day_recorded_in_part_is_whole_with_the_log(db):
    """They left yesterday at noon. The nightly ranking has the end of the day, the log all its battles."""
    await store_player(db, read=f"{YESTERDAY}T12:00:00+00:00")
    await store_day(db, YESTERDAY, 5000, 5224, attacks=[40])
    embed = await logs(db, Api(error=TimeoutError()), "day", YESTERDAY)
    assert embed.description.startswith("ℹ️ Only part of this day was recorded for **Alice**.\n")
    assert "ℹ️" not in (await logs(db, Api(today_log()), "day", YESTERDAY)).description


async def test_last_weeks_total_with_only_part_of_it_in_the_log(db, week_card):  # noqa: F811
    log = log_of({TODAY: 4, "2026-12-20": 8, "2026-12-19": 4}, kind="ranked")
    api = Api(log, trophies=160, league="Legend League II")
    embed = (await week(db, api, weeks_ago=1))["embed"]
    assert week_totals(embed)[0] == "ℹ️ Only part of this week is still in **Alice**'s battle log."
    embed = await logs(db, api, "day", "2026-12-20")
    assert embed.description.startswith("ℹ️ Only part of this week is still in **Alice**'s battle log.\n")
    embed = (await week(db, api))["embed"]
    assert "ℹ️" not in embed.description  # this week's battles are all there


async def test_the_season_page_has_the_finished_days_of_the_log(db, season):
    """For somebody nobody follows the averages were those of today, which isn't over."""
    embed = await logs(db, Api(cut_log(), trophies=5324))
    [card] = season
    assert (card.offense_per_day, card.defense_per_day, card.net_per_day, card.net_days) == (320, -320, 0, 1)
    assert [(p.end, p.attacks, p.defenses) for p in card.shown[-2:]] == [(5324, 8, 8), (5324, 2, 2)]
    assert season_rows(embed) == {  # and none for the days nobody knows
        "12/22": ["—", "—", "—", "5324", "—"],
        "12/23": ["+320⁸", "-320⁸", "0", "5324", "—"],
        "12/24": ["+80²", "-80²", "0", "5324", "—"],
    }


async def test_the_season_page_ends_a_day_where_the_next_one_began(left, season):
    """The night's ranking was read before Dec 22's last battles: its 5,300, #700. The rank belongs to the
    end, and there are no battles to show: the log has lost some of them."""
    await ranks.store_full_ranking(left, "2026-12-22", [(OTHER, 1, 5400), (TAG, 700, 5300)])
    embed = await logs(left, Api(cut_log(), trophies=5324))
    point = next(p for p in season[0].days if p.day.isoformat() == "2026-12-22")
    assert (point.end, point.rank, point.tracked) == (5324, 2, False)
    assert season_rows(embed)["12/22"] == ["—", "—", "—", "5324", "#2"]


@pytest.mark.parametrize(("day", "read"), [(YESTERDAY, A_MOMENT_AGO), ("2026-11-29", LEFT_AT)])
async def test_a_recorded_day_keeps_its_rank(db, day, read):
    """Of a player ClashHero follows, and in a season that's over."""
    await store_player(db, read=read)
    await store_day(db, day, 5180, 5206, attacks=[26])
    await db.execute("UPDATE legend_days SET season_id = ?", (game_season(cog._noon(day)).id,))
    if read == A_MOMENT_AGO:
        await store_day(db, TODAY, 5206, 5206)
    await ranks.store_full_ranking(db, day, [(OTHER, 1, 5400), (TAG, 606, 5207)])
    rows = season_rows(await logs(db, Api(today_log()), day=day))
    assert rows[f"{day[5:7]}/{day[8:]}"][3:] == ["5206", "#606"]


async def test_a_day_recorded_in_part_is_whole_on_the_season_page(db):
    """They left yesterday at noon: the row had its one battle and a mark."""
    await store_player(db, read=f"{YESTERDAY}T12:00:00+00:00")
    await store_day(db, YESTERDAY, 5000, 5224, attacks=[40])
    assert season_rows(await logs(db, Api(error=TimeoutError())))["12/23"][3] == "*5224"
    embed = await logs(db, Api(today_log(), trophies=5380))
    assert season_rows(embed)["12/23"] == ["+320⁸", "-320⁸", "0", "5324", "—"]
    assert "part" not in embed.footer.text


async def test_the_season_page_has_the_last_days_before_a_demotion(db, season):
    log = [api_battle("2026-12-21T09:00", kind="ranked"), *log_of({"2026-12-20": 8, "2026-12-19": 8})]
    await logs(db, Api(log, trophies=40, league="Legend League II"))
    played = {p.day.isoformat(): (p.attacks, p.weekly) for p in season[0].days if p.attacks}
    assert played == {"2026-12-19": (8, False), "2026-12-20": (8, False), "2026-12-21": (1, True)}


async def test_the_season_page_leaves_out_a_day_the_log_only_has_part_of(db, season):
    await logs(db, Api(cut_log("ranked"), trophies=900, league="Legend League II"))
    played = [p.day.isoformat() for p in season[0].days if p.attacks]
    assert played == [YESTERDAY, TODAY]


# ------------------------------------------------------------------ /legends day


async def day_command(db, api, days_ago=0, player=TAG, user=1):
    inter = _interaction(db)
    inter.client = NS(db=db, coc=api)
    legends = cog.Legends(NS(db=db, coc=api))
    await cog.Legends.legends_day.callback(legends, inter, player, None, days_ago)
    [msg] = inter.followup.sent
    return msg


async def test_the_day_of_somebody_who_left_is_read_live(left, drawn):  # noqa: F811
    """The card said 0 attacks, 0 defenses and Total: 5206."""
    msg = await day_command(left, Api(today_log(), trophies=5380))
    card = drawn[-1]
    assert (card["player_name"], card["trophies"], card["today"]) == ("Alice", 5380, True)
    assert (len(card["attacks"]), len(card["defenses"])) == (2, 2)
    assert "content" not in msg


async def test_somebody_who_left_this_morning(db, drawn):  # noqa: F811
    """The profile was read after today's reset, but not since."""
    await store_player(db, read="2026-12-24T05:30:00+00:00")
    await store_day(db, TODAY, 5206, None)
    await day_command(db, Api(today_log()))
    assert len(drawn[-1]["attacks"]) == 2


async def test_a_player_never_seen_has_a_name(db, drawn):  # noqa: F811
    msg = await day_command(db, Api(today_log(), name="Zoe"))
    assert (drawn[-1]["player_name"], drawn[-1]["trophies"]) == ("Zoe", 5341)
    assert ids(msg["view"]) == [f"lg:dcl:{TAG[1:]}:{YESTERDAY}"]  # there's no season history


@pytest.mark.parametrize("night, known", [(YESTERDAY, True), (SEASON, True), ("2026-11-29", False)])
async def test_a_player_only_the_ranking_knows_has_a_season_page(db, drawn, night, known):  # noqa: F811
    """Its nights of this season are there to look at. It had no button to them."""
    await ranks.store_full_ranking(db, night, [(TAG, 606, 5304)])
    msg = await day_command(db, Api(today_log(), name="Zoe"))
    assert (ids(msg["view"])[-1] == f"lg:logs:{TAG[1:]}:{TODAY}") is known


async def test_a_day_followed_to_its_end_needs_no_read(db, drawn):  # noqa: F811
    await store_player(db, read="2026-12-23T12:00:00+00:00")
    await store_day(db, "2026-12-22", 5100, 5180, attacks=[40, 40])
    await store_day(db, YESTERDAY, 5180, 5206, attacks=[26])
    api = Api()
    msg = await day_command(db, api, days_ago=2)
    assert api.reads == 0
    assert (drawn[-1]["day"], len(drawn[-1]["attacks"])) == ("2026-12-22", 2)
    assert ids(msg["view"])[-1] == f"lg:logs:{TAG[1:]}:2026-12-22"


def day_buttons(msg):
    return [b.item.label for b in msg["view"].children]


@pytest.mark.parametrize("days_ago", [15, 14])
async def test_the_button_under_a_card_from_before_a_demotion_nobody_saw(left, drawn, days_ago):  # noqa: F811
    """The day before Alice left is all in the records, the one she left on isn't, and the battle log has
    neither. She has gone down since, so the button to today opens a week."""
    api = Api([api_battle(f"{TODAY}T06:00", kind="ranked")], trophies=40, league="Legend League II")
    msg = await day_command(left, api, days_ago=days_ago)
    assert (drawn[-1]["day"], drawn[-1]["today"]) == (f"2026-12-{24 - days_ago:02d}", False)
    assert day_buttons(msg) == ["This Week", "Legend Logs"]
    assert api.reads == 2


async def test_the_button_under_a_week_from_before_a_promotion_nobody_saw(db, week_card):  # noqa: F811
    await left_last_week(db)
    await store_day(db, "2026-12-13", 0, 80, attacks=[40, 40], battle_type="ranked")
    msg = await day_command(db, Api([api_battle(f"{TODAY}T06:00")]), days_ago=11)
    assert week_card[-1]["trophies"] == 80  # the week that ended on Dec 13, from the records
    assert day_buttons(msg) == ["Today", "Legend Logs"]


async def test_an_old_card_needs_no_answer(left, drawn):  # noqa: F811
    """The game is only asked for what the button to today opens, so the card says nothing about it."""
    msg = await day_command(left, Api(error=TimeoutError()), days_ago=15)
    assert drawn[-1]["day"] == "2026-12-09" and "content" not in msg
    assert day_buttons(msg) == ["Today", "Legend Logs"]


async def test_the_day_they_left_while_the_log_has_it(db, drawn):  # noqa: F811
    await store_player(db, read="2026-12-23T12:00:00+00:00")
    await store_day(db, YESTERDAY, 5180, 5206, attacks=[26])
    await day_command(db, Api(today_log()), days_ago=1)
    assert (len(drawn[-1]["attacks"]), len(drawn[-1]["defenses"])) == (8, 8)


async def test_the_day_they_left_once_the_log_has_lost_it(left, drawn):  # noqa: F811
    await day_command(left, Api(today_log()), days_ago=14)
    assert (drawn[-1]["day"], len(drawn[-1]["attacks"])) == (LEFT, 1)


async def test_a_day_nobody_recorded(left, drawn):  # noqa: F811
    msg = await day_command(left, Api(today_log()), days_ago=9)
    assert not drawn and "file" not in msg
    assert msg["embed"].description == NO_RECORD.format("on Dec 15")
    assert ids(msg["view"]) == [f"lg:dcl:{TAG[1:]}:{TODAY}", f"lg:logs:{TAG[1:]}:2026-12-15"]


async def test_a_day_only_the_ranking_knows(left, drawn):  # noqa: F811
    """The battle log has lost Dec 22."""
    msg = await day_command(left, Api(log_of({TODAY: 8, YESTERDAY: 8})), days_ago=2)
    assert (drawn[-1]["eod"], drawn[-1]["eod_rank"], drawn[-1]["tracked"]) == (5300, 700, False)
    assert msg["content"] == "ℹ️ No battles recorded for this day."


async def test_a_day_only_the_ranking_knows_while_the_api_is_down(left, drawn):  # noqa: F811
    msg = await day_command(left, Api(error=TimeoutError()), days_ago=2)
    assert (drawn[-1]["eod"], drawn[-1]["tracked"]) == (5300, False)
    down, note = msg["content"].splitlines()
    assert down.startswith(DOWN) and note == "ℹ️ No battles recorded for this day."


async def test_an_idle_day_the_log_still_has(left, drawn):  # noqa: F811
    """No battles, but the log goes back further: they had the day off."""
    await day_command(left, Api(log_of({"2026-12-20": 3})), days_ago=1)
    assert (drawn[-1]["day"], drawn[-1]["attacks"]) == (YESTERDAY, [])


async def test_a_quiet_day_right_after_a_battle(db):
    """What yesterday began and ended with isn't settled yet; that nothing happened is."""
    log = [api_battle("2026-12-24T10:20"), *log_of({"2026-12-20": 3})]
    embed = await logs(db, Api(log), "att", YESTERDAY)
    assert "**0/8** attacks" in embed.description


async def test_a_quiet_day_before_they_were_followed(db):
    """Only the nightly ranking has it, and it doesn't say how many battles there were."""
    await store_player(db, trophies=5364, read=A_MOMENT_AGO)
    await store_day(db, TODAY, 5324, 5364, attacks=[40])
    await ranks.store_full_ranking(db, YESTERDAY, [(TAG, 606, 5324)])
    embed = await logs(db, Api(log_of({TODAY: 1, "2026-12-20": 3})), "att", YESTERDAY)
    assert "**0/8** attacks" in embed.description


async def test_a_weekly_card_keeps_the_buttons_to_their_history(left, week_card):  # noqa: F811
    msg = await day_command(
        left, Api([api_battle(f"{TODAY}T06:00", kind="ranked")], league="Legend League II")
    )
    assert [b.item.label for b in msg["view"].children] == ["Last Week", "Legend Logs"]


async def test_a_weekly_card_after_a_week_in_legend_one(left, week_card):  # noqa: F811
    """Only the battle log knows when they went down."""
    log = [api_battle(f"{TODAY}T06:00", kind="ranked"), *log_of({"2026-12-20": 2})]
    msg = await day_command(left, Api(log, league="Legend League II"))
    assert [b.item.label for b in msg["view"].children] == ["Dec 20", "Legend Logs"]


@pytest.mark.parametrize("read", [A_MOMENT_AGO, LEFT_AT])
async def test_a_player_in_a_league_without_records_keeps_the_buttons(db, week_card, read):  # noqa: F811
    """ClashHero has none of their battles, but the pages behind the buttons have what is in the log."""
    await store_player(db, trophies=80, read=read, league="Golem League 20")
    log = [api_battle(f"{day}T06:00", kind="ranked") for day in ("2026-12-16", "2026-12-22", TODAY)]
    api = Api(log, trophies=80, league="Golem League 20")
    last_week = "Week of Dec\xa014 – Dec\xa021"
    for days_ago, total, when, toggle in ((0, 80, None, "Last Week"), (7, 40, last_week, "This Week")):
        msg = await day_command(db, api, days_ago=days_ago)
        assert (week_card[-1]["trophies"], week_card[-1]["when"]) == (total, when)
        assert [b.item.label for b in msg["view"].children] == [toggle, "Legend Logs"]
    rows = season_rows(await logs(db, api))
    assert [rows[day][3] for day in ("12/16", "12/22", "12/24")] == ["40", "40", "80"]


async def test_last_week_with_only_part_of_it_in_the_log(db, week_card):  # noqa: F811
    log = [
        api_battle(f"2026-12-{day}T{hour:02d}:00", kind="ranked") for day in (18, 22) for hour in range(6, 14)
    ]
    msg = await day_command(db, Api(log, trophies=320, league="Legend League II"), days_ago=7)
    assert week_card[-1]["trophies"] is None and len(week_card[-1]["attacks"]) == 8
    assert msg["content"] == "ℹ️ Only part of this week is still in **Alice**'s battle log."


async def test_the_stored_card_says_how_old_it_is_while_the_api_is_down(db, drawn):  # noqa: F811
    await store_player(db, read="2026-12-24T09:00:00+00:00")
    await store_day(db, TODAY, 5180, 5206, attacks=[26])
    msg = await day_command(db, Api(error=TimeoutError()))
    read = int(datetime(2026, 12, 24, 9, tzinfo=UTC).timestamp())
    assert msg["content"] == (
        f"⚠️ The Clash of Clans API didn't answer: shown from the bot's records, last read <t:{read}:R>"
    )
    assert (len(drawn[-1]["attacks"]), drawn[-1]["trophies"]) == (1, 5206)


async def test_a_day_after_the_last_read_while_the_api_is_down(left, drawn):  # noqa: F811
    """An empty card would say they haven't fought today, which nobody knows."""
    msg = await day_command(left, Api(error=coc.Maintenance()))
    assert not drawn and "file" not in msg
    assert (msg["embed"].author.name, msg["embed"].description) == (NO_ANSWER, NO_RECORD.format("on Dec 24"))


async def test_a_member_right_after_the_reset_while_the_api_is_down(member, drawn):  # noqa: F811
    """It was only a private error, although yesterday is in the records."""
    msg = await day_command(member, Api(error=coc.Maintenance()))
    assert msg["embed"].description == "ClashHero has no record of **Alice** on Dec 24 yet."
    assert ids(msg["view"]) == [f"lg:dc:{TAG[1:]}:{YESTERDAY}", f"lg:logs:{TAG[1:]}:{TODAY}"]


async def test_known_maintenance_on_the_day_card(member):
    """The notice is there once, and the game isn't asked."""
    api = Api()
    inter = _interaction(member)
    since = datetime(2026, 12, 24, 5, 6, tzinfo=UTC)
    down = NS(in_maintenance=True, maintenance_since=since, outage=False)
    bot = inter.client = NS(db=member, coc=api, collector=down)
    await cog.Legends.legends_day.callback(cog.Legends(bot), inter, TAG, None, 0)
    [msg] = inter.followup.sent
    assert api.reads == 0 and "content" not in msg
    assert msg["embed"].author.name.startswith("🛠️ Clash of Clans API maintenance since 05:06 UTC")


async def test_the_day_of_a_player_never_seen_while_the_api_is_down(db):
    with pytest.raises(coc.Maintenance):
        await day_command(db, Api(error=coc.Maintenance()))


@pytest.fixture
async def ranked(db):
    """ClashHero never read Alice, but its own ranking had her two nights ago and last night."""
    await ranks.store_full_ranking(db, "2026-12-22", [(TAG, 700, 5300)])
    await ranks.store_full_ranking(db, YESTERDAY, [(TAG, 606, 5324)])
    return db


async def test_the_day_of_a_player_only_the_ranking_knows_while_the_api_is_down(ranked, drawn):  # noqa: F811
    """They got nothing but a private error."""
    msg = await day_command(ranked, Api(error=coc.Maintenance()), days_ago=1)
    day = drawn[-1]
    assert (day["bod"], day["eod"], day["eod_rank"], day["tracked"]) == (5300, 5324, 606, False)
    night = int(datetime(2026, 12, 24, 4, 44, tzinfo=UTC).timestamp())
    assert msg["content"].splitlines()[0] == f"{DOWN}, last read <t:{night}:R>"

    msg = await day_command(ranked, Api(error=coc.Maintenance()))
    assert "on Dec 24" in msg["embed"].description and msg["embed"].author.name == NO_ANSWER
    assert ids(msg["view"]) == [f"lg:dc:{TAG[1:]}:{YESTERDAY}", f"lg:logs:{TAG[1:]}:{TODAY}"]


async def test_the_week_of_a_player_only_the_ranking_knows_while_the_api_is_down(ranked):
    embed = (await week(ranked, Api(error=coc.Maintenance())))["embed"]
    assert (embed.title, embed.author.name) == (TAG, DOWN)
    rows = week_rows(embed)
    assert (rows["Dec 22"][:2], rows["Dec 23"][:2]) == (["—", "5300"], ["5300", "5324"])


async def test_todays_top_200_of_a_player_never_read_while_the_api_is_down(ranked, drawn):  # noqa: F811
    read = datetime(2026, 12, 24, 10, 5, tzinfo=UTC)
    await ranks.store_rankings(ranked, [{"tag": TAG, "rank": 150, "trophies": 5633}], TODAY, read)
    msg = await day_command(ranked, Api(error=coc.Maintenance()))
    assert (drawn[-1]["trophies"], drawn[-1]["rank"], drawn[-1]["eod"]) == (5633, 150, 5324)
    assert msg["content"].splitlines()[0] == f"{DOWN}, last read <t:{int(read.timestamp())}:R>"
    assert "**5,633** trophies\n" in (await logs(ranked, Api(error=coc.Maintenance()))).description


async def test_an_account_only_the_ranking_knows_that_is_gone(ranked, drawn):  # noqa: F811
    gone = Api(error=coc.NotFound(NS(status=404), {}))
    msg = await day_command(ranked, gone, days_ago=1)
    assert "last read" not in msg["content"] and drawn[-1]["eod"] == 5324
    embed = await logs(ranked, gone)
    assert embed.author.name is None and "**5,324** trophies on Dec 23" in embed.description


async def test_the_day_of_an_account_that_is_gone(left, drawn):  # noqa: F811
    msg = await day_command(left, Api(error=coc.NotFound(NS(status=404), {})), days_ago=14)
    assert "content" not in msg and drawn[-1]["day"] == LEFT


async def test_a_tag_that_does_not_exist(db):
    with pytest.raises((coc.NotFound, ResolveError)):
        await day_command(db, Api(error=coc.NotFound(NS(status=404), {})))


async def test_the_account_menu_chooses_the_same_way(left, drawn):  # noqa: F811
    await store_player(left, tag=OTHER, name="Bob", read=A_MOMENT_AGO, trophies=4900)
    await store_day(left, TODAY, 4900, None, tag=OTHER)
    await left.link_player(OTHER, 1)
    await left.link_player(TAG, 1)
    api = Api(today_log(), trophies=5380)
    view = (await day_command(left, api, player=None))["view"]
    assert api.reads == 0 and drawn[-1]["player_name"] == "Bob"

    switch = click(NS(db=left, coc=api), private=True)
    switch.user = NS(id=1)
    view.select._values = [TAG]
    await view._on_select(switch)
    assert (drawn[-1]["player_name"], drawn[-1]["trophies"], len(drawn[-1]["attacks"])) == ("Alice", 5380, 2)
    [edit] = switch.edits
    assert ids(edit["view"])[1:] == [f"lg:dcl:{TAG[1:]}:{YESTERDAY}", f"lg:logs:{TAG[1:]}:{TODAY}"]


async def test_the_account_menu_changes_the_line_above_the_card(db, drawn):  # noqa: F811
    await store_player(db, tag=OTHER, name="Bob", read=A_MOMENT_AGO, trophies=4900)
    await store_day(db, TODAY, 4900, None, tag=OTHER)
    await store_player(db, read="2026-12-24T09:00:00+00:00")
    await store_day(db, TODAY, 5180, 5206, attacks=[26])
    await db.link_player(OTHER, 1)
    await db.link_player(TAG, 1)
    api = Api(error=TimeoutError())
    msg = await day_command(db, api, player=None)
    assert "content" not in msg and drawn[-1]["player_name"] == "Bob"

    switch = click(NS(db=db, coc=api), private=True)
    switch.user = NS(id=1)
    for tag in (TAG, OTHER):
        msg["view"].select._values = [tag]
        await msg["view"]._on_select(switch)
    assert switch.edits[0]["content"].startswith("⚠️ The Clash of Clans API didn't answer")
    assert switch.edits[1]["content"] is None


async def test_the_alert_buttons_choose_the_same_way(left, drawn):  # noqa: F811
    for button in (cog.LegendDayButton, cog.OpponentDayButton, cog.DayCardToggle):
        await button(TAG, TODAY).callback(click(NS(db=left, coc=Api(today_log(), trophies=5380))))
        assert (drawn[-1]["trophies"], len(drawn[-1]["attacks"])) == (5380, 2)


# ------------------------------------------------------------------ which kind of day it was


async def test_the_last_day_before_a_promotion_is_a_week(db, week_card):  # noqa: F811
    """In Legend League I since Monday; Sunday was the end of a weekly tournament."""
    log = [api_battle("2026-12-20T06:00", kind="ranked"), api_battle("2026-12-19T06:00", kind="ranked")]
    await day_command(db, Api([api_battle("2026-12-21T09:00"), *log]), days_ago=4)
    assert week_card[-1]["trophies"] == 80  # the trophies of now belong to another league


async def test_the_last_day_before_a_demotion_is_a_legend_day(db, drawn):  # noqa: F811
    log = [api_battle("2026-12-21T09:00", kind="ranked"), *log_of({"2026-12-20": 8, "2026-12-19": 1})]
    await day_command(db, Api(log, trophies=40, league="Legend League II"), days_ago=4)
    assert (drawn[-1]["day"], len(drawn[-1]["attacks"])) == ("2026-12-20", 8)


async def test_a_battle_that_ended_after_mondays_reset(db, monkeypatch, drawn):  # noqa: F811
    """It was still last week's: this week, promoted, they are in Legend League I."""
    monkeypatch.setattr(cog, "_now", lambda: datetime(2026, 12, 21, 6, tzinfo=UTC))
    log = [api_battle("2026-12-21T05:02", kind="ranked"), api_battle("2026-12-20T06:00", kind="ranked")]
    await day_command(db, Api(log, trophies=5000))
    assert (drawn[-1]["day"], drawn[-1]["attacks"]) == ("2026-12-21", [])


async def test_the_idle_week_they_left_in_before_a_promotion(db, week_card):  # noqa: F811
    """ClashHero last read them in it, in Legend League II, and neither it nor the log has a battle of it.
    It was called a week in Legend League I, where they are now."""
    await store_player(db, trophies=0, read="2026-12-14T20:00:00+00:00", league="Legend League II")
    await store_day(db, "2026-12-14", 0, 0)
    embed = (await week(db, Api(cut_log(), trophies=5100), weeks_ago=1))["embed"]
    assert embed.description.startswith("**Legend League II** · Week of Dec\xa014")
    assert week_rows(embed)["Dec 14"][:2] == ["0", "—"] and week_card[-1]["trophies"] is None
    now = (await week(db, Api(cut_log(), trophies=5100)))["embed"]
    assert now.description.startswith("**Legend League I** · Week of Dec\xa021")


async def test_the_first_day_after_a_promotion_has_7_battles(db, monkeypatch, drawn):  # noqa: F811
    monkeypatch.setattr(cog, "_now", lambda: datetime(2026, 12, 22, 18, tzinfo=UTC))
    log = [*log_of({"2026-12-21": 7}), api_battle("2026-12-20T06:00", kind="ranked")]
    await day_command(db, Api(log, trophies=5000), days_ago=1)
    assert drawn[-1]["cap"] == 7
    assert not any(b.autofill for b in drawn[-1]["defenses"])  # none was missing


async def test_a_first_day_after_a_promotion_with_8_battles(db, monkeypatch, drawn):  # noqa: F811
    """The game doesn't always shorten it."""
    monkeypatch.setattr(cog, "_now", lambda: datetime(2026, 12, 22, 18, tzinfo=UTC))
    log = [*log_of({"2026-12-21": 8}), api_battle("2026-12-20T06:00", kind="ranked")]
    await day_command(db, Api(log, trophies=5000), days_ago=1)
    assert drawn[-1]["cap"] == 8
