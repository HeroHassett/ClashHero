"""Linking accounts: defaults, saved details, takeovers, /profile, /whois, and how a player is
found from what someone types."""

from types import SimpleNamespace as NS

import coc
import discord
import pytest

from clashhero.cogs import accounts as accounts_mod
from clashhero.cogs.accounts import MAX_ACCOUNTS, Accounts, account_line
from clashhero.utils.fmt import clan_link
from clashhero.utils.resolve import (
    ResolveError,
    like_pattern,
    linked_autocomplete,
    player_autocomplete,
    player_choice_label,
    resolve_player,
    tag_or_none,
)


def api_player(tag="#2PP", name="Al", town_hall=17, **extra):
    """A coc.py Player from an API payload (call it inside a test: coc.Client needs the running
    event loop)."""
    data = {"tag": tag, "name": name, "townHallLevel": town_hall, "trophies": 5000, **extra}
    return coc.Player(data=data, client=coc.Client(raw_attribute=True))


async def defaults(db, user_id):
    return [r["player_tag"] for r in await db.get_links(user_id) if r["is_default"]]


# ------------------------------------------------------------------ database


async def test_unlinking_the_default_promotes_the_oldest(db):
    for tag in ("#A1", "#A2", "#A3"):
        await db.link_player(tag, 10)
    await db.set_default_account(10, "#A3")
    await db.unlink_player("#A3")
    assert await defaults(db, 10) == ["#A1"]
    await db.unlink_player("#A2")  # not the default: nothing changes
    assert await defaults(db, 10) == ["#A1"]
    await db.unlink_player("#A1")
    assert await db.get_links(10) == []
    await db.unlink_player("#NOPE")  # not linked: no error


async def test_moving_the_default_away_promotes_the_oldest(db):
    await db.link_player("#A1", 10)
    await db.link_player("#A2", 10)
    await db.link_player("#A1", 20, verified=True)  # moved to another user
    assert await defaults(db, 10) == ["#A2"]
    assert await defaults(db, 20) == ["#A1"]


async def test_store_player_row_fills_lists_right_after_linking(db):
    await db.link_player("#A1", 10)
    assert (await db.get_links(10))[0]["name"] is None  # before: no name or Town Hall known
    await db.store_player_row(
        "#A1", {"name": "Al", "town_hall": 16, "league": "Legend League I"}, "2026-11-30"
    )
    row = (await db.get_links(10))[0]
    assert (row["name"], row["town_hall"], row["league"]) == ("Al", 16, "Legend League I")
    await db.execute("UPDATE players SET last_seen = 'seen' WHERE player_tag = '#A1'")
    await db.store_player_row("#A1", {"name": "Al2", "trophies": 5100, "bogus": 1}, "2026-12-01")
    stored = await db.get_player_row("#A1")
    assert (stored["name"], stored["town_hall"], stored["last_seen"]) == ("Al2", 16, "seen")
    with pytest.raises(ValueError):
        await db.store_player_row("#A1", {"town_hall": 3}, "x")


async def test_player_clan_seasons(db):
    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES ('#C1', 'Alpha', 'x')")
    await db.execute(
        "INSERT INTO season_stats (season_id, player_tag, clan_tag, activity) VALUES "
        "('s1', '#A', '#C1', 3), ('s1', '#A', '#C2', 9), ('s1', '#A', '', 4), ('s2', '#A', '#C1', 1)"
    )
    rows = await db.player_clan_seasons("#A")
    assert [(r["season_id"], r["clan_tag"], r["clan_name"]) for r in rows] == [
        ("s2", "#C1", "Alpha"),
        ("s1", "#C2", None),  # most active clan first
        ("s1", "#C1", "Alpha"),
    ]


# ------------------------------------------------------------------ the cog


class Response:
    def __init__(self):
        self.deferred, self.sent = None, []

    async def defer(self, **kwargs):
        self.deferred = kwargs

    async def send_message(self, **kwargs):
        self.sent.append(kwargs)

    def is_done(self):
        return self.deferred is not None or bool(self.sent)


