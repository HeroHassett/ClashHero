"""Fixes from the display and safety review of the war, CWL, capital, Clan Games, live, board,
summary, export, base and flag commands."""

import csv
import io
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import discord
import pytest

from clashhero.cogs import _live_embeds as L
from clashhero.cogs import _war_embeds as W
from clashhero.utils.fmt import ts
from clashhero.utils.resolve import ResolveError, clans_autocomplete
from clashhero.utils.seasons import clan_games_by_id

# ------------------------------------------------------------------ fakes


class Reply:
    """Stands in for both interaction.response and interaction.followup."""

    def __init__(self):
        self.sent = []
        self.done = False

    def is_done(self):
        return self.done

    async def defer(self, **kwargs):
        self.done = True

    async def send_message(self, *args, **kwargs):
        self.done = True
        self.sent.append(kwargs)

    async def send(self, *args, **kwargs):
        self.sent.append(kwargs)

    async def edit_message(self, **kwargs):
        self.sent.append(kwargs)


class Message:
    def __init__(self, channel, mid):
        self.channel, self.id = channel, mid

    async def edit(self, **kwargs):
        if self.id in self.channel.deleted:
            raise discord.NotFound(NS(status=404, reason="Not Found"), "Unknown Message")
        self.channel.edits.append((self.id, kwargs))

    async def delete(self):
        self.channel.deleted.add(self.id)

    async def add_reaction(self, emoji):
        pass


class Channel:
    def __init__(self, cid, *, member_can_send=True):
        self.id, self.mention = cid, f"<#{cid}>"
        self.sent, self.edits, self.deleted = [], [], set()
        self.member_can_send = member_can_send

    async def send(self, **kwargs):
        self.sent.append(kwargs)
        return Message(self, self.id * 100 + len(self.sent))

    def get_partial_message(self, mid):
        return Message(self, mid)

    def permissions_for(self, who):
        if isinstance(who, discord.Member) and not self.member_can_send:
            return discord.Permissions(view_channel=True)
        return discord.Permissions.all()


def interaction(db, channels=(), *, channel=None, guild_id=1, user=None):
    by_id = {c.id: c for c in channels}
    bot = NS(db=db, coc=None, get_channel=by_id.get)
    reply = Reply()
    inter = NS(
        client=bot,
        guild_id=guild_id,
        guild=NS(me=NS(id=999), name="Guild"),
        channel=channel,
        channel_id=channel.id if channel else None,
        user=user or NS(id=1),
        permissions=discord.Permissions.all(),
        app_permissions=discord.Permissions.all(),
        response=reply,
        followup=reply,
    )
    return inter, bot, reply


async def manager(monkeypatch):
    from clashhero.utils import checks

    async def yes(interaction, scope="bot"):
        return True

    monkeypatch.setattr(checks, "has_permission", yes)


# ------------------------------------------------------------------ S12 /live


async def _live_setup(db):
    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES ('#C', 'Main', 'x')")
    await db.add_guild_clan(1, "#C")


async def test_live_rerun_edits_the_same_message_or_removes_the_old_one(db):
    from clashhero.cogs.live import Live

    await _live_setup(db)
    here, there = Channel(10), Channel(20)
    inter, bot, reply = interaction(db, [here, there], channel=here)
    live = Live(bot)
    await live._create(inter, "last_seen", None, None)
    assert len(here.sent) == 1
    first = await db.live_message(1, "last_seen", "#C")
    await live._create(inter, "last_seen", None, None)  # again, same channel: edit in place
    assert len(here.sent) == 1 and here.edits[-1][0] == first["message_id"]
    assert "updated" in reply.sent[-1]["embed"].description
    await live._create(inter, "last_seen", None, there)  # moved: the old message goes
    assert first["message_id"] in here.deleted and len(there.sent) == 1


