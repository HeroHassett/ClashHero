import sqlite3
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import discord
import pytest

from clashhero.cogs import flags as cog
from clashhero.db import Database
from clashhero.events import MemberJoined
from clashhero.repos import flags as repo
from clashhero.utils.fmt import player_link, ts

NOW = datetime(2026, 11, 7, tzinfo=UTC)


async def test_create_list_expire_delete(db):
    f1 = await repo.create_flag(db, 1, "#P1", "ban", "cheating", 9, NOW)
    await repo.create_flag(db, 1, "#P2", "strike", None, 9, NOW, expiry_days=1)
    await repo.create_flag(db, 2, "#P1", "strike", None, 9, NOW)
    assert len(await repo.list_flags(db, 1, NOW)) == 2
    later = NOW + timedelta(days=2)
    assert [r["player_tag"] for r in await repo.list_flags(db, 1, later)] == ["#P1"]
    assert len(await repo.list_flags(db, 1, later, include_expired=True)) == 2
    assert [r["flag_type"] for r in await repo.list_flags(db, 1, NOW, flag_type="strike")] == ["strike"]
    assert len(await repo.active_flags(db, 1, "#P1", NOW)) == 1
    assert await repo.get_flag(db, 2, f1) is None  # other guild's id space
    assert not await repo.delete_flag(db, 2, f1)
    assert await repo.delete_flag(db, 1, f1)
    assert await repo.active_flags(db, 1, "#P1", NOW) == []


async def test_list_by_clan(db):
    await db.execute(
        "INSERT INTO players (player_tag, name, clan_tag, updated_at) VALUES ('#P1','A','#C','x')"
    )
    await repo.create_flag(db, 1, "#P1", "ban", None, 9, NOW)
    await repo.create_flag(db, 1, "#P2", "ban", None, 9, NOW)
    rows = await repo.list_flags(db, 1, NOW, clan_tags=["#C"])
    assert [r["player_tag"] for r in rows] == ["#P1"]
    assert await repo.list_flags(db, 1, NOW, clan_tags=[]) == []


# ------------------------------------------------------------------ weighted strikes


async def test_weight_defaults_and_validation(db):
    s = await repo.create_flag(db, 1, "#P1", "strike", None, 9, NOW, weight=4)
    d = await repo.create_flag(db, 1, "#P1", "strike", None, 9, NOW)
    b = await repo.create_flag(db, 1, "#P1", "ban", None, 9, NOW, weight=7)  # bans don't carry weight
    weights = {r["id"]: r["weight"] for r in await repo.list_flags(db, 1, NOW)}
    assert weights == {s: 4, d: 1, b: 1}
    for bad in (0, 11):
        with pytest.raises(ValueError):
            await repo.create_flag(db, 1, "#P1", "strike", None, 9, NOW, weight=bad)


async def test_list_min_strike_weight(db):
    await repo.create_flag(db, 1, "#P1", "strike", None, 9, NOW, weight=2)
    await repo.create_flag(db, 1, "#P1", "strike", None, 9, NOW, weight=3)
    await repo.create_flag(db, 1, "#P1", "ban", "x", 9, NOW)
    await repo.create_flag(db, 1, "#P2", "strike", None, 9, NOW, expiry_days=1, weight=5)
    await repo.create_flag(db, 1, "#P3", "strike", None, 9, NOW, weight=1)
    await repo.create_flag(db, 2, "#P3", "strike", None, 9, NOW, weight=10)  # other server

    def tags(rows):
        return sorted({r["player_tag"] for r in rows})

    assert tags(await repo.list_flags(db, 1, NOW, min_strike_weight=5)) == ["#P1", "#P2"]
    # P1's ban is listed too: the filter is on the player's strike total, not the flag type.
    assert len(await repo.list_flags(db, 1, NOW, min_strike_weight=5, player_tag="#P1")) == 3
    assert tags(await repo.list_flags(db, 1, NOW, min_strike_weight=6)) == []
    later = NOW + timedelta(days=2)
    assert tags(await repo.list_flags(db, 1, later, min_strike_weight=5)) == ["#P1"]
    assert tags(await repo.list_flags(db, 1, later, min_strike_weight=5, include_expired=True)) == [
        "#P1",
        "#P2",
    ]
    rows = await repo.list_flags(db, 1, NOW, min_strike_weight=2, flag_type="strike")
    assert {r["player_tag"] for r in rows} == {"#P1", "#P2"}