class Guild:
    """A server with the given member ids (``get_member`` answers for them only)."""

    def __init__(self, gid=5, members=()):
        self.id = gid
        self.members = set(members)

    def get_member(self, uid):
        return NS(id=uid) if uid in self.members else None

    async def fetch_member(self, uid):
        raise discord.NotFound(NS(status=404, reason="Not Found"), "Unknown Member")


def make(db, user_id=1, players=None, *, token_ok=True, guild=None):
    players = players or {}

    async def get_player(tag):
        if tag not in players:
            raise coc.NotFound(NS(status=404, reason="nf"), {"reason": "notFound", "message": ""})
        return players[tag]

    async def verify_player_token(tag, token):
        return token_ok

    bot = NS(
        db=db,
        coc=NS(get_player=get_player, verify_player_token=verify_player_token),
        collector=None,
        dispatch=lambda *a: None,
    )
    followups = []

    async def send(**kwargs):
        followups.append(kwargs)

    user = NS(id=user_id, mention=f"<@{user_id}>", display_name="Al_x", display_avatar=NS(url="https://a"))
    interaction = NS(
        client=bot,
        user=user,
        guild=guild,
        guild_id=guild.id if guild else None,
        channel_id=None,
        namespace=NS(),
        response=Response(),
        followup=NS(send=send),
    )
    return Accounts(bot), interaction, followups


async def test_link_refuses_someone_elses_account(db):
    await db.link_player("#2PP", 99)  # not verified
    cog, interaction, _ = make(db, 1, {"#2PP": api_player()})
    with pytest.raises(ResolveError) as e:
        await cog.link_create.callback(cog, interaction, "#2PP")
    assert "<@99>" in str(e.value) and "/verify" in str(e.value)
    assert "Links Manager can move it only in a server" in str(
        e.value
    )  # no promise a manager can always help
    assert (await db.get_link("#2PP"))["discord_user_id"] == 99


def as_links_manager(monkeypatch):
    async def manager(interaction, scope="bot"):
        return True

    async def allowed(interaction, scope="bot"):
        return None

    monkeypatch.setattr(accounts_mod, "has_permission", manager)
    monkeypatch.setattr(accounts_mod, "require", allowed)


async def test_links_manager_may_move_an_account_of_their_server(db, monkeypatch):
    as_links_manager(monkeypatch)
    await db.link_player("#2PP", 99)
    # the owner is a member of this server
    cog, interaction, sent = make(db, 1, {"#2PP": api_player()}, guild=Guild(members=[1, 99]))
    await cog.link_create.callback(cog, interaction, "#2PP")
    assert (await db.get_link("#2PP"))["discord_user_id"] == 1
    assert "(moved from <@99>)" in sent[0]["embed"].description


async def test_links_manager_cant_take_accounts_from_other_servers(db, monkeypatch):
    """Links are shared by every server: a throwaway server's manager can't move or unlink
    anyone's account."""
    as_links_manager(monkeypatch)
    await db.add_guild_clan(5, "#MINE")
    await db.link_player("#2PP", 99)
    elsewhere = api_player(clan={"tag": "#THEIRS", "name": "Clan", "badgeUrls": {}})
    cog, interaction, sent = make(db, 1, {"#2PP": elsewhere}, guild=Guild(members=[1]))
    with pytest.raises(ResolveError, match="can't be moved from here"):
        await cog.link_create.callback(cog, interaction, "#2PP")
    with pytest.raises(ResolveError, match="can't be unlinked from here"):
        await cog.link_delete.callback(cog, interaction, "#2PP")
    assert (await db.get_link("#2PP"))["discord_user_id"] == 99
    # having the account's clan doesn't count: anyone can make a server and add any clan to it
    await db.store_player_row("#2PP", {"name": "Al", "clan_tag": "#MINE"}, "x")
    in_my_clan = api_player(clan={"tag": "#MINE", "name": "Clan", "badgeUrls": {}})
    cog, interaction, _ = make(db, 1, {"#2PP": in_my_clan}, guild=Guild(members=[1]))
    with pytest.raises(ResolveError, match="can't be moved from here"):
        await cog.link_create.callback(cog, interaction, "#2PP")
    with pytest.raises(ResolveError, match="can't be unlinked from here"):
        await cog.link_delete.callback(cog, interaction, "#2PP")
    assert interaction.response.deferred == {"ephemeral": True}
    assert (await db.get_link("#2PP"))["discord_user_id"] == 99