async def test_live_remove_deletes_the_message_and_says_when_nothing_was_running(db):
    from clashhero.cogs.live import KIND_CHOICES, Live

    await _live_setup(db)
    here = Channel(10)
    inter, bot, reply = interaction(db, [here], channel=here)
    live = Live(bot)
    kind = next(c for c in KIND_CHOICES if c.value == "clan_games")
    with pytest.raises(ResolveError, match="no live"):
        await Live.live_remove.callback(live, inter, kind, None)
    await live._create(inter, "clan_games", None, None)
    mid = (await db.live_message(1, "clan_games", "#C"))["message_id"]
    await Live.live_remove.callback(live, inter, kind, None)
    assert mid in here.deleted and await db.live_message(1, "clan_games", "#C") is None


async def test_live_list_pages_instead_of_cutting(db):
    from clashhero.cogs.live import Live

    for i in range(120):
        await db.upsert_live_message(1, "war_embed", f"#CLAN{i:03d}", 123456789012345678, None)
    inter, bot, reply = interaction(db)
    await Live.live_list.callback(Live(bot), inter)
    embeds = [e for msg in reply.sent for e in msg["embeds"]]
    assert len(embeds) > 1 and all(len(e.description) <= 4096 for e in embeds)
    assert sum(e.description.count("\n") + 1 for e in embeds) == 120  # every row, none cut
    assert all(msg["ephemeral"] for msg in reply.sent)


async def test_live_clan_games_cap_clears_when_run_again_without_one(db, monkeypatch):
    import json

    from clashhero.cogs.live import Live, board_cap
    from clashhero.utils import seasons

    # While Clan Games run: between two, a cap is for the next ones, which aren't shown yet.
    for module in (seasons, L):
        monkeypatch.setattr(module, "utcnow", lambda: datetime(2026, 12, 24, tzinfo=UTC))
    await _live_setup(db)
    await db.execute("UPDATE guild_clans SET added_at = '2026-12-01 12:00:00'")  # before they began
    here = Channel(10)
    inter, bot, _ = interaction(db, [here], channel=here)
    live = Live(bot)
    await Live.live_games.callback(live, inter, None, None, 12000)
    assert "Up to **12,000** points" in here.sent[-1]["embeds"][0].description
    await Live.live_games.callback(live, inter, None, None, None)  # again, without a cap
    options = json.loads((await db.live_message(1, "clan_games", "#C"))["options"])
    assert options["cap"] is None
    assert "Up to **10,000** points" in here.edits[-1][1]["embeds"][0].description
    # A cap holds for the Clan Games it was given for only; a board stored without one keeps it.
    now = seasons.clan_games().id
    assert board_cap({"cap": 12000, "games_id": now}, now) == 12000
    assert board_cap({"cap": 12000, "games_id": "2020-01"}, now) is None
    assert board_cap({"cap": 12000}, now) == 12000 and board_cap(None, now) is None


CAP_NOTE = [
    f"The cap is for the next Clan Games, which start {ts(datetime(2027, 1, 22, 8, tzinfo=UTC), 'D')}."
]


@pytest.mark.parametrize(
    ("now", "cap", "note"),
    [
        (datetime(2027, 1, 2, tzinfo=UTC), 12000, CAP_NOTE),  # December's result is still up
        (datetime(2027, 1, 2, tzinfo=UTC), None, []),
        (datetime(2026, 12, 24, tzinfo=UTC), 12000, []),
    ],
)
async def test_a_cap_given_between_two_clan_games_says_when_it_counts(db, monkeypatch, now, cap, note):
    from clashhero.cogs.live import Live
    from clashhero.utils import seasons

    monkeypatch.setattr(seasons, "utcnow", lambda: now)
    await _live_setup(db)
    here = Channel(10)
    inter, bot, reply = interaction(db, [here], channel=here)
    await Live.live_games.callback(Live(bot), inter, None, None, cap)
    assert reply.sent[-1]["embed"].description.split("\n")[1:] == note