async def test_strike_totals(db):
    await db.execute(
        "INSERT INTO players (player_tag, name, clan_tag, updated_at) VALUES "
        "('#P1','One','#C','x'), ('#P2','Two','#C','x'), ('#P3','Three','#D','x')"
    )
    await repo.create_flag(db, 1, "#P1", "strike", None, 9, NOW, weight=2)
    await repo.create_flag(db, 1, "#P1", "strike", None, 9, NOW + timedelta(hours=1), weight=1)
    await repo.create_flag(db, 1, "#P2", "strike", None, 9, NOW, weight=6)
    await repo.create_flag(db, 1, "#P2", "ban", None, 9, NOW)
    await repo.create_flag(db, 1, "#P3", "strike", None, 9, NOW, expiry_days=1, weight=9)
    await repo.create_flag(db, 1, "#P4", "ban", None, 9, NOW)  # bans alone don't appear

    rows = await repo.strike_totals(db, 1, NOW)
    assert [(r["player_tag"], r["total"], r["strikes"]) for r in rows] == [
        ("#P3", 9, 1),
        ("#P2", 6, 1),
        ("#P1", 3, 2),
    ]
    assert [bool(r["banned"]) for r in rows] == [False, True, False]
    assert rows[2]["name"] == "One"
    later = NOW + timedelta(days=2)
    assert [r["player_tag"] for r in await repo.strike_totals(db, 1, later)] == ["#P2", "#P1"]
    assert [r["player_tag"] for r in await repo.strike_totals(db, 1, NOW, clan_tags=["#C"])] == ["#P2", "#P1"]
    assert [r["player_tag"] for r in await repo.strike_totals(db, 1, NOW, min_weight=4)] == ["#P3", "#P2"]
    assert await repo.strike_totals(db, 2, NOW) == []
    assert await repo.strike_total(db, 1, "#P1", NOW) == 3
    assert await repo.strike_total(db, 1, "#P3", later) == 0


async def test_weight_column_added_to_existing_table(tmp_path):
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE flags (id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, "
        "player_tag TEXT NOT NULL, flag_type TEXT NOT NULL, reason TEXT, created_by INTEGER NOT NULL, "
        "created_at TEXT NOT NULL, expires_at TEXT)"
    )
    con.execute(
        "INSERT INTO flags (guild_id, player_tag, flag_type, created_by, created_at) "
        "VALUES (1, '#P1', 'strike', 9, ?)",
        (NOW.isoformat(),),
    )
    con.commit()
    con.close()
    d = Database(path)
    await d.connect()
    try:
        assert await d.fetchval("SELECT weight FROM flags") == 1
        assert await repo.strike_total(d, 1, "#P1", NOW) == 1
    finally:
        await d.close()


def test_flag_line_shows_weight():
    base = {
        "id": 3,
        "flag_type": "strike",
        "weight": 3,
        "expires_at": None,
        "reason": "missed war",
        "name": "A",
        "player_tag": "#P1",
        "created_by": 9,
        "created_at": NOW.isoformat(),
    }
    head, reason, meta = cog.flag_line(base).split("\n")
    assert head == f"`#3` ⚠️ **Strike ×3** · [A]({player_link('#P1')}) `#P1`"
    assert reason == "> missed war" and meta.startswith("-# by <@9> <t:")
    assert "×" not in cog.flag_line({**base, "weight": 1})
    ban = cog.flag_line({**base, "flag_type": "ban", "weight": 1, "name": None})
    assert ban.startswith(f"`#3` ⛔ **Ban** · [#P1]({player_link('#P1')})\n")
    assert cog.flag_line(base, player=False).split("\n")[0] == "`#3` ⚠️ **Strike ×3**"
    no_reason = cog.flag_line({**base, "reason": None})
    assert "missed war" not in no_reason and len(no_reason.split("\n")) == 2