def person(uid):
    return NS(id=uid, mention=f"<@{uid}>")


async def test_links_manager_links_an_account_for_a_member(db, monkeypatch):
    as_links_manager(monkeypatch)
    cog, interaction, sent = make(db, 1, {"#2PP": api_player()}, guild=Guild(members=[1, 20]))
    await cog.link_create.callback(cog, interaction, "#2PP", user=person(20))
    assert (await db.get_link("#2PP"))["discord_user_id"] == 20
    assert "to <@20>." in sent[0]["embed"].description


async def test_links_manager_cant_link_accounts_for_someone_outside_the_server(db, monkeypatch):
    """Links count in every server, so a stranger's list isn't theirs to fill."""
    as_links_manager(monkeypatch)
    cog, interaction, _ = make(db, 1, {"#2PP": api_player()}, guild=Guild(members=[1]))
    with pytest.raises(ResolveError) as e:
        await cog.link_create.callback(cog, interaction, "#2PP", user=person(20))
    assert str(e.value) == "<@20> isn't in this server. They can use `/link create` themselves."
    assert await db.get_link("#2PP") is None


async def test_verified_links_move_only_through_verify(db, monkeypatch):
    as_links_manager(monkeypatch)
    await db.link_player("#2PP", 99, verified=True)
    cog, interaction, _ = make(db, 1, {"#2PP": api_player()}, guild=Guild(members=[1, 99]))
    with pytest.raises(ResolveError, match="verified. Only `/verify` can move it"):
        await cog.link_create.callback(cog, interaction, "#2PP")
    assert (await db.get_link("#2PP"))["discord_user_id"] == 99
    await cog.verify.callback(cog, interaction, "#2PP", "token")  # proof of ownership moves it
    link = await db.get_link("#2PP")
    assert (link["discord_user_id"], link["verified"]) == (1, 1)
    # removing someone else's verified link still works for a manager of their server
    cog, interaction, _ = make(db, 2, {}, guild=Guild(members=[1, 2]))
    await cog.link_delete.callback(cog, interaction, "#2PP")
    assert await db.get_link("#2PP") is None


async def test_unlinking_your_own_account_answers_at_once(db):
    await db.link_player("#2PP", 1)
    cog, interaction, _ = make(db, 1)
    await cog.link_delete.callback(cog, interaction, "#2PP")
    assert interaction.response.deferred is None
    assert interaction.response.sent[0]["embed"].description.startswith("✅ Unlinked `#2PP` from <@1>")


async def test_link_saves_the_players_details(db):
    cog, interaction, sent = make(db, 1, {"#2PP": api_player(name="Al_ex", town_hall=16)})
    await cog.link_create.callback(cog, interaction, "#2PP")
    row = (await db.get_links(1))[0]
    assert (row["name"], row["town_hall"], row["trophies"]) == ("Al_ex", 16, 5000)
    assert account_line(row, {}).startswith("⭐ TH16 **[Al\\_ex](")  # no "TH? [?]"


async def test_verify_respects_the_account_limit(db):
    for i in range(MAX_ACCOUNTS):
        await db.link_player(f"#{'PYLQGRJCUV'[i % 10]}{'PYLQ'[i // 10]}Q", 1)
    cog, interaction, _ = make(db, 1, {"#2PP": api_player()})
    with pytest.raises(ResolveError, match="at most 25"):
        await cog.verify.callback(cog, interaction, "#2PP", "token")
    assert await db.get_link("#2PP") is None
    cog, interaction, sent = make(db, 2, {"#2PP": api_player()})
    await cog.verify.callback(cog, interaction, "#2PP", "token")
    assert (await db.get_link("#2PP"))["verified"] == 1