async def test_live_clan_games_uses_the_raised_cap():
    rows = [
        {"player_tag": "#A", "name": "A", "points": 12000},
        {"player_tag": "#B", "name": "B", "points": 4500},
    ]
    e = L.clan_games_embed("Clan", rows, clan_games_by_id("2026-12"), cap=12000)
    assert "**16,500** clan points" in e.description and "Up to **12,000** points" in e.description
    # Without a cap given it's the usual 10,000, whatever someone's stored total says.
    usual = L.clan_games_embed("Clan", rows, clan_games_by_id("2026-12"))
    assert "**14,500** clan points" in usual.description and "Up to **10,000** points" in usual.description
    assert L.games_cap(12000) == 12000 and L.games_cap() == 10000 and L.games_total(rows, 4000) == 8000


def test_the_check_mark_is_for_the_personal_goal_whatever_the_cap():
    rows = [
        {"player_tag": "#A", "name": "A", "points": 4000},
        {"player_tag": "#B", "name": "B", "points": 3900},
    ]
    for cap in (None, 12000):
        e = L.clan_games_embed("Clan", rows, clan_games_by_id("2026-12"), cap=cap)
        assert "A ✅" in e.description and "B ✅" not in e.description


# ------------------------------------------------------------------ S11, S13, S5 /bases


def attachment(name="ring.png", data=b"\x89PNG fake", content_type="image/png"):
    async def read():
        return data

    return NS(filename=name, content_type=content_type, size=len(data), read=read, url="https://cdn/expires")


async def test_base_screenshot_is_stored_and_attached_again(db, monkeypatch):
    from clashhero.cogs.bases import Bases

    await manager(monkeypatch)
    here = Channel(10)
    inter, bot, reply = interaction(db, [here], channel=here)
    cog = Bases(bot)
    await Bases.add.callback(cog, inter, "Ring", 17, None, None, attachment(), None)
    row = await db.fetchone("SELECT * FROM war_bases WHERE name = 'Ring'")
    assert row["image_url"] is None  # the expiring link isn't kept
    inter, bot, reply = interaction(db, [here], channel=here)
    await Bases.post.callback(Bases(bot), inter, "Ring", None)
    [post] = here.sent
    assert post["embed"].image.url == "attachment://base.png"
    assert post["file"].filename == "base.png" and post["file"].fp.read() == b"\x89PNG fake"
    await Bases.delete.callback(cog, inter, "Ring")
    [yes] = [b for b in reply.sent[-1]["view"].children if b.label == "Delete"]
    await yes.callback(inter)
    assert await db.fetchone("SELECT * FROM base_images") is None


async def test_base_add_and_edit_answer_before_downloading_the_screenshot(db, monkeypatch):
    from clashhero.cogs.bases import Bases

    await manager(monkeypatch)
    inter, bot, reply = interaction(db)
    order = []
    defer = reply.defer

    async def deferred(**kwargs):
        order.append(("defer", kwargs))
        await defer(**kwargs)

    async def read():
        order.append(("download", None))
        return b"\x89PNG fake"

    reply.defer = deferred
    shot = NS(filename="ring.png", content_type="image/png", size=9, read=read)
    await Bases.add.callback(Bases(bot), inter, "Ring", 17, None, None, shot, None)
    await Bases.edit.callback(Bases(bot), inter, "Ring", None, None, None, None, shot, None)
    private = ("defer", {"ephemeral": True})
    assert order == [private, ("download", None), private, ("download", None)]
    assert [m["ephemeral"] for m in reply.sent] == [True, True]  # both answered as follow-ups
    assert "Added base" in reply.sent[0]["embed"].description


async def test_base_image_must_be_an_image(db, monkeypatch):
    from clashhero.cogs.bases import Bases

    await manager(monkeypatch)
    inter, bot, _ = interaction(db)
    bad = attachment("notes.txt", b"hi", "text/plain")
    with pytest.raises(ResolveError, match="PNG"):
        await Bases.add.callback(Bases(bot), inter, "Ring", 17, None, None, bad, None)
    assert await db.fetchone("SELECT * FROM war_bases") is None