@pytest.mark.parametrize(("days", "says"), [(3, "expires"), (-3, "expired")])
def test_a_flag_expires_or_has_expired(days, says):
    until = (datetime.now(UTC) + timedelta(days=days)).isoformat()
    line = cog.flag_line({**flagged(1, "ban"), "expires_at": until})
    assert line.endswith(f" · {says} {ts(until, 'R')}")


def test_a_flag_leaves_out_who_gave_it_once_they_deleted_their_data():
    flag = {
        "id": 3,
        "flag_type": "strike",
        "weight": 1,
        "player_tag": "#P1",
        "name": "Al",
        "reason": None,
        "created_by": 0,
        "created_at": NOW.isoformat(),
        "expires_at": None,
    }
    assert cog.flag_line(flag).split("\n")[1] == f"-# {ts(NOW.isoformat(), 'd')}"


def test_flags_summary_counts_bans_and_strikes():
    rows = [{"flag_type": "ban"}, {"flag_type": "strike"}, {"flag_type": "strike"}]
    assert cog.flags_summary(rows) == "⛔ **1** ban · ⚠️ **2** strikes"
    assert cog.flags_summary([]) == "⛔ **0** bans · ⚠️ **0** strikes"


def test_a_summary_row_has_the_player_on_one_line_and_their_strikes_on_the_next():
    r = {"total": 7, "name": "A", "player_tag": "#P1", "strikes": 3, "last_strike": NOW.isoformat()}
    latest = f"latest {ts(NOW.isoformat(), 'd')}"
    assert cog.summary_line(1, {**r, "banned": 0}, width=2).split("\n") == [
        f"` 1.` ` 7` [A]({player_link('#P1')}) `#P1`",
        f"-# 3 strikes · {latest}",
    ]
    banned = cog.summary_line(12, {**r, "strikes": 1, "banned": 1})
    assert banned.startswith("`12.` `7` [A]") and banned.endswith(f"\n-# 1 strike · {latest} · ⛔ banned")


async def summary_page(db):
    """What /flag summary shows."""
    answers = []

    async def send(**kw):
        answers.extend(kw["embeds"])

    i = NS(guild_id=1, response=NS(send_message=send, is_done=lambda: False), client=NS(db=db))
    await cog.Flags.summary.callback(cog.Flags(NS(db=db)), i)
    return answers[0].description


async def test_the_summary_says_what_its_numbers_are(db):
    assert await summary_page(db) == "No active strikes."
    await repo.create_flag(db, 1, "#P1", "strike", None, 9, NOW, weight=3)
    await repo.create_flag(db, 1, "#P1", "strike", None, 9, NOW, weight=2)
    about, gap, row, _ = (await summary_page(db)).split("\n")
    assert about == "-# The number is what a player's active strikes add up to (Strike ×3 counts as 3)."
    assert gap == "" and row.startswith("` 1.` `5` ")


def test_fit_blocks_notes_what_is_left_out():
    blocks = [f"line {i:03}" for i in range(1000)]
    kept = cog.fit_blocks(blocks, 600)
    assert len("\n".join(kept)) <= 600
    assert kept[-1].startswith("-# … ") and kept[-1].endswith("Narrow it down with the filters.")
    assert int(kept[-1].split()[2]) == 1000 - (len(kept) - 1)
    assert cog.fit_blocks(["a", "b"]) == ["a", "b"]
    assert cog.fit_blocks(blocks, 600, hint="See `/flag list`.")[-1].endswith(
        "more not shown. See `/flag list`."
    )


def test_long_reasons_are_cut():
    r = {
        "id": 1,
        "flag_type": "ban",
        "weight": 1,
        "expires_at": None,
        "reason": "x" * 1000,
        "name": "A",
        "player_tag": "#P1",
        "created_by": 9,
        "created_at": NOW.isoformat(),
    }
    reason = cog.flag_line(r).split("\n")[1]
    assert len(reason) == 302 and reason.endswith("…")