@pytest.mark.parametrize("count", [0, 1, 3, 25, 30])
async def test_profile_shows_every_account(db, count):
    for i in range(count):
        tag = f"#{'PYLQGRJCUV'[i % 10]}{'PYLQ'[i // 10]}Q"
        await db.link_player(tag, 1)
        await db.store_player_row(
            tag, {"name": f"海神_{i}👑", "town_hall": 1 + i % 19, "trophies": 5000, "clan_tag": "#CC"}, "x"
        )
    cog, interaction, followups = make(db, 1)
    await cog.profile.callback(cog, interaction)
    messages = [s["embeds"] for s in interaction.response.sent] + [f["embeds"] for f in followups]
    embeds = [e for m in messages for e in m]
    text = "\n".join(e.description for e in embeds)
    assert text.count("\n") + 1 == max(count, 1)  # every account, none cut
    for m in messages:
        assert len(m) <= 10 and sum(len(e) for e in m) <= 6000
    assert all(len(e.description) <= 4096 for e in embeds)
    assert embeds[0].title.startswith("Al\\_x's accounts") and embeds[0].thumbnail.url == "https://a"
    assert embeds[-1].footer.text.endswith(f"{count} account{'' if count == 1 else 's'}")
    if count == 0:
        assert "No linked accounts" in text


def test_account_line_links_an_untracked_clan():
    row = {"player_tag": "#A", "name": "Al", "town_hall": 16, "trophies": 1, "clan_tag": "#2Y8"}
    line = account_line({**row, "is_default": 0, "verified": 0}, {})
    assert line.endswith(f"· [#2Y8]({clan_link('#2Y8')})")  # not an escaped "\#2Y8"
    assert account_line({**row, "is_default": 0, "verified": 0}, {"#2Y8": "Al_pha"}).endswith("· Al\\_pha")


async def test_whois_reads_untracked_players_from_the_api(db):
    p = api_player("#2PP", "Fresh", 15, clan={"tag": "#2QQ", "name": "Clan", "badgeUrls": {}}, role="admin")
    cog, interaction, sent = make(db, 1, {"#2PP": p})
    await cog.whois.callback(cog, interaction, "#2PP")
    embed = sent[0]["embed"]
    assert embed.title == "Fresh (#2PP)" and embed.description is None
    fields = {f.name: f.value for f in embed.fields}
    assert (
        fields["Linked to"] == "Nobody" and fields["Town Hall"] == "TH **15**" and fields["Role"] == "Elder"
    )
    assert embed.author.name == "Clan (#2QQ)"


async def test_whois_falls_back_to_saved_data(db):
    await db.link_player("#2PP", 7)
    await db.store_player_row("#2PP", {"name": "Saved", "town_hall": 14}, "2026-11-01T00:00:00+00:00")
    cog, interaction, sent = make(db, 1, {})  # the API doesn't answer for this tag
    await cog.whois.callback(cog, interaction, "#2PP")
    embed = sent[0]["embed"]
    assert embed.title == "Saved (#2PP)"
    assert embed.description.startswith("-# Saved data from <t:1793491200:R>")
    cog, interaction, _ = make(db, 1, {})
    with pytest.raises(coc.NotFound):  # nothing saved and not in the game: the usual error
        await cog.whois.callback(cog, interaction, "#9YY")


# ------------------------------------------------------------------ finding a player


def inter(db, user_id=1, guild_id=5, chosen=None):
    return NS(
        client=NS(db=db),
        user=NS(id=user_id, mention=f"<@{user_id}>"),
        guild_id=guild_id,
        namespace=NS(user=chosen),
    )


async def seed(db):
    await db.add_guild_clan(5, "#CC")
    await db.link_player("#PPY", 1)
    await db.link_player("#QQY", 2)
    await db.link_player("#CCL", 2)
    rows = [
        ("#PPY", "Mine", 16, "#CC"),
        ("#QQY", "Bob_main", 17, "#CC"),
        ("#CCL", "Bob alt", 9, None),
        ("#GGR", "Twin", 12, "#CC"),
        ("#UUV", "twin", 13, "#CC"),
        ("#JJ2", "a%b", 10, "#CC"),
    ]
    for tag, name, th, clan in rows:
        await db.store_player_row(tag, {"name": name, "town_hall": th, "clan_tag": clan}, "x")