async def test_base_post_checks_the_caller_can_post_there(db):
    from clashhero.cogs.bases import Bases
    from clashhero.repos import bases as repo

    await repo.add_base(db, 1, "Ring", 17, added_by=9)
    locked = Channel(30, member_can_send=False)
    fake_member = type("FakeMember", (discord.Member,), {})
    member = fake_member.__new__(fake_member)  # only its type matters to the permission check
    inter, bot, _ = interaction(db, [locked], user=member)
    with pytest.raises(ResolveError, match="can't send messages"):
        await Bases.post.callback(Bases(bot), inter, "Ring", locked)
    assert locked.sent == []


async def test_bases_list_pages_and_labels_the_season(db):
    from clashhero.cogs.bases import Bases
    from clashhero.repos import bases as repo

    for i in range(150):
        link = f"https://link.clashofclans.com/en?action=OpenLayout&id={i}"
        await repo.add_base(db, 1, f"Base_{i:03d} " + "x" * 30, 17, added_by=9, link=link)
    inter, bot, reply = interaction(db)
    await Bases.list_.callback(Bases(bot), inter, None, None, False)
    embeds = [e for msg in reply.sent for e in msg["embeds"]]
    assert len(embeds) > 1 and sum(e.description.count("\n") + 1 for e in embeds) == 150
    assert "CWL 20" not in embeds[0].title and embeds[0].title.startswith("War bases · CWL ")
    assert "Base\\_000" in embeds[0].description  # names are escaped
    assert sum(e.description.count("[Copy base](https://") for e in embeds) == 150


# ------------------------------------------------------------------ S15, S16 /export


def parse(data: bytes) -> list[list[str]]:
    return list(csv.reader(io.StringIO(data.decode("utf-8-sig"))))


def test_csv_cells_cannot_run_as_formulas():
    from clashhero.utils.csv_file import to_csv

    rows = [['=HYPERLINK("http://x")', "+1", "-cmd", "@SUM(A1)", "\tx", "Ann", -5, None]]
    assert parse(to_csv(list("abcdefgh"), rows))[1] == [
        '\'=HYPERLINK("http://x")',
        "'+1",
        "'-cmd",
        "'@SUM(A1)",
        "'\tx",
        "Ann",
        "-5",  # a number stays a number
        "",
    ]


async def test_a_raid_weekend_is_in_the_export_of_the_season_it_starts_in(db):
    from clashhero.cogs.export import export_capital
    from clashhero.utils.seasons import Window

    last = Window("2026-10-05", datetime(2026, 10, 5, 5, tzinfo=UTC), datetime(2026, 11, 2, 5, tzinfo=UTC))
    await db.executemany(
        "INSERT INTO raid_members (clan_tag, start_time, player_tag, name, attacks, attack_limit, loot) "
        "VALUES ('#C', ?, '#A', 'Ann', 6, 6, 1)",
        [("2026-10-02T07:00:00+00:00",), ("2026-10-30T07:00:00+00:00",), ("2026-11-06T07:00:00+00:00",)],
    )
    # The weekend of October 30 ends on Monday at 07:00, two hours after the season.
    _, data = await export_capital(db, ["#C"], last)
    assert [r[1][:10] for r in parse(data)[1:]] == ["2026-10-30"]
    current = Window("2026-11-02", last.end, last.end + timedelta(days=28))
    _, data = await export_capital(db, ["#C"], current)
    assert [r[1][:10] for r in parse(data)[1:]] == ["2026-11-06"]