def test_dm_embed():
    e = cog.dm_embed(
        guild_name="Family",
        player_name="A",
        player_tag="#P1",
        flag_type="strike",
        reason=None,
        weight=2,
        expires_at=None,
        total=5,
    )
    assert "strike" in e.title
    assert e.description.split("\n") == [
        f"Account: [A]({player_link('#P1')}) `#P1`",
        "This strike counts as **2**. Your active strikes on this account add up to **5**.",
    ]
    assert {f.name: f.value for f in e.fields} == {"Reason": "No reason given.", "Expires": "Never"}
    ban = cog.dm_embed(
        guild_name="Family",
        player_name="A",
        player_tag="#P1",
        flag_type="ban",
        reason="cheating",
        weight=1,
        expires_at=None,
    )
    assert "banned" in ban.title and "strike" not in ban.description
    assert [f.name for f in ban.fields] == ["Reason", "Expires"]


class _User:
    def __init__(self, fail: bool = False):
        self.fail = fail
        self.sent = []

    async def send(self, **kw):
        if self.fail:
            raise discord.Forbidden(NS(status=403, reason="Forbidden"), "Cannot send messages to this user")
        self.sent.append(kw)


class _DMBot:
    def __init__(self, users):
        self.users = users

    def get_user(self, uid):
        return self.users.get(uid)

    async def fetch_user(self, uid):
        raise discord.NotFound(NS(status=404, reason="Not Found"), "Unknown User")


class _Server:
    """The server a flag is given in, and who is a member of it."""

    name = "Family"

    def __init__(self, *members):
        self.members = members

    def get_member(self, uid):
        return NS(id=uid) if uid in self.members else None

    async def fetch_member(self, uid):
        raise discord.NotFound(NS(status=404, reason="Not Found"), "Unknown Member")


async def flag_with_dm(db, server, kind="ban", *, verified=False, **options):
    """/flag create with the direct message on, for an account linked to user 7. Gives user 7 and
    what the manager reads about the message."""
    await db.link_player("#P2Y", 7, verified=verified)
    player, answers = _User(), []

    async def send(**kw):
        answers.append(kw["embed"])

    async def defer(**kw):
        pass

    flags = cog.Flags(NS(db=db, get_user={7: player}.get))
    interaction = NS(
        guild=server,
        guild_id=1,
        user=NS(id=9),
        response=NS(defer=defer),
        followup=NS(send=send),
    )
    [flag_type] = [choice for choice in cog.TYPE_CHOICES if choice.value == kind]
    options = {"reason": "late to war", **options}
    await cog.Flags.create.callback(flags, interaction, flag_type, "#P2Y", dm=True, **options)
    return player, answers[-1].fields[-1].value


async def test_a_flag_is_sent_to_a_member_of_the_server(db):
    player, status = await flag_with_dm(db, _Server(7))
    assert [kw["embed"].title for kw in player.sent] == ["You were banned from Family's clans"]
    assert status == "📨 Sent to <@7>."


async def test_a_strikes_message_says_what_it_counts_and_what_the_active_ones_add_up_to(db):
    await db.execute("INSERT INTO players (player_tag, name, updated_at) VALUES ('#P2Y', 'Alice', 'x')")
    now = datetime.now(UTC)
    await repo.create_flag(db, 1, "#P2Y", "strike", None, 9, now)
    await repo.create_flag(db, 1, "#P2Y", "strike", None, 9, now - timedelta(days=9), expiry_days=2, weight=5)
    await repo.create_flag(db, 2, "#P2Y", "strike", None, 9, now, weight=5)
    player, _ = await flag_with_dm(db, _Server(7), "strike", weight=2, expiry_days=30)
    [message] = player.sent
    embed = message["embed"]
    assert embed.title == "You received a strike in Family"
    assert embed.description.split("\n") == [
        f"Account: [Alice]({player_link('#P2Y')}) `#P2Y`",
        "This strike counts as **2**. Your active strikes on this account add up to **3**.",
    ]
    reason, expires = embed.fields
    assert reason.value == "late to war" and expires.value.startswith("<t:")