async def test_resolve_player_from_mentions_names_and_tags(db):
    await seed(db)
    i = inter(db)
    assert await resolve_player(i, "<@2>") == "#QQY"  # that user's default account
    assert await resolve_player(i, "<@!2>") == "#QQY"
    assert await resolve_player(i, "bob_MAIN") == "#QQY"  # a clan member's name, any case
    assert await resolve_player(i, "mine") == "#PPY"
    assert await resolve_player(i, "#2pp 0jccl") == "#2PP0JCCL"  # spaces in a pasted tag
    with pytest.raises(ResolveError, match="Several players"):
        await resolve_player(i, "twin")
    with pytest.raises(ResolveError, match="isn't a player tag"):
        await resolve_player(i, "Nobody Here")
    with pytest.raises(ResolveError, match="valid tag"):
        await resolve_player(i, "#hello")
    with pytest.raises(ResolveError, match="no linked accounts"):
        await resolve_player(i, "<@123456789012345678>")


async def test_names_made_of_tag_letters_are_names_first(db):
    await seed(db)
    await db.store_player_row("#QQ2", {"name": "Lucy", "town_hall": 15, "clan_tag": "#CC"}, "x")
    await db.store_player_row("#RR2", {"name": "guy", "town_hall": 15, "clan_tag": "#CC"}, "x")
    await db.link_player("#PP2", 1)
    await db.store_player_row("#PP2", {"name": "Ryu", "town_hall": 15}, "x")
    assert tag_or_none("Lucy") == "#LUCY"  # every letter is a tag letter
    i = inter(db)
    assert await resolve_player(i, "Lucy") == "#QQ2"  # a clan member's name, not the tag #LUCY
    assert await resolve_player(i, "GUY") == "#RR2"
    assert await resolve_player(i, "ryu") == "#PP2"  # one of the caller's accounts
    assert await resolve_player(i, "#Lucy") == "#LUCY"  # a leading # always means a tag
    assert await resolve_player(i, "2pp 0jccl") == "#2PP0JCCL"  # no such name: read as a tag
    with pytest.raises(ResolveError, match="isn't linked to <@2>"):
        await resolve_player(i, "Lucy", NS(id=2, mention="<@2>"))  # not one of Bob's names: the tag


async def test_resolve_player_with_both_a_player_and_a_user(db):
    await seed(db)
    bob = NS(id=2, mention="<@2>")
    i = inter(db)
    assert await resolve_player(i, "#CCL", bob) == "#CCL"  # one of Bob's accounts
    assert await resolve_player(i, "bob alt", bob) == "#CCL"  # by name among Bob's accounts
    with pytest.raises(ResolveError, match="isn't linked to <@2>"):
        await resolve_player(i, "#PPY", bob)  # no longer silently ignores the user
    assert await resolve_player(i, None, bob) == "#QQY"


async def test_player_autocomplete(db):
    await seed(db)
    names = [c.name for c in await player_autocomplete(inter(db), "")]
    assert names[0] == "Mine (TH16, #PPY)"  # the caller's accounts first, with their Town Hall
    assert "Bob_main (TH17, #QQY)" in names
    # The `user` option is filled in: only that user's accounts.
    bobs = await player_autocomplete(inter(db, chosen=NS(id=2)), "")
    assert [c.value for c in bobs] == ["#QQY", "#CCL"]
    # % and _ are matched literally, not as wildcards.
    assert [c.value for c in await player_autocomplete(inter(db), "%")] == ["#JJ2"]
    rows = await db.fetchall(
        "SELECT player_tag FROM players WHERE name LIKE ? ESCAPE '\\'", (like_pattern("a_b"),)
    )
    assert rows == []  # "a_b" no longer matches "a%b" (the LIMIT isn't used up by non-matches)
    assert like_pattern("a%b_c\\") == "%a\\%b\\_c\\\\%"
    assert [c.value for c in await linked_autocomplete(inter(db, user_id=2), "alt")] == ["#CCL"]
    assert player_choice_label(None, None, "#PPY") == "#PPY"
    assert len(player_choice_label("W" * 200, 18, "#PPY")) == 100