def test_clan_games_export_picks_the_latest_or_previous_games():
    from clashhero.cogs.export import games_window

    assert games_window("current", datetime(2026, 11, 30, tzinfo=UTC)).id == "2026-11"
    assert games_window("previous", datetime(2026, 11, 30, tzinfo=UTC)).id == "2026-10"
    assert games_window("current", datetime(2026, 12, 3, tzinfo=UTC)).id == "2026-11"  # December's not begun
    assert games_window("previous", datetime(2027, 1, 5, tzinfo=UTC)).id == "2026-11"


def test_exports_offer_a_season_only_where_it_matters():
    from clashhero.cogs.export import Exports

    params = {c.name: {p.name for p in c.parameters} for c in Exports.export.commands}
    assert "season" not in params["members"] and "season" not in params["users"]
    assert "games" in params["clangames"] and "season" in params["capital"]


# ------------------------------------------------------------------ S8 multi-clan options


def _clans_params():
    from clashhero.cogs.autoboards import Autoboards
    from clashhero.cogs.export import Exports
    from clashhero.cogs.flags import Flags
    from clashhero.cogs.summary import Summary
    from clashhero.cogs.war import War

    for group in (War.stats, Summary.summary, Exports.export, Autoboards.autoboard, Flags.flag):
        for cmd in group.commands:
            if "clans" in cmd._params:
                yield f"{group.name} {cmd.name}", cmd._params["clans"]


def test_every_multi_clan_option_completes_clan_names():
    found = dict(_clans_params())
    assert len(found) == 2 + 10 + 9 + 1 + 2
    assert {name for name, p in found.items() if p.autocomplete is not clans_autocomplete} == set()


# ------------------------------------------------------------------ S9, S10, S16 text


def test_war_embeds_built_without_make_embed_show_the_maintenance_notice():
    e = discord.Embed(title="War vs Them").set_author(name="Us", icon_url="https://badge/us.png")
    e.set_footer(text="Updated")
    W.with_notice(e, "🛠️ Clash of Clans API maintenance")
    assert e.author.name.startswith("🛠️") and e.footer.text == "Us · Updated"
    assert e.footer.icon_url == "https://badge/us.png"
    assert W.with_notice(discord.Embed(), None).author.name is None


def test_unknown_values_show_a_dash():
    from clashhero.cogs.summary import war_block

    lines = war_block("Main", {"state": "inWar", "war_type": "random", "end_time": None})
    assert lines[0] == "**Main**" and lines[1].endswith("War") and "?" not in "".join(lines)
    e = L.war_embed({"state": "inWar", "team_size": 5}, "Main", [], [], {})
    assert e.title == "War" and "?" not in e.title
    assert W.escape(None) == "—" and W.th_text(None) == "—"


def test_board_body_is_cut_outside_code_blocks():
    from clashhero.cogs.autoboards import fit_body

    text = "head\n```\n" + "\n".join(f"{i:>4}  row" for i in range(1000)) + "\n```"
    cut = fit_body(text)
    assert len(cut) <= 4096 and cut.count("```") == 2 and cut.endswith("…")


async def test_autoboard_list_pages(db):
    from clashhero.cogs.autoboards import Autoboards
    from clashhero.repos import autoboards as repo

    for _ in range(25):
        await repo.create_board(
            db,
            1,
            "donations",
            [f"#C{i}" for i in range(12)],
            100,
            repo.Schedule("daily", 18, 0),
            9,
            datetime.now(UTC),
        )
    inter, bot, reply = interaction(db)
    await Autoboards.list_.callback(Autoboards(bot), inter)
    embeds = [e for msg in reply.sent for e in msg["embeds"]]
    assert all(len(e.description) <= 4096 for e in embeds)
    assert sum(e.description.count(" **Donations**\n") for e in embeds) == 25
    assert all(e.description.startswith("`#") for e in embeds)  # no board is cut in two


def test_stats_footer_says_when_players_were_left_out():
    assert W.stats_footer(None, "last 30 days", 4, None, 57).endswith("top 40 of 57 players")
    assert "top" not in W.stats_footer(None, "last 30 days", 4, None, 40)