async def test_a_bans_message_says_nothing_about_strikes(db):
    await repo.create_flag(db, 1, "#P2Y", "strike", None, 9, datetime.now(UTC), weight=4)
    player, _ = await flag_with_dm(db, _Server(7), "ban")
    [message] = player.sent
    assert message["embed"].description == f"Account: [#P2Y]({player_link('#P2Y')})"


@pytest.mark.parametrize("verified", [False, True])
async def test_a_flag_never_messages_someone_outside_the_server(db, verified):
    """Anyone can make a server and flag any player there: their message would reach strangers."""
    player, status = await flag_with_dm(db, _Server(), verified=verified)
    assert player.sent == []
    assert status == "The linked Discord user isn't in this server, so no DM was sent."
    assert len(await repo.list_flags(db, 1, NOW)) == 1  # the flag itself is saved


HIDDEN_LINK = "[x](https://a.example) [Appeal here](https://b.example)"
SHOWN = r"[x]\(https://a.example) [Appeal here]\(https://b.example)"


async def test_a_reason_cant_hide_a_link_in_the_message(db):
    player, _ = await flag_with_dm(db, _Server(7), reason=HIDDEN_LINK)
    assert player.sent[0]["embed"].fields[0].value == SHOWN


def test_a_reason_cant_hide_a_link_in_lists_and_alerts():
    flag = {
        "id": 1,
        "flag_type": "ban",
        "weight": 1,
        "expires_at": None,
        "reason": HIDDEN_LINK,
        "name": "A",
        "player_tag": "#P1",
        "created_by": 9,
        "created_at": NOW.isoformat(),
    }
    assert cog.flag_line(flag).split("\n")[1] == f"> {SHOWN}"


def test_a_long_reason_full_of_markdown_fits_the_message():
    e = cog.dm_embed(
        guild_name="Family",
        player_name="A",
        player_tag="#P1",
        flag_type="ban",
        reason="*" * 1000,
        weight=1,
        expires_at=None,
    )
    assert len(e.fields[0].value) == 1024 and e.fields[0].value.endswith("…")


def test_a_reason_is_as_long_as_the_message_can_show():
    reason = next(p for p in cog.Flags.create.parameters if p.name == "reason")
    assert (reason.required, reason.max_value) == (False, 1000)


async def test_dm_users_reports_failures():
    ok, closed = _User(), _User(fail=True)
    bot = _DMBot({1: ok, 2: closed})
    sent, failed = await cog.dm_users(bot, [1, 2, 3], discord.Embed(title="x"))
    assert sent == [1] and failed == [2, 3]
    assert len(ok.sent) == 1


class _Channel:
    def __init__(self):
        self.sent = []

    async def send(self, **kw):
        self.sent.append(kw)


def flagged(number, kind, *, weight=1, reason=None):
    """A flag as the database gives it."""
    return {
        "id": number,
        "flag_type": kind,
        "weight": weight,
        "reason": reason,
        "player_tag": "#P1",
        "name": "A",
        "created_by": 9,
        "created_at": NOW.isoformat(),
        "expires_at": None,
    }


def alert(*flags):
    """The post when a player with these flags joins: the lines at the top, and those of the flags."""
    embed = cog.flag_alert_embed(NS(tag="#P1", name="A", town_hall=16), "Clan", "#C", flags)
    [listed] = embed.fields
    assert listed.name == "Flags" and len(listed.value) <= 1024
    return embed.description.split("\n"), listed.value.split("\n")


BAN, STRIKE, HEAVY = flagged(1, "ban"), flagged(2, "strike"), flagged(3, "strike", weight=4)


@pytest.mark.parametrize(
    ("flags", "first"),
    [
        ([BAN], ["⛔ **Banned player joined**"]),
        ([HEAVY, STRIKE, BAN], ["⛔ **Banned player joined**", "⚠️ **2** active strikes (total **5**)"]),
        ([STRIKE, BAN], ["⛔ **Banned player joined**", "⚠️ **1** active strike"]),
        ([HEAVY, STRIKE], ["⚠️ Joined with **2** active strikes (total **5**)"]),
        ([STRIKE, STRIKE], ["⚠️ Joined with **2** active strikes"]),
        ([HEAVY], ["⚠️ Joined with **1** active strike (total **4**)"]),
    ],
)
def test_the_alert_starts_with_what_matters(flags, first):
    top, _ = alert(*flags)
    assert top == [*first, "TH **16**"]


