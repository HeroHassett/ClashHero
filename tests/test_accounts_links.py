"""Linking accounts: defaults, saved details, takeovers, /profile, /whois, and how a player is
found from what someone types."""

from types import SimpleNamespace as NS

import coc
import discord
import pytest

from clashhero.cogs import accounts as accounts_mod
from clashhero.cogs.accounts import MAX_ACCOUNTS, Accounts, account_label
from clashhero.services.collector import ClashNotSignedIn
from clashhero.utils.fmt import clan_link
from clashhero.utils.resolve import (
    ResolveError,
    like_pattern,
    linked_autocomplete,
    player_autocomplete,
    player_choice_label,
    resolve_clan_for,
    resolve_player,
    tag_or_none,
    to_link_autocomplete,
    to_verify_autocomplete,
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
    """A server with the given member ids (``get_member`` answers for them only). ``chunked``: the
    bot has its whole member list."""

    def __init__(self, gid=5, members=(), chunked=True):
        self.id = gid
        self.members = set(members)
        self.chunked = chunked

    def get_member(self, uid):
        return NS(id=uid) if uid in self.members else None

    async def fetch_member(self, uid):
        raise discord.NotFound(NS(status=404, reason="Not Found"), "Unknown Member")


def make(db, user_id=1, players=None, *, token_ok=True, guild=None, down=None):
    """The cog, an interaction of the user, and what follows its answer. ``down``: the error every
    question about a player ends with; otherwise the game knows only ``players``."""
    players = players or {}

    async def get_player(tag):
        if down:
            raise down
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
    with pytest.raises(ResolveError, match="already linked to <@99>"):
        await cog.link_create.callback(cog, interaction, "#2PP")
    assert (await db.get_link("#2PP"))["discord_user_id"] == 99


TAKEN = (
    "`#2PP` is already linked to <@99>. If it's your account, take it over with `/verify` "
    "(it needs the account's API token from the game)."
)
TAKEN_VERIFIED = TAKEN.replace("<@99>.", "<@99> and verified.")


@pytest.mark.parametrize(
    ("verified", "guild", "answer"),
    [
        (False, Guild(members=[1, 99]), f"{TAKEN} A Links Manager of this server can move it too."),
        (False, Guild(members=[1]), TAKEN),  # nobody here may touch the link of someone who isn't here
        (False, None, TAKEN),
        (
            True,
            Guild(members=[1, 99]),
            f"{TAKEN_VERIFIED} A Links Manager of this server can move it too, "
            "after unlinking it with `/link delete`.",
        ),
        (True, Guild(members=[1]), TAKEN_VERIFIED),
    ],
)
async def test_a_taken_account_is_refused_with_who_can_move_it(db, verified, guild, answer):
    await db.link_player("#2PP", 99, verified=verified)
    cog, interaction, _ = make(db, 1, {"#2PP": api_player()}, guild=guild)
    with pytest.raises(ResolveError) as e:
        await cog.link_create.callback(cog, interaction, "#2PP")
    assert str(e.value) == answer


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
    with pytest.raises(ResolveError, match="linked to <@99> and verified"):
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


FULL = "You already have 25 linked accounts, the most possible. Unlink one first with `/link delete`."


async def test_verify_respects_the_account_limit(db):
    await link_accounts(db, MAX_ACCOUNTS)
    cog, interaction, _ = make(db, 1, {"#2PP": api_player()})
    with pytest.raises(ResolveError) as e:
        await cog.verify.callback(cog, interaction, "#2PP", "token")
    assert str(e.value) == FULL
    assert await db.get_link("#2PP") is None
    cog, interaction, sent = make(db, 2, {"#2PP": api_player()})
    await cog.verify.callback(cog, interaction, "#2PP", "token")
    assert (await db.get_link("#2PP"))["verified"] == 1


async def test_link_create_says_what_to_do_at_the_account_limit(db):
    await link_accounts(db, MAX_ACCOUNTS)
    cog, interaction, _ = make(db, 1, {"#2PP": api_player()})
    with pytest.raises(ResolveError) as e:
        await cog.link_create.callback(cog, interaction, "#2PP")
    assert str(e.value) == FULL


async def test_a_manager_reads_whose_accounts_are_at_the_limit(db, monkeypatch):
    as_links_manager(monkeypatch)
    await link_accounts(db, MAX_ACCOUNTS, user_id=20)
    cog, interaction, _ = make(db, 1, {"#2PP": api_player()}, guild=Guild(members=[1, 20]))
    with pytest.raises(ResolveError) as e:
        await cog.link_create.callback(cog, interaction, "#2PP", user=person(20))
    assert str(e.value) == "<@20> already has 25 linked accounts, the most possible."


def al():
    """How answers name the account of ``api_player()``."""
    return account_label("Al", "#2PP", 17)


async def link(db, user_id=1, target=None, **options):
    """User 1's (or a Links Manager's) /link create for Al (#2PP): the answer."""
    cog, interaction, sent = make(db, user_id, {"#2PP": api_player()}, guild=Guild(members=[1, 20, 99]))
    await cog.link_create.callback(cog, interaction, "#2PP", user=target, **options)
    return sent[0]["embed"].description


async def test_a_new_link(db):
    assert await link(db) == f"✅ Linked {al()} to <@1>."


async def test_a_new_link_that_becomes_the_default_says_so(db):
    await link_accounts(db, 1)
    assert await link(db, is_default=True) == f"✅ Linked {al()} to <@1>. It's now your default account."


async def test_a_manager_reads_that_a_members_default_changed(db, monkeypatch):
    as_links_manager(monkeypatch)
    await link_accounts(db, 1, user_id=20)
    answer = await link(db, target=person(20), is_default=True)
    assert answer == f"✅ Linked {al()} to <@20>. It's now their default account."


async def test_an_only_account_is_the_default_without_saying(db):
    assert await link(db, is_default=True) == f"✅ Linked {al()} to <@1>."


async def test_linking_again(db):
    await link(db)
    assert await link(db) == f"✅ {al()} is already linked to <@1>."


async def test_linking_again_to_make_it_the_default(db):
    await link_accounts(db, 1)
    await link(db)
    answer = await link(db, is_default=True)
    assert answer == f"✅ {al()} is already linked to <@1> and is now your default account."


async def test_linking_the_default_again_to_make_it_the_default(db):
    await link(db)
    await link_accounts(db, 1)
    answer = await link(db, is_default=True)
    assert answer == f"✅ {al()} is already linked to <@1> and already your default account."


async def test_a_manager_reads_that_it_was_a_members_default_already(db, monkeypatch):
    as_links_manager(monkeypatch)
    await link(db, target=person(20))
    await link_accounts(db, 1, user_id=20)
    answer = await link(db, target=person(20), is_default=True)
    assert answer == f"✅ {al()} is already linked to <@20> and already their default account."


async def test_choosing_the_default_account(db):
    _, second = await link_accounts(db, 2)
    chosen = account_label("雪熊_1👑", second, 2)
    for answer in (
        f"✅ {chosen} is now your default account.",
        f"✅ {chosen} is already your default account.",
    ):
        cog, interaction, _ = make(db, 1)
        await cog.link_default.callback(cog, interaction, second)
        assert interaction.response.sent[0]["embed"].description == answer


async def test_somebody_elses_account_cant_be_your_default(db):
    await link_accounts(db, 1)
    await db.link_player("#2PP", 99)
    cog, interaction, _ = make(db, 1)
    with pytest.raises(ResolveError, match="`#2PP` isn't linked to you"):
        await cog.link_default.callback(cog, interaction, "#2PP")


async def verify(db, user_id=1, members=(1, 20, 99)):
    """The answer of the user's /verify for Al (#2PP)."""
    cog, interaction, sent = make(db, user_id, {"#2PP": api_player()}, guild=Guild(members=members))
    await cog.verify.callback(cog, interaction, "#2PP", "token")
    return sent[0]["embed"].description


async def test_verify_says_that_the_account_is_linked(db):
    assert await verify(db) == f"✅ {al()} is verified and linked to you."


async def test_verify_says_whom_it_took_the_account_from(db):
    await db.link_player("#2PP", 99)
    assert await verify(db) == f"✅ {al()} is verified and linked to you (moved from <@99>)."


@pytest.fixture
def posts(monkeypatch):
    """What the "Account linked" log posts, without the line about the player."""
    lines = []

    async def send_server_log(bot, guild_id, log_type, embed):
        assert log_type == "welcome"
        lines.append(embed.description.splitlines()[:-1])

    monkeypatch.setattr(accounts_mod, "send_server_log", send_server_log)
    return lines


async def test_the_log_says_who_linked_an_account(db, posts):
    await link(db)
    assert posts == [["🔗 Linked to <@1>"]]


async def test_the_log_says_whom_a_manager_moved_an_account_from(db, posts, monkeypatch):
    as_links_manager(monkeypatch)
    await db.link_player("#2PP", 99)
    await link(db, target=person(20))
    assert posts == [["🔗 Linked to <@20>", "Moved from <@99>"]]


async def test_the_log_says_that_an_account_was_verified(db, posts):
    await verify(db)
    assert posts == [["✅ Verified by <@1>"]]


async def test_the_log_says_when_a_linked_account_is_verified(db, posts):
    await db.link_player("#2PP", 1)
    await verify(db)
    assert posts == [["✅ Verified by <@1>"]]


async def test_the_log_says_whom_a_verified_account_was_taken_from(db, posts):
    await db.link_player("#2PP", 99, verified=True)
    await verify(db)
    assert posts == [["✅ Verified by <@1>", "Moved from <@99>"]]


async def test_the_log_doesnt_name_an_owner_who_isnt_in_the_server(db, posts):
    await db.link_player("#2PP", 99)
    await verify(db, members=[1, 20])
    assert posts == [["✅ Verified by <@1>", "Moved from somebody who isn't in this server"]]


async def test_the_log_posts_nothing_when_nothing_changed(db, posts):
    await db.link_player("#2PP", 1, verified=True)
    await link(db)
    await verify(db)
    assert posts == []


async def test_roles_are_updated_also_when_nothing_changed(db):
    """Linking again is how a member gets the roles they lost."""
    await db.link_player("#2PP", 1, verified=True)
    events = []
    for command, more in (("link_create", ()), ("verify", ("token",))):
        cog, interaction, _ = make(db, 1, {"#2PP": api_player()}, guild=Guild(members=[1]))
        cog.bot.dispatch = lambda *event: events.append(event)
        await getattr(cog, command).callback(cog, interaction, "#2PP", *more)
    assert events == [("clashhero_account_linked", 5, 1, "#2PP")] * 2


async def unlink(db, tag, user_id=1):
    cog, interaction, sent = make(db, user_id, guild=Guild(members=[1, 20, 99]))
    await cog.link_delete.callback(cog, interaction, tag)
    [answer] = interaction.response.sent + sent
    return answer["embed"].description


async def test_unlinking_the_default_says_what_the_new_one_is(db):
    first, second = await link_accounts(db, 2)
    assert await unlink(db, first) == (
        f"✅ Unlinked {account_label('雪熊_0👑', first, 1)} from <@1>.\n"
        f"Your default account is now {account_label('雪熊_1👑', second, 2)}."
    )


async def test_the_new_default_can_be_an_account_nothing_is_saved_about(db):
    [first] = await link_accounts(db, 1)
    await db.link_player("#2PP", 1)
    assert (await unlink(db, first)).endswith("\nYour default account is now `#2PP`.")


async def test_a_manager_reads_whose_default_changed(db, monkeypatch):
    as_links_manager(monkeypatch)
    first, second = await link_accounts(db, 2, user_id=20)
    answer = await unlink(db, first)
    assert answer.endswith(f"\nTheir default account is now {account_label('雪熊_1👑', second, 2)}.")


async def test_unlinking_says_nothing_of_a_default_that_stays(db):
    first, second = await link_accounts(db, 2)
    assert await unlink(db, second) == f"✅ Unlinked {account_label('雪熊_1👑', second, 2)} from <@1>."
    assert await unlink(db, first) == f"✅ Unlinked {account_label('雪熊_0👑', first, 1)} from <@1>."


async def link_accounts(db, count, user_id=1, **details):
    """Accounts called 雪熊_0👑, 雪熊_1👑, ... in Clan (#CC), linked to the user; their tags."""
    await db.execute("INSERT OR IGNORE INTO clans (clan_tag, name, updated_at) VALUES ('#CC', 'Clan', 'x')")
    tags = [f"#{'PYLQGRJCUV'[i % 10]}{'PYLQ'[i // 10]}Q" for i in range(count)]
    for i, tag in enumerate(tags):
        await db.link_player(tag, user_id)
        row = {"name": f"雪熊_{i}👑", "town_hall": 1 + i % 19, "trophies": 5000, "clan_tag": "#CC"}
        await db.store_player_row(tag, {**row, **details}, "x")
    return tags


async def profile(db, user=None, *, collector=None):
    """The messages of user 1's /profile, each a list of embeds."""
    cog, interaction, followups = make(db, 1)
    cog.bot.collector = collector
    await cog.profile.callback(cog, interaction, user)
    return [s["embeds"] for s in interaction.response.sent] + [f["embeds"] for f in followups]


@pytest.mark.parametrize("count", [1, 3, 8, 9, 25, 30])
async def test_profile_shows_every_account(db, count):
    tags = await link_accounts(db, count)
    messages = await profile(db)
    embeds = [e for m in messages for e in m]
    for m in messages:
        assert len(m) <= 10 and sum(len(e) for e in m) <= 6000
    shown = [tag for e in embeds for tag in tags if f"({tag})" in e.description]
    assert sorted(shown) == sorted(tags)  # each one once
    for e in embeds:  # an account's two lines stay together
        lines = [x for x in e.description.split("\n") if x]
        assert all("雪熊" in x for x in lines[::2]) and all(x == "🏆 **5,000** · Clan" for x in lines[1::2])
    assert embeds[0].title.startswith(f"{count} linked account{'' if count == 1 else 's'}")


async def test_profile_is_headed_by_the_person(db):
    await link_accounts(db, 1)
    [[embed]] = await profile(db)
    assert (embed.author.name, embed.author.icon_url, embed.thumbnail.url) == ("Al_x", "https://a", None)


@pytest.mark.parametrize(("count", "gaps"), [(8, 7), (9, 0)])
async def test_profile_sets_a_few_accounts_apart(db, count, gaps):
    await link_accounts(db, count)
    [[embed]] = await profile(db)
    assert embed.description.count("\n\n") == gaps


async def test_profile_explains_only_the_marks_it_shows(db):
    first, *_ = await link_accounts(db, 1)
    [[embed]] = await profile(db)
    assert "footer" not in embed.to_dict()  # one account, not verified: no marks at all
    await db.link_player(first, 1, verified=True)
    [[embed]] = await profile(db)
    assert embed.footer.text == "✅ verified"
    await link_accounts(db, 2)
    [[embed]] = await profile(db)
    assert embed.footer.text == "⭐ default · ✅ verified"


def someone_else():
    return NS(id=20, mention="<@20>", display_name="Bob", display_avatar=NS(url="https://b"))


async def test_profile_without_accounts_says_how_to_link_one(db):
    [[embed]] = await profile(db)
    assert embed.description == "You have no linked accounts. Link one with `/link create`."
    assert embed.author.name == "Al_x" and not {"title", "footer"} & embed.to_dict().keys()


async def test_profile_of_someone_else_without_accounts(db):
    """No hint to link one: it isn't the reader's to link."""
    [[embed]] = await profile(db, someone_else())
    assert embed.description == "<@20> has no linked accounts."
    assert embed.author.name == "Bob" and not {"title", "footer"} & embed.to_dict().keys()


MAINTENANCE = NS(in_maintenance=True, maintenance_since=None)


async def test_profile_during_maintenance_keeps_the_person_on_top(db):
    await link_accounts(db, 1)
    [[embed]] = await profile(db, collector=MAINTENANCE)
    notice, gap, account, _ = embed.description.split("\n")
    assert notice.startswith("-# 🛠️ Clash of Clans API maintenance") and gap == "" and "雪熊" in account
    assert embed.author.name == "Al_x"


@pytest.mark.parametrize(
    ("snapshot", "clan"),
    [
        ({"clan_tag": "#2Y8", "clan_name": "Al_pha"}, "Al\\_pha"),
        ({"clan_tag": "#2YY", "clan_name": "Beta"}, f"[#2Y8]({clan_link('#2Y8')})"),  # they moved since
        ({"clan_tag": "#2Y8"}, f"[#2Y8]({clan_link('#2Y8')})"),
        (None, f"[#2Y8]({clan_link('#2Y8')})"),
    ],
)
async def test_profile_names_a_clan_no_server_has_added(db, snapshot, clan):
    """The name comes from the player's last read, when they were in the same clan then."""
    [tag] = await link_accounts(db, 1, clan_tag="#2Y8")
    if snapshot:
        await db.save_snapshot(f"player:{tag}", snapshot, "x")
    [[embed]] = await profile(db)
    assert embed.description.endswith(f"🏆 **5,000** · {clan}")


async def link_list(db, guild=None):
    """The one embed of /link list for Clan (#CC), in a server with only user 1 unless it's given."""
    cog, interaction, sent = make(db, 1, guild=guild or Guild(members=[1]))
    await db.add_guild_clan(5, "#2CC")
    await cog.link_list.callback(cog, interaction, "#2CC")
    assert interaction.response.deferred == {"ephemeral": True}  # Discord may have to say who is there
    [answer] = sent
    [embed] = answer["embeds"]
    assert answer["ephemeral"]
    return embed


async def test_link_list_only_names_people_of_the_server(db):
    first, second = await link_accounts(db, 2, clan_tag="#2CC")
    await db.link_player(second, 99)
    for guild in (Guild(members=[1]), Guild(members=[1], chunked=False)):
        text = (await link_list(db, guild)).description
        assert "<@1>" in text and "99" not in text
        assert "🔗 **Linked, but not in this server** (1)\n" in text and f"({second})" in text
    text = (await link_list(db, Guild(members=[1, 99]))).description
    assert "<@1>" in text and "<@99>" in text and "not in this server" not in text


async def test_link_list_names_nobody_in_a_dm(db):
    """There, anyone can ask about any clan."""
    first, _ = await link_accounts(db, 2, clan_tag="#2CC")
    note = "Discord users are only named in a server they're in."
    for footer in (note, f"✅ verified with /verify · {note}"):
        cog, interaction, sent = make(db, 1)
        await cog.link_list.callback(cog, interaction, "#2CC")
        [embed] = sent[0]["embeds"]
        assert embed.description.startswith("🔗 **Linked** (2)\n") and "<@" not in embed.description
        assert embed.footer.text == footer
        await db.link_player(first, 1, verified=True)


async def test_link_list_counts_each_group_once(db):
    await link_accounts(db, 2, clan_tag="#2CC")
    await db.store_player_row("#JJ2", {"name": "Zoe", "town_hall": 12, "clan_tag": "#2CC"}, "x")
    embed = await link_list(db)
    assert [x for x in embed.description.split("\n") if "linked" in x.lower()] == [
        "🔗 **Linked** (2)",
        "❌ **Not linked** (1)",
    ]


async def test_link_list_explains_the_check_mark_when_it_shows_one(db):
    first, _ = await link_accounts(db, 2, clan_tag="#2CC")
    embed = await link_list(db)
    assert "✅" not in embed.description and "footer" not in embed.to_dict()
    await db.link_player(first, 1, verified=True)
    embed = await link_list(db)
    assert embed.description.count("✅") == 1 and f"({first}) ✅ →" in embed.description
    assert embed.footer.text == "✅ verified with /verify"


async def test_link_list_reads_the_links_of_a_whole_clan_at_once(db, monkeypatch):
    await link_accounts(db, 30, clan_tag="#2CC")
    asked = []
    fetchall = db.fetchall

    async def counted(sql, *args):
        asked.append(sql)
        return await fetchall(sql, *args)

    monkeypatch.setattr(db, "fetchall", counted)
    await link_list(db)
    assert len([sql for sql in asked if "player_links" in sql]) == 1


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


GONE = "Clash of Clans doesn't know this tag any more."
UNREACHABLE = "The Clash of Clans API couldn't be reached."
SAVED = "Saved data from <t:1793491200:R>."


async def whois(db, down=None, *, collector=None, saved=True, **details):
    """/whois for an account User 7 has linked, which the game doesn't know, or with the API
    ``down``. ``saved``: the bot has it from an earlier read, with these ``details``."""
    await db.link_player("#2PP", 7)
    if saved:
        values = {"name": "Saved", "town_hall": 14, **details}
        await db.store_player_row("#2PP", values, "2026-11-01T00:00:00+00:00")
    cog, interaction, sent = make(db, 1, down=down)
    cog.bot.collector = collector
    await cog.whois.callback(cog, interaction, "#2PP")
    return sent[0]["embed"]


async def test_whois_shows_what_was_saved_of_an_account_the_game_no_longer_knows(db):
    embed = await whois(db)
    assert (embed.title, embed.description) == ("Saved (#2PP)", f"-# {GONE} {SAVED}")


async def test_whois_says_that_an_account_is_gone_also_when_nothing_was_saved(db):
    embed = await whois(db, saved=False)
    assert (embed.title, embed.description) == ("#2PP", f"-# {GONE}")


@pytest.mark.parametrize(
    "down",
    [
        TimeoutError(),
        coc.GatewayError(504, "x"),
        coc.Maintenance(503, "x"),
        ClashNotSignedIn(),  # every request, when the bot was started while the API is down
    ],
)
async def test_whois_shows_what_was_saved_while_the_api_cant_be_reached(db, down):
    embed = await whois(db, down)
    assert (embed.title, embed.description) == ("Saved (#2PP)", f"-# {UNREACHABLE} {SAVED}")


async def test_whois_says_that_the_api_cant_be_reached_also_when_nothing_was_saved(db):
    assert (await whois(db, TimeoutError(), saved=False)).description == f"-# {UNREACHABLE}"


async def test_whois_says_only_once_that_the_api_is_down(db):
    """The notice every page has then says it already."""
    embed = await whois(db, coc.Maintenance(503, "x"), collector=MAINTENANCE)
    assert embed.author.name.startswith("🛠️ Clash of Clans API maintenance")
    assert embed.description == f"-# {SAVED}"


async def test_whois_says_only_once_that_the_api_is_down_also_when_nothing_was_saved(db):
    embed = await whois(db, coc.Maintenance(503, "x"), collector=MAINTENANCE, saved=False)
    assert embed.description is None


async def test_whois_of_an_unknown_account_nothing_is_saved_about(db):
    cog, interaction, _ = make(db, 1)
    with pytest.raises(coc.NotFound):  # the usual error
        await cog.whois.callback(cog, interaction, "#9YY")


async def test_whois_names_the_clan_as_the_player_was_last_read_while_the_api_is_down(db):
    """No server has added it, so the bot follows only its member."""
    await db.save_snapshot("player:#2PP", {"clan_tag": "#2YY", "clan_name": "Beta"}, "x")
    embed = await whois(db, TimeoutError(), clan_tag="#2YY", clan_role="admin")
    assert embed.author.name == "Beta (#2YY)"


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
    with pytest.raises(ResolveError, match="`#hello` isn't a player tag"):
        await resolve_player(i, "#hello")
    with pytest.raises(ResolveError, match="no linked accounts"):
        await resolve_player(i, "<@123456789012345678>")


async def test_on_a_page_a_name_you_share_with_a_clan_member_is_yours(db):
    await seed(db)
    await db.link_player("#GGR", 1)  # Twin; somebody else in the clan is called twin
    assert await resolve_player(inter(db), "twin") == "#GGR"


@pytest.mark.parametrize(
    ("asked_about", "answer"),
    [
        (1, "You have no linked accounts. Give a player tag or use `/link create`."),
        (20, "<@20> has no linked accounts. Give a player tag instead."),
    ],
)
async def test_a_player_option_hints_at_linking_only_for_yourself(db, asked_about, answer):
    with pytest.raises(ResolveError) as e:
        await resolve_player(inter(db), None, person(asked_about))
    assert str(e.value) == answer


@pytest.mark.parametrize(
    ("asked_about", "answer"),
    [
        (1, "You have no linked accounts. Pick a clan, or use `/link create`."),
        (20, "<@20> has no linked accounts. Pick a clan instead."),
    ],
)
async def test_a_clan_option_hints_at_linking_only_for_yourself(db, asked_about, answer):
    with pytest.raises(ResolveError) as e:
        await resolve_clan_for(inter(db), None, person(asked_about))
    assert str(e.value) == answer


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


# ------------------------------------------------------------------ choosing an account to link


async def offered(autocomplete, interaction, typed=""):
    return [c.value for c in await autocomplete(interaction, typed)]


def test_link_create_and_verify_have_suggestions():
    assert Accounts.link_create._params["player_tag"].autocomplete is to_link_autocomplete
    assert Accounts.verify._params["player_tag"].autocomplete is to_verify_autocomplete


async def test_link_create_offers_members_nobody_has_linked(db):
    await seed(db)  # Mine and Bob_main are linked
    names = [c.name for c in await to_link_autocomplete(inter(db), "")]
    assert names == ["Twin (TH12, #GGR)", "a%b (TH10, #JJ2)", "twin (TH13, #UUV)"]


async def test_link_create_suggestions_follow_the_name_or_tag_typed(db):
    await seed(db)
    assert await offered(to_link_autocomplete, inter(db), "TWI") == ["#GGR", "#UUV"]
    assert await offered(to_link_autocomplete, inter(db), " #jj") == ["#JJ2"]
    assert await offered(to_link_autocomplete, inter(db), "bob") == []


async def test_link_create_offers_only_members_of_this_servers_clans(db):
    await seed(db)
    await db.add_guild_clan(6, "#2YY")
    await db.store_player_row("#QLL", {"name": "Dave", "clan_tag": "#2YY"}, "x")
    assert "#QLL" not in await offered(to_link_autocomplete, inter(db))
    assert await offered(to_link_autocomplete, inter(db, guild_id=6)) == ["#QLL"]


async def test_verify_offers_your_unverified_accounts_first_then_every_member(db):
    """Also the ones somebody else has linked: /verify is how their owner takes them back."""
    await seed(db)
    await db.link_player("#VVY", 1, verified=True)
    await db.store_player_row("#VVY", {"name": "Proven", "clan_tag": "#CC"}, "x")
    assert await offered(to_verify_autocomplete, inter(db)) == ["#PPY", "#QQY", "#GGR", "#JJ2", "#UUV"]


async def test_in_a_direct_message_only_verify_has_accounts_to_offer(db):
    await seed(db)
    assert await offered(to_link_autocomplete, inter(db, guild_id=None)) == []
    assert await offered(to_verify_autocomplete, inter(db, guild_id=None)) == ["#PPY"]


async def test_suggestions_stop_at_the_25_discord_shows(db):
    await seed(db)
    for i in range(60):
        tag = f"#{'PYLQGRJCUV'[i % 10]}{'PYLQGR'[i // 10]}2Q"
        await db.store_player_row(tag, {"name": f"Player {i}", "clan_tag": "#CC"}, "x")
    for autocomplete in (to_link_autocomplete, to_verify_autocomplete):
        assert len(await autocomplete(inter(db), "")) == 25


async def test_link_create_takes_a_members_name(db):
    await seed(db)
    cog, interaction, _ = make(db, 7, {"#JJ2": api_player("#JJ2", "a%b")}, guild=Guild(members=[7]))
    await cog.link_create.callback(cog, interaction, "A%B")
    assert (await db.get_link("#JJ2"))["discord_user_id"] == 7


async def test_verify_takes_a_members_name(db):
    await seed(db)
    cog, interaction, _ = make(db, 7, {"#QQY": api_player("#QQY", "Bob_main")}, guild=Guild(members=[7]))
    await cog.verify.callback(cog, interaction, "bob_main", "token")
    assert (await db.get_link("#QQY"))["discord_user_id"] == 7


async def test_link_default_takes_an_accounts_name(db):
    await seed(db)
    cog, interaction, _ = make(db, 2)
    await cog.link_default.callback(cog, interaction, "bob alt")
    assert await defaults(db, 2) == ["#CCL"]


async def test_link_delete_takes_an_accounts_name(db):
    await seed(db)
    cog, interaction, _ = make(db, 2)
    await cog.link_delete.callback(cog, interaction, "bob alt")
    assert await db.get_linked_tags(2) == ["#QQY"]


async def type_name(db, command, name):
    """User 1, whose accounts are Mine (#PPY) and Twin (#GGR), names an account in a command that changes
    a link; somebody else in the clan is called twin (#UUV). The command's answer."""
    await seed(db)
    await db.link_player("#GGR", 1)
    players = {tag: api_player(tag, name) for tag in ("#PPY", "#GGR", "#UUV")}
    cog, interaction, sent = make(db, 1, players, guild=Guild(members=[1]))
    token = ["token"] if command == "verify" else []
    await getattr(cog, command).callback(cog, interaction, name, *token)
    [answer] = interaction.response.sent + sent
    return answer["embed"].description


@pytest.mark.parametrize("command", ["link_create", "link_delete", "verify"])
async def test_a_name_you_share_with_a_clan_member_changes_no_link(db, monkeypatch, command):
    """Either account can be meant, and the list may offer only the member's."""
    as_links_manager(monkeypatch)
    with pytest.raises(ResolveError) as e:
        await type_name(db, command, "twin")
    assert str(e.value) == "Several players are called that (`#GGR`, `#UUV`). Give the tag instead."
    links = await db.fetchall(
        "SELECT player_tag, discord_user_id, verified FROM player_links ORDER BY player_tag"
    )
    assert [tuple(r) for r in links] == [("#CCL", 2, 0), ("#GGR", 1, 0), ("#PPY", 1, 0), ("#QQY", 2, 0)]


@pytest.mark.parametrize("command", ["link_default", "link_delete"])
async def test_a_name_you_share_with_a_clan_member_is_yours_where_only_yours_can_be_meant(db, command):
    """/link default, and /link delete for everybody but Links Managers."""
    assert "(#GGR)" in await type_name(db, command, "twin")


@pytest.mark.parametrize("command", ["link_create", "link_default", "link_delete", "verify"])
async def test_your_own_account_in_the_clan_counts_once(db, monkeypatch, command):
    as_links_manager(monkeypatch)
    assert "(#PPY)" in await type_name(db, command, "mine")


@pytest.mark.parametrize("typed", ["<@2>", " "])
@pytest.mark.parametrize("command", ["link_create", "link_default", "link_delete", "verify"])
async def test_a_mention_never_picks_the_account_whose_link_changes(db, command, typed):
    """In other commands a mention, or nothing at all, stands for somebody's default account."""
    await seed(db)
    cog, interaction, _ = make(db, 2, {"#QQY": api_player("#QQY", "Bob_main")}, guild=Guild(members=[2]))
    before = [tuple(r) for r in await db.fetchall("SELECT * FROM player_links")]
    token = ["token"] if command == "verify" else []
    with pytest.raises(ResolveError, match=f"`{typed}`"):
        await getattr(cog, command).callback(cog, interaction, typed, *token)
    assert [tuple(r) for r in await db.fetchall("SELECT * FROM player_links")] == before


async def test_link_delete_offers_managers_no_accounts_of_people_who_left(db, monkeypatch):
    """They can't be unlinked from this server."""
    as_links_manager(monkeypatch)
    await seed(db)
    await db.link_player("#GGR", 99)
    cog, interaction, _ = make(db, 1, guild=Guild(members=[1, 2]))
    assert await offered(cog._delete_autocomplete, interaction) == ["#PPY", "#QQY"]
    interaction.guild.chunked = False  # part of the member list is missing: 99 may be there
    assert await offered(cog._delete_autocomplete, interaction) == ["#PPY", "#QQY", "#GGR"]


async def test_people_who_left_dont_crowd_out_the_others(db, monkeypatch):
    as_links_manager(monkeypatch)
    await db.add_guild_clan(5, "#CC")
    for i in range(60):
        tag = f"#{'PYLQGRJCUV'[i % 10]}{'PYLQGR'[i // 10]}2Q"
        await db.store_player_row(tag, {"name": f"Player {i}", "clan_tag": "#CC"}, "x")
        await db.link_player(tag, 99)
    await db.store_player_row("#JJ2", {"name": "Zoe", "clan_tag": "#CC"}, "x")
    await db.link_player("#JJ2", 2)
    cog, interaction, _ = make(db, 1, guild=Guild(members=[1, 2]))
    assert await offered(cog._delete_autocomplete, interaction) == ["#JJ2"]
