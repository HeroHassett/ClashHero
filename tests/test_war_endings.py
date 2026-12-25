"""Wars whose end the collector never saw: a regular war the clan searched again right after (or
that ended while the bot was down), and CWL rounds, which coc.py stops showing as the "current"
war the moment they end. The collector runs coc.py's own war logic against a fake Clash API (in
place of its HTTP layer), and the real Logs cog decides what gets posted."""

import asyncio
from collections import Counter
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import coc
import pytest
from test_autoroles import MEMBER, Server

from clashhero.cogs import logs as logs_mod
from clashhero.cogs.autoroles import Autoroles
from clashhero.cogs.logs import Logs
from clashhero.repos import autoroles, stats
from clashhero.repos import war as war_repo
from clashhero.services.collector import Collector

CLAN = "#C"
ROUNDS = 7  # an 8-clan CWL group


def ts(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y%m%dT%H%M%S.000Z")


class War:
    """One of #C's wars as the API shows it at a given time: attacks appear once they're made."""

    def __init__(
        self,
        prep: datetime,
        opponent: str = "#O",
        *,
        war_tag: str | None = None,
        flipped=False,
        friendly=False,
    ):
        self.prep = prep
        # coc.py calls a war friendly from its preparation length: CWL has 24 hours, random wars 23.
        length = timedelta(hours=1) if friendly else timedelta(hours=24) if war_tag else timedelta(hours=23)
        self.start = prep + length
        self.end = self.start + timedelta(hours=24)
        self.log_end = self.end  # the end time its war log entry shows
        self.clan = CLAN
        self.opponent, self.war_tag, self.flipped = opponent, war_tag, flipped
        self.ours = [("#A1", "Ann", 16, 1), ("#A2", "Bob", 15, 2), ("#A3", "Cid", 14, 3)]
        self.theirs = [("#Z1", "Zed", 16, 1), ("#Z2", "Yul", 15, 2), ("#Z3", "Xia", 14, 3)]
        self.per_member = 1 if war_tag else 2
        self.attacks: list[tuple[datetime, str, str, int]] = []

    def attack(self, at: datetime, attacker: str, defender: str, stars: int) -> "War":
        self.attacks.append((at, attacker, defender, stars))
        return self

    def state(self, now: datetime) -> str:
        return "preparation" if now < self.start else "inWar" if now < self.end else "warEnded"

    def _side(self, now: datetime, tag: str, members: list) -> dict:
        made = sorted(a for a in self.attacks if a[0] <= now and self.state(now) != "preparation")
        order = {a: i for i, a in enumerate(made, 1)}
        mine = [a for a in made if a[1] in {m[0] for m in members}]
        best: dict[str, tuple[int, float]] = {}
        for _, _, defender, stars in mine:
            best[defender] = max(best.get(defender, (0, 0.0)), (stars, 100.0 if stars == 3 else 70.0))
        return {
            "tag": tag,
            "name": "Us" if tag == CLAN else f"Clan {tag[1:]}",
            "clanLevel": 10,
            "badgeUrls": {"medium": f"https://badge/{tag[1:]}.png"},
            "attacks": len(mine),
            "stars": sum(s for s, _ in best.values()),
            "destructionPercentage": sum(d for _, d in best.values()) / len(members),
            "members": [
                {
                    "tag": t,
                    "name": name,
                    "townhallLevel": th,
                    "mapPosition": pos,
                    "attacks": [
                        {
                            "attackerTag": a[1],
                            "defenderTag": a[2],
                            "stars": a[3],
                            "destructionPercentage": 100.0 if a[3] == 3 else 70.0,
                            "order": order[a],
                            "duration": 120,
                        }
                        for a in mine
                        if a[1] == t
                    ],
                }
                for t, name, th, pos in members
            ],
        }

    def json(self, now: datetime) -> dict:
        ours, theirs = self._side(now, self.clan, self.ours), self._side(now, self.opponent, self.theirs)
        data = {
            "state": self.state(now),
            "teamSize": 3,
            "preparationStartTime": ts(self.prep),
            "startTime": ts(self.start),
            "endTime": ts(self.end),
            "clan": theirs if self.flipped else ours,
            "opponent": ours if self.flipped else theirs,
        }
        if not self.war_tag:
            data["attacksPerMember"] = 2
        return data

    def log_entry(self) -> dict:
        """Its entry in the clan's war log, once it's over."""
        ours, theirs = self._side(self.end, CLAN, self.ours), self._side(self.end, self.opponent, self.theirs)
        score = [(side["stars"], side["destructionPercentage"]) for side in (ours, theirs)]
        result = "win" if score[0] > score[1] else "lose" if score[0] < score[1] else "tie"
        keep = ("tag", "name", "clanLevel", "badgeUrls", "attacks", "stars", "destructionPercentage")
        return {
            "result": result,
            "endTime": ts(self.log_end),
            "teamSize": 3,
            "attacksPerMember": 2,
            "clan": {k: ours[k] for k in keep},
            "opponent": {k: theirs[k] for k in keep if k != "attacks"},
        }


class FakeAPI:
    """The Clash API's war endpoints for #C at a settable time, in place of coc.py's HTTP layer, and
    the clan with its member list."""

    def __init__(self, now: datetime):
        self.now = now
        self.members = {"#A1": "Ann", "#A2": "Bob", "#A3": "Cid"}  # who is in #C
        self.war: War | None = None  # what /currentwar shows (None: not in a war)
        self.log: list[War] = []  # the war log, newest first
        self.rounds: list[War] = []  # this CWL season's rounds, one war each for #C
        self.others: list[War] = []  # the group's other wars, listed before #C's in their round
        self.calls: Counter[str] = Counter()
        self.failing: set[str] = set()  # endpoints answering with a gateway error
        self.maintenance: set[str] = set()  # endpoints answering "in maintenance"
        self.private_log = False
        self.log_limits: list[int | None] = []
        self.as_of: dict[str, datetime] = {}  # war tag -> a lagging API shows the war as at this time
        self.repeats = timedelta(0)  # how long an answer about a CWL war or group stays the same
        self.answered: dict[str, datetime] = {}  # the time that answer is from
        self.replaced: dict[str, War] = {}  # war tag -> another war served under it
        self.gone: set[str] = set()  # war tags it no longer serves

    def _call(self, name: str) -> None:
        self.calls[name] += 1
        if name in self.failing:
            raise coc.GatewayError(504, {"reason": "gateway"})
        if name in self.maintenance:
            raise coc.Maintenance(503, {"reason": "inMaintenance"})

    def _as_of(self, name: str) -> datetime:
        """The time the answer is from: now, unless the API lags or repeats an earlier one."""
        if name in self.as_of:
            return self.as_of[name]
        since = self.now - self.answered.get(name, self.now - self.repeats)
        if not timedelta(0) <= since < self.repeats:
            self.answered[name] = self.now
        return self.answered[name]

    async def get_clan(self, tag, **kwargs):
        self._call("clan")
        entry = {"role": "member", "townHallLevel": 16, "trophies": 5000, "builderBaseTrophies": 0}
        members = [{"tag": t, "name": n, **entry} for t, n in self.members.items()]
        return {"tag": CLAN, "name": "Us", "clanLevel": 10, "badgeUrls": {}, "memberList": members}

    async def get_clan_current_war(self, tag, **kwargs):
        self._call("currentwar")
        return self.war.json(self.now) if self.war else {"state": "notInWar"}

    async def get_clan_war_league_group(self, tag, **kwargs):
        self._call("leaguegroup")
        if not self.rounds:
            raise coc.NotFound(404, {"reason": "notFound"})
        # A round's war tags are listed once its preparation starts; later rounds show "#0". On round
        # 1's preparation day, and in the minutes between two battle days, the group is in preparation.
        now = self._as_of("leaguegroup")
        tags = [
            [*(o.war_tag for o in self.others if o.prep == w.prep), w.war_tag] if now >= w.prep else ["#0"]
            for w in self.rounds
        ]
        on = any(w.start <= now < w.end for w in self.rounds)
        return {
            "state": "ended" if now >= self.rounds[-1].end else "inWar" if on else "preparation",
            "season": f"{self.rounds[0].prep:%Y-%m-%d}",
            "clans": [
                {
                    "tag": CLAN,
                    "name": "Us",
                    "clanLevel": 10,
                    "badgeUrls": {},
                    "members": [
                        {"tag": t, "name": n, "townHallLevel": th} for t, n, th, _ in self.rounds[0].ours
                    ],
                }
            ],
            "rounds": [{"warTags": t} for t in tags],
        }

    async def get_cwl_wars(self, war_tag, **kwargs):
        self._call(war_tag)
        wars = [*self.rounds, *self.others]
        war = self.replaced.get(war_tag) or next((w for w in wars if w.war_tag == war_tag), None)
        if war is None or war_tag in self.gone:
            raise coc.NotFound(404, {"reason": "notFound"})
        return war.json(self._as_of(war_tag))

    async def get_clan_war_log(self, tag, **kwargs):
        self._call("warlog")
        self.log_limits.append(kwargs.get("limit"))
        if self.private_log:
            raise coc.Forbidden(403, {"reason": "accessDenied"})
        league = {  # a CWL season's entry: no opponent, no result
            "endTime": ts(self.now - timedelta(days=20)),
            "teamSize": 15,
            "clan": {"tag": CLAN, "name": "Us", "badgeUrls": {}, "clanLevel": 10, "stars": 90},
            "opponent": {"badgeUrls": {}},
        }
        return {"items": [w.log_entry() for w in self.log] + [league]}


class Bot:
    """Sends the collector's events to the real Logs cog, and to other ``listeners``."""

    def __init__(self, db, api: FakeAPI):
        self.db = db
        self.coc = coc.Client()
        self.coc.http = api
        self.coc.loop = asyncio.get_running_loop()
        self.config = NS(
            clan_poll_seconds=60,
            player_poll_seconds=60,
            war_poll_seconds=120,
            raid_poll_seconds=600,
            api_concurrency=10,
            quiet_warn_seconds=600,
        )
        self.events: list[tuple[str, object]] = []
        self.logs = Logs(self)
        self.listeners: list[object] = []  # other cogs
        self._handling: list[asyncio.Future] = []

    def dispatch(self, name: str, event) -> None:
        self.events.append((name, event))
        for cog in (self.logs, *self.listeners):
            if handler := getattr(cog, f"on_{name}", None):
                self._handling.append(asyncio.ensure_future(handler(event)))

    async def settle(self) -> None:
        while self._handling:
            handling, self._handling = self._handling, []
            await asyncio.gather(*handling)


@pytest.fixture
def posts(monkeypatch):
    sent: list[tuple[str, object]] = []

    async def fake_send_clan_log(bot, clan_tag, log_type, embed, *, content=None, view=None, only=None):
        sent.append((log_type, embed))
        return []

    monkeypatch.setattr(logs_mod, "send_clan_log", fake_send_clan_log)
    return sent


@pytest.fixture
async def world(db, posts):
    """The fake API and the collector, at the real time: what's news depends on it."""
    now = datetime.now(UTC).replace(microsecond=0)
    await db.add_guild_clan(1, CLAN)
    for log_type in ("war_state", "war_attacks", "war_missed", "cwl_attacks", "cwl_missed"):
        await db.set_clan_log(1, CLAN, log_type, 99)
    api = FakeAPI(now)
    bot = Bot(db, api)
    col = Collector(bot)

    async def poll(at: datetime) -> None:
        api.now = at
        await col._poll_war(CLAN, at)
        await bot.settle()

    async def poll_clan(at: datetime) -> None:
        await col._poll_clan(CLAN, at)
        await bot.settle()

    return NS(now=now, db=db, api=api, bot=bot, col=col, poll=poll, poll_clan=poll_clan, posts=posts)


def regular_war(end: datetime) -> War:
    """Ann attacks twice, Bob once early and once in the last minutes, Cid never."""
    war = War(end - timedelta(hours=47))
    war.attack(war.start + timedelta(hours=2), "#A1", "#Z1", 2)
    war.attack(war.start + timedelta(hours=3), "#A1", "#Z2", 3)
    war.attack(war.start + timedelta(hours=4), "#A2", "#Z3", 1)
    war.attack(war.start + timedelta(hours=5), "#Z1", "#A1", 1)
    war.attack(war.end - timedelta(minutes=3), "#A2", "#Z1", 3)  # after the bot's last look
    return war


def state_changes(bot) -> list[tuple[str | None, str]]:
    return [(e.old_state, e.new_state) for n, e in bot.events if n == "clash_war_state"]


def titles(posts) -> list[tuple[str, str]]:
    return [(log_type, e.title or "") for log_type, e in posts]


async def test_missed_end_is_finished_from_the_war_log(world):
    # The clan searched again within a poll of the war's end, so the API never showed it ended.
    now = world.now
    war = regular_war(now - timedelta(minutes=8))
    world.api.war = war
    await world.poll(war.end - timedelta(minutes=10))
    world.api.war = War(now - timedelta(minutes=3), opponent="#NEXT")
    world.api.log = [war]
    world.posts.clear()
    world.bot.events.clear()
    await world.poll(now)

    row = await world.db.fetchone("SELECT * FROM wars WHERE opponent_tag = '#O'")
    assert (row["state"], row["result"]) == ("warEnded", "win")
    assert (row["clan_stars"], row["opponent_stars"]) == (7, 1)  # the final score, from the war log
    assert row["clan_attacks"] == 4  # the war log's count, one more than the bot saw
    assert state_changes(world.bot) == [("inWar", "warEnded"), (None, "preparation")]
    assert [n for n, e in world.bot.events if e.war["opponent_tag"] == "#O"] == [
        "clash_war_state",
        "clash_war_update",
    ]
    assert titles(world.posts) == [("war_state", "War vs Clan O"), ("war_state", "War vs Clan NEXT")]
    assert "**Victory**" in world.posts[0][1].description
    # No missed-attacks post: Bob's last attack was never seen, and the post would name him.

    await world.poll(now + timedelta(minutes=2))
    assert world.api.calls["warlog"] == 1  # finished once; nothing more to look up
    assert world.api.log_limits == [50]  # the latest wars are enough


async def test_a_war_is_over_as_soon_as_the_game_shows_the_next_one(world):
    """Not a minute after its end time: then the next war would be posted first."""
    now = world.now
    war = regular_war(now - timedelta(seconds=30))
    world.api.war = war
    await world.poll(war.end - timedelta(minutes=2))
    world.api.war = War(now - timedelta(seconds=10), opponent="#NEXT")
    world.api.log = [war]
    world.posts.clear()
    await world.poll(now)
    assert titles(world.posts) == [
        ("war_state", "War vs Clan O"),
        ("war_missed", "Missed attacks"),
        ("war_state", "War vs Clan NEXT"),
    ]


async def test_who_plays_the_next_round_too_keeps_the_war_role(world, db):
    """The role goes by the clan's latest war: that's the next one by the time the result is told."""
    await autoroles.set_mapping(db, 1, "war", CLAN, "war", MEMBER)
    await db.link_player("#A1", 10)
    server, lost = Server(), []
    ann = server.add(10, MEMBER)

    async def remove_roles(*roles, reason=None):
        lost.extend(roles)

    await cwl_round_two_ended(world)
    ann.remove_roles, world.bot.get_guild = remove_roles, lambda guild_id: server
    world.bot.listeners.append(Autoroles(world.bot))
    await world.poll(world.now)
    assert state_changes(world.bot) == [("inWar", "warEnded"), (None, "inWar")]
    assert lost == []


async def test_an_old_war_that_cant_be_finished_doesnt_stop_the_next_for_long(world, monkeypatch, caplog):
    now = world.now
    war = regular_war(now - timedelta(minutes=8))
    world.api.war = war
    await world.poll(war.end - timedelta(minutes=10))
    world.api.war = War(now - timedelta(minutes=3), opponent="#NEXT")
    world.api.log = [war]

    async def broken(row, entry):
        raise ValueError("odd data after a game update")

    monkeypatch.setattr(world.col, "_close_war", broken)
    await world.poll(now)
    await world.poll(now + timedelta(minutes=8))
    stored = await world.db.fetchall("SELECT opponent_tag, state FROM wars ORDER BY preparation_start")
    assert [tuple(r) for r in stored] == [("#O", "inWar"), ("#NEXT", "preparation")]
    assert "odd data after a game update" in caplog.text


async def test_a_result_is_told_though_the_next_war_cant_be_stored(world, monkeypatch):
    now = world.now
    war = regular_war(now - timedelta(minutes=8))
    world.api.war = war
    await world.poll(war.end - timedelta(minutes=10))
    world.api.war = War(now - timedelta(minutes=3), opponent="#NEXT")
    world.api.log = [war]
    world.posts.clear()

    async def broken(*args):
        raise ValueError("odd data after a game update")

    monkeypatch.setattr(world.col, "_store_war_members", broken)
    with pytest.raises(ValueError, match="odd data"):
        await world.poll(now)
    await world.bot.settle()
    assert titles(world.posts) == [("war_state", "War vs Clan O")]


async def test_a_missed_end_leaves_the_enemys_attack_count_unknown(world):
    """The war log has the final score, but not how many attacks the enemy used: the count of the
    bot's last look isn't posted beside it."""
    now = world.now
    war = regular_war(now - timedelta(minutes=8))
    war.attack(war.end - timedelta(minutes=2), "#Z2", "#A2", 3)  # also after the bot's last look
    world.api.war = war
    await world.poll(war.end - timedelta(minutes=10))
    world.api.war = None
    world.api.log = [war]
    world.posts.clear()
    await world.poll(now)

    row = await world.db.fetchone("SELECT * FROM wars WHERE opponent_tag = '#O'")
    assert (row["opponent_stars"], row["opponent_attacks"]) == (4, None)
    [(log_type, post)] = world.posts
    assert log_type == "war_state" and "**Victory**" in post.description
    [attacks] = [f.value for f in post.fields if f.name == "Attacks"]
    assert "**4**/6" in attacks and "Theirs" not in attacks


async def test_attacks_never_seen_arent_counted_as_missed(world):
    now = world.now
    seen = regular_war(now - timedelta(days=3))  # a war whose end the bot saw: Cid really missed
    seen.opponent = "#OLD"
    world.api.war = seen
    await world.poll(seen.end - timedelta(minutes=10))
    await world.poll(seen.end + timedelta(minutes=1))
    # Then a war finished from the war log, whose score counts Bob's last attack the bot never saw.
    war = regular_war(now - timedelta(minutes=8))
    world.api.war = war
    await world.poll(war.end - timedelta(minutes=10))
    world.api.war = War(now - timedelta(minutes=3), opponent="#NEXT")
    world.api.log = [war]
    await world.poll(now)
    assert (await world.db.fetchone("SELECT result FROM wars WHERE opponent_tag = '#O'"))["result"] == "win"

    rows = await stats.missed_attacks(world.db, [CLAN], now - timedelta(days=5), now + timedelta(days=1))
    assert [(r["name"], r["opponent_name"], r["missed"]) for r in rows] == [("Cid", "Clan OLD", 2)]
    assert (await war_repo.player_war_history(world.db, ["#A2"])).offense.missed == 0  # Bob
    assert (await war_repo.player_war_history(world.db, ["#A3"])).offense.missed == 2  # Cid


@pytest.mark.parametrize(
    ("back", "clan_first", "marked"),
    [(True, True, False), (True, False, False), (False, True, True), (False, False, False)],
)
async def test_the_missed_attacks_post_marks_only_who_is_known_to_have_left(world, back, clan_first, marked):
    """Cid leaves on battle day. Then the bot is down until ten minutes after the war's end, and
    can't know whether he came back in time. It reads the war or the clan first: there's no order."""
    end = world.now - timedelta(minutes=10)
    world.api.war = regular_war(end)
    for at in (end - timedelta(hours=8), end - timedelta(hours=5)):
        await world.poll_clan(at)
        await world.poll(at)
        world.api.members.pop("#A3", None)
    if back:
        world.api.members["#A3"] = "Cid"
    world.posts.clear()
    if clan_first:
        await world.poll_clan(world.now)
    await world.poll(world.now)
    [post] = [e for log_type, e in world.posts if log_type == "war_missed"]
    assert "Cid" in post.description and post.description.endswith(" · left the clan") == marked


async def test_war_that_ended_days_ago_is_finished_quietly(world):
    # The bot was down when the war ended, two days ago.
    war = regular_war(world.now - timedelta(days=2))
    world.api.war = war
    await world.poll(war.end - timedelta(minutes=10))
    world.api.war = None
    world.api.log = [war]
    world.posts.clear()
    await world.poll(world.now)

    row = await world.db.fetchone("SELECT * FROM wars")
    assert (row["state"], row["result"], row["clan_stars"]) == ("warEnded", "win", 7)
    assert state_changes(world.bot)[-1] == ("inWar", "warEnded")
    assert world.posts == []


async def test_war_missing_from_the_war_log_ends_with_no_result(world):
    now = world.now
    war = regular_war(now - timedelta(minutes=8))
    world.api.war = war
    await world.poll(war.end - timedelta(minutes=10))
    world.api.war = None
    world.api.log = [regular_war(now - timedelta(days=3))]  # an older war against the same clan
    world.api.failing = {"warlog"}
    world.posts.clear()
    await world.poll(now)
    assert (await world.db.fetchone("SELECT state FROM wars"))["state"] == "inWar"  # tried again later

    world.api.failing = set()
    await world.poll(war.end + timedelta(minutes=59))  # the war log may just not list it yet
    assert (await world.db.fetchone("SELECT state FROM wars"))["state"] == "inWar"
    assert world.api.calls["warlog"] == 2  # one look per cycle

    await world.poll(war.end + timedelta(minutes=61))
    row = await world.db.fetchone("SELECT * FROM wars")
    assert (row["state"], row["result"]) == ("warEnded", None)  # never guessed
    assert (row["clan_stars"], row["opponent_stars"]) == (6, 1)  # as last seen
    assert state_changes(world.bot)[-1] == ("inWar", "warEnded")
    assert world.posts == []


async def test_war_log_entry_listed_a_cycle_late_gives_the_result(world):
    now = world.now
    war = regular_war(now - timedelta(minutes=3))
    world.api.war = war
    await world.poll(war.end - timedelta(minutes=10))
    world.api.war = None  # the clan searched again; the war log doesn't list the war yet
    world.bot.events.clear()
    await world.poll(now)
    assert (await world.db.fetchone("SELECT state FROM wars"))["state"] == "inWar"
    assert state_changes(world.bot) == []

    world.api.log = [war]
    await world.poll(now + timedelta(minutes=2))
    row = await world.db.fetchone("SELECT * FROM wars")
    assert (row["state"], row["result"], row["clan_stars"]) == ("warEnded", "win", 7)
    assert state_changes(world.bot) == [("inWar", "warEnded")]


async def test_the_next_war_waits_until_the_war_log_lists_the_one_before(world):
    now = world.now
    war = regular_war(now - timedelta(minutes=3))
    world.api.war = war
    await world.poll(war.end - timedelta(minutes=10))
    world.api.war = War(now - timedelta(minutes=1), opponent="#NEXT")
    world.posts.clear()
    await world.poll(now)
    assert world.posts == []
    world.api.log = [war]
    await world.poll(now + timedelta(minutes=2))
    assert titles(world.posts) == [("war_state", "War vs Clan O"), ("war_state", "War vs Clan NEXT")]


async def test_private_war_log_ends_the_war_with_no_result_after_an_hour(world):
    war = regular_war(world.now - timedelta(minutes=8))
    world.api.war = war
    await world.poll(war.end - timedelta(minutes=10))
    world.api.war = None
    world.api.log = [war]
    world.api.private_log = True
    await world.poll(world.now)
    await world.poll(war.end + timedelta(minutes=59))
    assert (await world.db.fetchone("SELECT state FROM wars"))["state"] == "inWar"
    await world.poll(war.end + timedelta(minutes=61))
    row = await world.db.fetchone("SELECT * FROM wars")
    assert (row["state"], row["result"]) == ("warEnded", None)


@pytest.mark.parametrize(
    ("length", "war_type"),
    [
        (timedelta(hours=20), "friendly"),
        (timedelta(hours=23), "random"),
        (timedelta(hours=23, minutes=50), "random"),  # a regular war after a maintenance
        (timedelta(hours=24), "friendly"),  # the longest preparation of a friendly war
        (timedelta(hours=24, seconds=1), "random"),
    ],
)
async def test_a_friendly_war_is_known_by_its_preparation_time(world, length, war_type):
    war = War(world.now - timedelta(hours=1))
    war.start = war.prep + length
    war.end = war.start + timedelta(hours=24)
    world.api.war = war
    await world.poll(world.now)
    assert (await world.db.fetchone("SELECT war_type FROM wars"))["war_type"] == war_type


async def test_friendly_war_ends_at_once_without_the_war_log(world):
    war = War(world.now - timedelta(hours=25, minutes=3), friendly=True)  # ended three minutes ago
    war.attack(war.start + timedelta(hours=1), "#A1", "#Z1", 3)
    world.api.war = war
    await world.poll(war.end - timedelta(minutes=10))
    world.api.war = None  # friendly wars never reach the war log
    await world.poll(world.now)
    row = await world.db.fetchone("SELECT * FROM wars")
    assert (row["war_type"], row["state"], row["result"]) == ("friendly", "warEnded", None)
    assert world.api.calls["warlog"] == 0


async def test_war_log_end_time_a_few_seconds_off_still_matches(world):
    war = regular_war(world.now - timedelta(minutes=8))
    world.api.war = war
    await world.poll(war.end - timedelta(minutes=10))
    world.api.war = None
    war.log_end = war.end + timedelta(seconds=4)
    lost = regular_war(war.end + timedelta(minutes=9))  # the same opponent, further off: lost
    lost.attacks = [(lost.start + timedelta(hours=1), "#Z1", "#A1", 3)]
    world.api.log = [lost, war]
    await world.poll(world.now)
    row = await world.db.fetchone("SELECT * FROM wars")
    assert (row["state"], row["result"], row["clan_stars"]) == ("warEnded", "win", 7)  # the closest


async def test_maintenance_while_finishing_leaves_the_war_for_later(world):
    war = regular_war(world.now - timedelta(minutes=8))
    world.api.war = war
    await world.poll(war.end - timedelta(minutes=10))
    world.api.war = None
    world.api.log = [war]
    world.api.maintenance = {"warlog"}
    world.bot.events.clear()
    await world.poll(world.now)
    assert (await world.db.fetchone("SELECT state FROM wars"))["state"] == "inWar"
    assert state_changes(world.bot) == []
    world.api.maintenance = set()
    await world.poll(world.now + timedelta(minutes=2))
    assert (await world.db.fetchone("SELECT result FROM wars"))["result"] == "win"


async def test_overdue_wars_of_clans_no_server_tracks_are_closed_quietly(world):
    # A clan removed from every server is never polled again, so the API can't finish its wars.
    gone = "#GONE"
    stored = [
        ("inWar", world.now - timedelta(days=24)),
        ("preparation", world.now - timedelta(days=2)),
        ("inWar", world.now + timedelta(hours=3)),  # still running: left alone
    ]
    for i, (state, end) in enumerate(stored):
        await world.db.execute(
            "INSERT INTO wars (clan_tag, preparation_start, opponent_tag, war_type, state, end_time, "
            "clan_stars) VALUES (?, ?, ?, 'random', ?, ?, 5)",
            (gone, (end - timedelta(hours=47)).isoformat(), f"#O{i}", state, end.isoformat()),
        )
    world.api.war = None
    await world.col._poll_wars()
    await world.bot.settle()

    rows = await world.db.fetchall("SELECT * FROM wars WHERE clan_tag = ? ORDER BY id", (gone,))
    assert [(r["state"], r["result"], r["clan_stars"]) for r in rows] == [
        ("warEnded", None, 5),  # the result was never seen, so it stays unknown
        ("warEnded", None, 5),
        ("inWar", None, 5),
    ]
    # Nothing is announced or changed for a clan no server follows, and its wars cost no API calls.
    assert [e for _, e in world.bot.events if e.clan_tag == gone] == []
    assert world.posts == [] and world.api.calls["warlog"] == 0


async def test_war_in_progress_is_not_touched(world):
    now = world.now
    world.api.war = regular_war(now + timedelta(hours=5))
    await world.poll(now)
    current = world.api.war
    world.api.war = None  # a moment where the API shows no war: the stored one hasn't ended
    await world.poll(now + timedelta(minutes=2))
    world.api.war = current
    await world.db.execute(  # an earlier war, ending 30 seconds before the next poll
        "INSERT INTO wars (clan_tag, preparation_start, opponent_tag, war_type, state, end_time) "
        "VALUES (?, ?, '#SOON', 'random', 'inWar', ?)",
        (CLAN, (now - timedelta(days=2)).isoformat(), (now + timedelta(seconds=210)).isoformat()),
    )
    await world.poll(now + timedelta(minutes=4))
    assert world.api.calls["warlog"] == 0
    states = [r["state"] for r in await world.db.fetchall("SELECT state FROM wars ORDER BY id")]
    assert states == ["inWar", "inWar"]


def cwl_season(first_prep: datetime) -> list[War]:
    """Seven rounds, one day apart; #C's war in round r has the tag #Wr."""
    rounds = []
    for r in range(1, ROUNDS + 1):
        war = War(first_prep + (r - 1) * timedelta(hours=24), f"#O{r}", war_tag=f"#W{r}", flipped=r % 2 == 0)
        war.attack(war.start + timedelta(hours=1), "#A1", "#Z1", 2)
        war.attack(war.start + timedelta(hours=2), "#Z1", "#A1", 1)
        rounds.append(war)
    return rounds


async def test_cwl_round_is_finished_after_current_moves_on(world, db):
    await db.set_clan_log(1, CLAN, "cwl_missed", 99)
    now = world.now
    # Round 2 ended two minutes ago; coc.py's "current" war is round 3 from that moment on.
    rounds = cwl_season(now - timedelta(minutes=2) - timedelta(hours=72))
    two = rounds[1]
    assert two.end == now - timedelta(minutes=2)
    two.attack(two.end - timedelta(minutes=4), "#A2", "#Z2", 3)  # in its final minutes
    two.attack(two.end - timedelta(seconds=40), "#Z2", "#A2", 3)
    world.api.rounds = rounds
    await world.poll(two.start + timedelta(hours=3))  # round 2 first seen
    await world.poll(two.end - timedelta(minutes=5))  # its last poll before the end
    world.posts.clear()
    world.bot.events.clear()
    fetched = world.api.calls["#W2"]
    await world.poll(now)

    assert world.api.calls["#W2"] == fetched + 1  # refetched by its war tag
    row = await db.fetchone("SELECT * FROM wars WHERE war_tag = '#W2'")
    assert (row["state"], row["cwl_round"], row["result"]) == ("warEnded", 2, "win")
    assert (row["clan_stars"], row["opponent_stars"], row["clan_attacks"]) == (5, 4, 2)
    late = [e.attack for n, e in world.bot.events if n == "clash_war_attack" and e.war["war_tag"] == "#W2"]
    assert [(a["attacker_tag"], a["is_opponent"]) for a in late] == [("#A2", 0), ("#Z2", 1)]
    assert ("inWar", "warEnded") in state_changes(world.bot)
    three = await db.fetchone("SELECT state, cwl_round FROM wars WHERE war_tag = '#W3'")
    assert (three["state"], three["cwl_round"]) == ("inWar", 3)

    by_type: dict[str, list] = {}
    for log_type, e in world.posts:
        by_type.setdefault(log_type, []).append(e)
    assert len(by_type["cwl_attacks"]) == 2  # the attacks made in its last minutes
    [result] = [e for e in by_type["war_state"] if e.title.startswith("CWL round 2")]
    assert "**Round 2 won**" in result.description
    [missed] = by_type["cwl_missed"]
    assert "Cid" in missed.description and "Bob" not in missed.description

    await world.poll(now + timedelta(minutes=2))
    assert world.api.calls["#W2"] == fetched + 1  # finished: not fetched again


async def test_cwl_round_from_weeks_ago_is_finished_quietly(world, db):
    await db.set_clan_log(1, CLAN, "cwl_missed", 99)
    rounds = cwl_season(world.now - timedelta(days=24))
    world.api.rounds = rounds
    six = rounds[5]
    await world.poll(six.end - timedelta(hours=1))  # the bot stopped seeing it here
    six.attack(six.end - timedelta(minutes=30), "#A2", "#Z2", 3)
    world.posts.clear()
    await world.poll(world.now)  # the season is long over; its rounds are still served by war tag

    row = await db.fetchone("SELECT * FROM wars WHERE war_tag = '#W6'")
    assert (row["state"], row["cwl_round"], row["result"]) == ("warEnded", 6, "win")
    assert await db.fetchval("SELECT COUNT(*) FROM war_attacks WHERE war_id = ?", (row["id"],)) == 3
    assert world.posts == []


async def cwl_round_two_ended(world) -> War:
    """Round 2 stored as in war; it ended two minutes ago and "current" is round 3."""
    rounds = cwl_season(world.now - timedelta(minutes=2) - timedelta(hours=72))
    world.api.rounds = rounds
    await world.poll(rounds[1].end - timedelta(minutes=5))
    world.bot.events.clear()
    return rounds[1]


async def test_refetch_showing_another_war_falls_back_to_the_war_log(world, db):
    two = await cwl_round_two_ended(world)
    world.api.replaced["#W2"] = War(two.prep - timedelta(days=30), "#ELSE", war_tag="#W2")
    await world.poll(world.now)
    assert world.api.calls["warlog"] == 1
    rows = await db.fetchall("SELECT state FROM wars WHERE war_tag = '#W2'")
    assert [r["state"] for r in rows] == ["inWar"]  # not stored as a new war; the log has no CWL wars
    await world.poll(two.end + timedelta(minutes=61))
    row = await db.fetchone("SELECT state, result FROM wars WHERE war_tag = '#W2'")
    assert (row["state"], row["result"]) == ("warEnded", None)


async def test_refetch_still_in_war_leaves_the_round_open(world, db):
    two = await cwl_round_two_ended(world)
    world.api.as_of["#W2"] = two.end - timedelta(minutes=1)  # the API hasn't caught up yet
    await world.poll(world.now)
    assert (await db.fetchone("SELECT state FROM wars WHERE war_tag = '#W2'"))["state"] == "inWar"
    assert [e for n, e in world.bot.events if n == "clash_war_state" and e.war["war_tag"] == "#W2"] == []
    del world.api.as_of["#W2"]
    await world.poll(world.now + timedelta(minutes=2))
    assert (await db.fetchone("SELECT state FROM wars WHERE war_tag = '#W2'"))["state"] == "warEnded"


# ------------------------------------------------------------------ rounds read again by war tag


async def store_round_one(world) -> War:
    """Round 1 of a past CWL season, stored by a poll on its battle day; Bob attacks after that
    poll, in the round's last minutes."""
    rounds = cwl_season(world.now - timedelta(days=9))  # every round over by now
    world.api.rounds = rounds
    one = rounds[0]
    await world.poll(one.start + timedelta(hours=3))
    one.attack(one.end - timedelta(minutes=10), "#A2", "#Z2", 3)
    world.api.now = world.now  # the API answers as of now, when _poll_wars runs
    return one


async def round_one(world):
    row = await world.db.fetchone("SELECT * FROM wars WHERE war_tag = '#W1'")
    ours = await world.db.fetchall(
        "SELECT attacker_tag FROM war_attacks WHERE war_id = ? AND is_opponent = 0", (row["id"],)
    )
    return row, sorted(r["attacker_tag"] for r in ours)


async def test_untracked_clans_cwl_round_is_read_again_by_its_war_tag_before_closing(world):
    """A clan dropped by every server mid-round still gets the round's last attacks: it's read
    once more by its war tag, quietly, instead of being closed with what the bot had."""
    await store_round_one(world)
    await world.db.remove_guild_clan(1, CLAN)
    world.bot.events.clear()
    await world.col._poll_wars()
    await world.bot.settle()
    row, attackers = await round_one(world)
    assert (row["state"], row["result"]) == ("warEnded", "win")
    assert attackers == ["#A1", "#A2"]
    assert world.bot.events == [] and world.posts == []


async def test_untracked_round_the_game_no_longer_serves_is_closed_as_it_is(world):
    await store_round_one(world)
    await world.db.remove_guild_clan(1, CLAN)
    world.api.rounds = []  # its war tag no longer answers
    await world.col._poll_wars()
    row, attackers = await round_one(world)
    assert (row["state"], row["result"], attackers) == ("warEnded", None, ["#A1"])


async def test_untracked_round_waits_out_an_api_error(world):
    await store_round_one(world)
    await world.db.remove_guild_clan(1, CLAN)
    world.api.failing = {"#W1"}
    await world.col._poll_wars()
    assert (await round_one(world))[0]["state"] == "inWar"  # tried again next cycle
    world.api.failing = set()
    await world.col._poll_wars()
    row, attackers = await round_one(world)
    assert (row["state"], row["result"], attackers) == ("warEnded", "win", ["#A1", "#A2"])


async def test_rounds_closed_without_their_end_are_read_again_once_a_run(world):
    """Rounds already closed with only the attacks seen by then (their result unknown) are read
    again by war tag, once a run: one the game still serves gets its real attacks and result,
    quietly; one it no longer serves stays as it is."""
    await store_round_one(world)
    await world.db.remove_guild_clan(1, CLAN)
    await world.db.execute("UPDATE wars SET state = 'warEnded', result = NULL WHERE war_tag = '#W1'")
    await world.db.execute(
        "INSERT INTO wars (clan_tag, preparation_start, opponent_tag, war_type, war_tag, state, "
        "end_time) VALUES (?, ?, '#O9', 'cwl', '#W9', 'warEnded', ?)",
        (CLAN, (world.now - timedelta(days=40)).isoformat(), (world.now - timedelta(days=38)).isoformat()),
    )
    world.bot.events.clear()
    before = Counter(world.api.calls)
    for _ in range(2):
        await world.col._poll_wars()
    await world.bot.settle()
    row, attackers = await round_one(world)
    assert (row["result"], attackers) == ("win", ["#A1", "#A2"])
    gone = await world.db.fetchone("SELECT state, result FROM wars WHERE war_tag = '#W9'")
    assert (gone["state"], gone["result"]) == ("warEnded", None)
    tries = world.api.calls - before
    assert (tries["#W1"], tries["#W9"]) == (1, 1)
    assert world.bot.events == [] and world.posts == []


async def test_round_closed_without_its_end_is_tried_again_after_an_api_error(world):
    await store_round_one(world)
    await world.db.remove_guild_clan(1, CLAN)
    await world.db.execute("UPDATE wars SET state = 'warEnded', result = NULL WHERE war_tag = '#W1'")
    world.api.failing = {"#W1"}
    await world.col._poll_wars()
    world.api.failing = set()
    await world.col._poll_wars()
    assert (await round_one(world))[1] == ["#A1", "#A2"]


async def test_a_round_that_fails_to_store_does_not_stop_the_war_cycle(world, monkeypatch, caplog):
    await store_round_one(world)
    await world.db.remove_guild_clan(1, CLAN)
    real = world.col._store_war

    async def broken(clan_tag, war, now, group=None, *, quiet=False):
        if quiet:
            raise ValueError("odd data after a game update")
        return await real(clan_tag, war, now, group)

    monkeypatch.setattr(world.col, "_store_war", broken)
    done = []
    monkeypatch.setattr(world.col, "_cycle_done", lambda name, now: done.append(name))
    await world.col._poll_wars()  # doesn't raise
    row, attackers = await round_one(world)
    assert (row["state"], row["result"], attackers) == ("warEnded", None, ["#A1"])  # closed as it is
    assert done == ["wars"] and "Couldn't read CWL round #W1 again" in caplog.text
    await world.col._poll_wars()
    assert world.api.calls["#W1"] == 2  # the poll that stored it, and the one failed read


async def test_a_round_closed_blind_this_cycle_is_not_read_twice(world):
    await store_round_one(world)
    await world.db.remove_guild_clan(1, CLAN)
    world.api.rounds = []  # its war tag no longer answers
    before = world.api.calls["#W1"]
    await world.col._poll_wars()
    await world.col._poll_wars()
    assert world.api.calls["#W1"] - before == 1


async def test_only_recent_rounds_are_read_again_and_an_api_error_waits(world):
    await store_round_one(world)
    await world.db.remove_guild_clan(1, CLAN)
    await world.db.execute("UPDATE wars SET state = 'warEnded', result = NULL WHERE war_tag = '#W1'")
    for tag, days in (("#W8", 20), ("#W9", 70)):  # one recent, one from long ago
        await world.db.execute(
            "INSERT INTO wars (clan_tag, preparation_start, opponent_tag, war_type, war_tag, state, "
            "end_time) VALUES (?, ?, '#O9', 'cwl', ?, 'warEnded', ?)",
            (
                CLAN,
                (world.now - timedelta(days=days + 2)).isoformat(),
                tag,
                (world.now - timedelta(days=days)).isoformat(),
            ),
        )
    world.api.failing = {"#W1"}
    before = Counter(world.api.calls)
    await world.col._poll_wars()
    assert (world.api.calls - before)["#W8"] == 0  # after an API error the rest wait
    world.api.failing = set()
    await world.col._poll_wars()
    tries = world.api.calls - before
    assert (tries["#W1"], tries["#W8"], tries["#W9"]) == (2, 1, 0)