def test_the_alert_lists_the_ban_before_newer_strikes():
    _, listed = alert(HEAVY, STRIKE, BAN)
    meta = f"-# by <@9> {ts(NOW.isoformat(), 'd')}"
    assert listed == [
        *("`#1` ⛔ **Ban**", meta, ""),
        *("`#3` ⚠️ **Strike ×4**", meta, ""),
        *("`#2` ⚠️ **Strike**", meta),
    ]


def test_many_strikes_never_push_the_ban_out_of_the_alert():
    strikes = [flagged(n, "strike", reason="Missed both attacks in the war " * 9) for n in range(40, 1, -1)]
    top, listed = alert(*strikes, flagged(1, "ban", reason="x" * 1000))
    assert top[:2] == ["⛔ **Banned player joined**", "⚠️ **39** active strikes"]
    assert listed[0] == "`#1` ⛔ **Ban**" and "`#40` ⚠️ **Strike**" in listed
    assert listed[-1].startswith("-# … ") and listed[-1].endswith(" more not shown. See `/flag list`.")


async def test_a_flagged_player_who_joins_is_posted_once(db):
    await db.add_guild_clan(1, "#C")
    await db.execute(
        "INSERT INTO clans (clan_tag, name, badge_url, updated_at) "
        "VALUES ('#C', 'Clan', 'https://b/c.png', 'x')"
    )
    await db.set_server_log(1, "flag_alert", 50)
    await repo.create_flag(db, 1, "#P1", "ban", None, 9, datetime.now(UTC))
    await repo.create_flag(db, 1, "#P1", "strike", "late", 9, datetime.now(UTC), weight=4)
    channel = _Channel()
    bot = NS(db=db, get_channel=lambda cid: channel if cid == 50 else None)
    flags = cog.Flags(bot)
    member = NS(tag="#P1", name="A", town_hall=16)
    await flags.on_clash_member_join(NS(clan_tag="#C", clan_name="Clan", member=member, member_count=10))
    assert len(channel.sent) == 1
    embed = channel.sent[0]["embed"]
    assert embed.title == "A (#P1)" and embed.url == player_link("#P1")
    assert embed.author.name == "Clan" and embed.author.icon_url == "https://b/c.png"
    assert embed.description.split("\n") == [
        "⛔ **Banned player joined**",
        "⚠️ **1** active strike (total **4**)",
        "TH **16**",
    ]
    [listed] = embed.fields
    assert listed.value.startswith("`#1` ⛔ **Ban**\n")
    assert "\n\n`#2` ⚠️ **Strike ×4**\n> late\n" in listed.value
    assert "#P1" not in listed.value  # the title already says who
    [button] = channel.sent[0]["view"].children
    assert (button.label, button.url) == ("Profile", player_link("#P1"))
    # Not flagged: no alert.
    await flags.on_clash_member_join(
        NS(clan_tag="#C", clan_name="Clan", member=NS(tag="#P2", name="B", town_hall=15), member_count=11)
    )
    assert len(channel.sent) == 1


async def test_an_expired_ban_warns_nobody(db):
    await db.add_guild_clan(1, "#C")
    await db.set_server_log(1, "flag_alert", 50)
    now = datetime.now(UTC)
    await repo.create_flag(db, 1, "#P1", "ban", None, 9, now - timedelta(days=9), expiry_days=2)
    channel = _Channel()
    flags = cog.Flags(NS(db=db, get_channel={50: channel}.get))
    joined = MemberJoined("#C", "Clan", NS(tag="#P1", name="A", town_hall=16), 9)
    await flags.on_clash_member_join(joined)
    assert channel.sent == []
    # With a strike there is an alert, and the ban isn't in it.
    await repo.create_flag(db, 1, "#P1", "strike", None, 9, now)
    await flags.on_clash_member_join(joined)
    [post] = channel.sent
    assert post["embed"].description.startswith("⚠️ Joined with **1** active strike\n")
    assert "Ban" not in post["embed"].fields[0].value
