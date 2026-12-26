"""/caller: who a claimed base is for, when a claim is over, and what it says without a war."""

import re
from types import SimpleNamespace as NS

import discord
import pytest
from test_roster_flows import FakeGuild
from test_war import Sent, add_attack, add_member, add_war, interaction_for

from clashhero.cogs import war as war_cog
from clashhero.cogs.war import War
from clashhero.repos import war as wr
from clashhero.services import privacy
from clashhero.utils.resolve import ResolveError

HAWKS, OWLS = "#2PP", "#2QQ"
ALICE, BOB, CAROL = "#8PQ", "#8PR", "#8PU"  # the Hawks' lineup, from the top
DAVE = "#8PV"  # not in it
XENO, YAN, ZED = "#9PQ", "#9PR", "#9PU"
ROBIN, SAM, LEADER = 5, 6, 7  # Discord users
STRANGER = 8  # one who isn't in the server


async def add_clan(db, tag, name):
    await db.add_guild_clan(1, tag)
    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES (?, ?, 'x')", (tag, name))


@pytest.fixture
async def hawks(db):
    await add_clan(db, HAWKS, "Hawks")


@pytest.fixture
async def war_on(db, hawks):
    """Battle day of the Hawks: three a side, two attacks each, none made yet."""
    war = await add_war(db, HAWKS, state="inWar")
    await db.execute("UPDATE wars SET team_size = 3 WHERE id = ?", (war,))
    for i, (tag, name) in enumerate([(ALICE, "Alice"), (BOB, "Bob"), (CAROL, "Carol")], 1):
        await add_member(db, war, tag, name, 18 - i, i)
    for i, (tag, name) in enumerate([(XENO, "Xeno"), (YAN, "Yan"), (ZED, "Zed")], 1):
        await add_member(db, war, tag, name, 18 - i, i, opp=True)
    return war


async def member_of(db, tag, name, clan):
    await db.execute(
        "INSERT INTO players (player_tag, name, clan_tag, updated_at) VALUES (?, ?, ?, 'x')",
        (tag, name, clan),
    )


async def attacked(db, war, *attacks):
    """Attacks of ours, in order: (attacker, base, stars)."""
    for order, (attacker, base, stars) in enumerate(attacks, 1):
        await add_attack(db, war, order, attacker, base, stars, 30.0 * stars, 16, 16)


async def use(command, db, user_id, *args, **options):
    """What /caller ``command`` answers somebody: the message with its embed."""
    cog, interaction, sent = interaction_for(db)
    interaction.user, interaction.guild = NS(id=user_id), FakeGuild(without=[STRANGER])
    await getattr(War, f"caller_{command}").callback(cog, interaction, *args, **options)
    return sent[0]


async def assign(db, user_id, position=1, **options):
    return (await use("assign", db, user_id, position, **options))["embed"]


async def claims(db, war):
    """By base: the account that attacks it, and its Discord user."""
    return {c["position"]: (c["player_tag"], c["user_id"]) for c in await wr.get_callers(db, 1, war)}


def refused(text):
    return pytest.raises(ResolveError, match=f"^{re.escape(text)}$")


# ------------------------------------------------------------------ who attacks


async def test_without_a_player_it_is_the_persons_account_in_this_war(db, war_on):
    await db.link_player(DAVE, ROBIN)  # the main account, which isn't in this war
    await db.link_player(BOB, ROBIN)
    await assign(db, ROBIN)
    assert await claims(db, war_on) == {1: (BOB, ROBIN)}


async def test_of_two_accounts_in_the_war_the_main_one_comes_first(db, war_on):
    await db.link_player(CAROL, ROBIN)
    await db.link_player(ALICE, ROBIN)
    await assign(db, ROBIN)
    assert await claims(db, war_on) == {1: (CAROL, ROBIN)}


@pytest.mark.parametrize(
    "made",
    [((CAROL, YAN, 1), (CAROL, ZED, 1)), ((CAROL, XENO, 1),)],
    ids=["no attack left", "attacked this base"],
)
async def test_the_next_account_attacks_when_the_main_one_cant(db, war_on, made):
    await db.link_player(CAROL, ROBIN)
    await db.link_player(ALICE, ROBIN)
    await attacked(db, war_on, *made)
    await assign(db, ROBIN)
    assert await claims(db, war_on) == {1: (ALICE, ROBIN)}


async def test_nobody_claims_with_accounts_that_arent_in_the_war(db, war_on):
    await db.link_player(DAVE, ROBIN)
    with refused(
        "None of your linked accounts is in the lineup of **Hawks**'s war. "
        "Pick the attacking account with `player`."
    ):
        await assign(db, ROBIN)
    assert await claims(db, war_on) == {}


async def test_none_of_several_accounts_can_attack_the_base(db, war_on):
    await db.link_player(CAROL, ROBIN)
    await db.link_player(ALICE, ROBIN)
    await attacked(db, war_on, (CAROL, YAN, 1), (CAROL, ZED, 1), (ALICE, XENO, 2))
    with refused(
        "None of your accounts in this war can attack base 1: "
        "they have no attack left or attacked it already."
    ):
        await assign(db, ROBIN)
    await assign(db, ROBIN, 2)
    assert await claims(db, war_on) == {2: (ALICE, ROBIN)}


async def test_somebody_without_a_linked_account_claims_as_themselves(db, war_on):
    e = await assign(db, ROBIN)
    assert await claims(db, war_on) == {1: (None, ROBIN)}
    assert e.description == "**1.** TH17 Xeno → <@5>"


@pytest.mark.parametrize("picked", [DAVE, "dave", "#2PP0", BOB, "bob"])
async def test_a_picked_player_has_to_be_able_to_attack(db, war_on, picked):
    await member_of(db, DAVE, "Dave", HAWKS)  # in the clan, but not in this war
    await attacked(db, war_on, (BOB, YAN, 1), (BOB, ZED, 1))
    not_in_it = "isn't in the lineup of **Hawks**'s war, so it can't attack there."
    why = {
        DAVE: f"**Dave** {not_in_it}",
        "dave": f"**Dave** {not_in_it}",
        "#2PP0": f"**\\#2PP0** {not_in_it}",  # nobody the bot knows
        BOB: "**Bob** has no attack left in this war.",
        "bob": "**Bob** has no attack left in this war.",
    }
    with refused(why[picked]):
        await assign(db, LEADER, player=picked)
    assert await claims(db, war_on) == {}


async def test_nobody_attacks_the_same_base_twice(db, war_on):
    await attacked(db, war_on, (BOB, XENO, 2))
    with refused("**Bob** has already attacked base 1. Nobody can attack the same base twice in a war."):
        await assign(db, LEADER, player=BOB)
    await assign(db, LEADER, 2, player=BOB)
    assert await claims(db, war_on) == {2: (BOB, None)}


async def test_a_typed_name_means_the_player_in_this_war(db, war_on):
    """Another clan of the server has a player of the same name, and so has whoever is typing."""
    await add_clan(db, OWLS, "Owls")
    await member_of(db, DAVE, "Bob", OWLS)
    await db.link_player(DAVE, LEADER)
    await assign(db, LEADER, player="bob", clan=HAWKS)
    assert await claims(db, war_on) == {1: (BOB, None)}


async def test_a_mention_means_that_users_account_in_this_war(db, war_on):
    await db.link_player(DAVE, SAM)
    with refused(
        "None of <@6>'s linked accounts is in the lineup of **Hawks**'s war. "
        "Pick the attacking account with `player`."
    ):
        await assign(db, LEADER, player="<@6>")
    await db.link_player(BOB, SAM)
    await assign(db, LEADER, player="<@6>")
    assert await claims(db, war_on) == {1: (BOB, SAM)}
    with refused("<@5> has no linked accounts. Give a player tag instead."):
        await assign(db, LEADER, 2, player="<@5>")


# ------------------------------------------------------------------ the suggestions


async def suggested(db, typed="", *, clan=None, channel=10):
    interaction = NS(
        client=NS(db=db), guild_id=1, channel_id=channel, user=NS(id=ROBIN), namespace=NS(clan=clan)
    )
    suggest = War.caller_assign._params["player"].autocomplete
    return [c.name for c in await suggest(interaction, typed)]


async def test_only_who_can_attack_is_suggested_ones_own_accounts_first(db, war_on):
    await member_of(db, DAVE, "Dave", HAWKS)
    await db.link_player(CAROL, ROBIN)
    assert await suggested(db) == ["Carol (TH15, #8PU)", "Alice (TH17, #8PQ)", "Bob (TH16, #8PR)"]
    await attacked(db, war_on, (ALICE, XENO, 1), (ALICE, YAN, 1), (BOB, XENO, 1))
    assert await suggested(db) == ["Carol (TH15, #8PU)", "Bob (TH16, #8PR)"]
    assert await suggested(db, "BO") == ["Bob (TH16, #8PR)"]


async def test_the_suggestions_are_for_the_war_the_claim_is_for(db, war_on):
    await add_clan(db, OWLS, "Owls")
    owls_war = await add_war(db, OWLS, state="preparation")
    await add_member(db, owls_war, DAVE, "Dave", 13, 1)
    await db.set_channel_clan(20, 1, OWLS)
    dave = "Dave (TH13, #8PV)"
    assert await suggested(db, clan=OWLS) == await suggested(db, channel=20) == [dave]
    assert len(await suggested(db, clan=HAWKS)) == 3
    assert len(await suggested(db)) == 4 and dave in await suggested(db)  # it isn't clear yet which clan
    await db.execute("UPDATE wars SET state = 'warEnded' WHERE id = ?", (war_on,))
    assert await suggested(db) == [dave]


async def test_nobody_is_suggested_from_the_clans_war_before(db, war_on):
    """A war whose end the bot missed can stay stored as running beside the next one."""
    next_war = await add_war(db, HAWKS, state="preparation", days_ago=0)
    await add_member(db, next_war, DAVE, "Dave", 13, 1)
    assert await suggested(db) == ["Dave (TH13, #8PV)"]


# ------------------------------------------------------------------ whose claim it is


async def test_a_claim_for_a_player_nobody_linked_names_only_the_player(db, war_on):
    e = await assign(db, LEADER, player=CAROL)
    assert await claims(db, war_on) == {1: (CAROL, None)}
    assert e.description == "**1.** TH17 Xeno → **Carol**"
    with refused("Base 1 is already claimed for **Carol**. <@7> or a manager can clear it."):
        await assign(db, SAM)


async def test_a_claim_for_a_linked_player_names_their_user(db, war_on):
    await db.link_player(CAROL, ROBIN)
    e = await assign(db, LEADER, player=CAROL)
    assert e.description == "**1.** TH17 Xeno → **Carol** <@5>"
    with refused("Base 1 is already claimed by <@5>. They or a manager can clear it."):
        await assign(db, SAM)


async def test_a_claim_doesnt_name_a_user_who_isnt_in_the_server(db, war_on):
    """Links count in every server, so a player's can be to somebody nobody here knows. It's still
    their claim: deleting their data deletes it."""
    await db.link_player(CAROL, STRANGER)
    for player in (CAROL, f"<@{STRANGER}>"):
        e = await assign(db, LEADER, player=player)
        assert e.description == "**1.** TH17 Xeno → **Carol**"
    with refused("Base 1 is already claimed for **Carol**. <@7> or a manager can clear it."):
        await assign(db, SAM)
    await privacy.purge_user(db, STRANGER)
    assert await claims(db, war_on) == {}


async def test_the_claims_of_somebody_who_left_the_server(db, war_on):
    for position, player in ((1, CAROL), (2, None)):  # the second one as themselves
        await wr.set_caller(
            db, 1, war_on, position, player_tag=player, user_id=STRANGER, note=None, assigned_by=STRANGER
        )
    e = (await use("list", db, SAM))["embed"]
    assert e.description.split("\n") == [
        "**1.** TH17 Xeno → **Carol**",
        "**2.** TH16 Yan → somebody who isn't in this server",
    ]
    with refused("Base 1 is already claimed for **Carol**. A manager can clear it."):
        await assign(db, SAM)
    with refused("Base 2 is already claimed by somebody who isn't in this server. A manager can clear it."):
        await assign(db, SAM, 2)


@pytest.mark.parametrize(("command", "args"), [("assign", (2,)), ("clear", (1,)), ("list", ())])
async def test_an_answer_begins_before_discord_is_asked_who_is_here(db, war_on, monkeypatch, command, args):
    """It waits three seconds for one, and asking about everybody with a claim can take longer."""
    for position in (1, 3):
        await wr.set_caller(
            db, 1, war_on, position, player_tag=CAROL, user_id=STRANGER, note=None, assigned_by=SAM
        )
    steps = []

    async def defer(self, **options):
        steps.append(("defer", options))

    async def fetch(guild, uid):
        steps.append(("asked about", uid))
        raise discord.NotFound(NS(status=404, reason="Not Found"), "Unknown Member")

    monkeypatch.setattr(Sent, "defer", defer)
    monkeypatch.setattr(FakeGuild, "chunked", False)  # its member list isn't complete
    monkeypatch.setattr(FakeGuild, "fetch_member", fetch)
    answer = await use(command, db, SAM, *args)
    assert steps == [("defer", {}), ("asked about", STRANGER)]  # in public, as the list always was
    assert "→ **Carol**" in answer["embed"].description


async def test_who_made_a_claim_and_deleted_their_data_isnt_named(db, war_on):
    await assign(db, LEADER, player=CAROL)
    await privacy.purge_user(db, LEADER)
    with refused("Base 1 is already claimed for **Carol**. A manager can clear it."):
        await assign(db, SAM)


async def test_a_player_whose_name_shows_nothing_is_their_tag(db, war_on):
    await db.execute("UPDATE war_members SET name = '\u3164' WHERE player_tag IN (?, ?)", (CAROL, XENO))
    e = await assign(db, LEADER, player=CAROL)
    assert e.description == "**1.** TH17 \\#9PQ → **\\#8PU**"
    with refused("Base 1 is already claimed for **\\#8PU**. <@7> or a manager can clear it."):
        await assign(db, SAM)


@pytest.mark.parametrize("linked", [True, False])
async def test_whoever_made_a_claim_can_clear_it(db, war_on, linked):
    if linked:
        await db.link_player(CAROL, ROBIN)
    await assign(db, LEADER, player=CAROL)
    with refused("Only the person who claimed that base (or a manager) can clear it."):
        await use("clear", db, SAM, 1)
    assert (await use("clear", db, LEADER, 1))["content"] == "Cleared 1 claim."
    assert await claims(db, war_on) == {}


async def test_a_claim_changed_meanwhile_isnt_replaced(db, war_on):
    """A leader claimed the base for Carol, then for Bob: who only saw the first claim doesn't replace
    the second."""
    by_leader = {"user_id": None, "note": None, "assigned_by": LEADER}
    await wr.set_caller(db, 1, war_on, 1, player_tag=CAROL, **by_leader)
    [seen] = await wr.get_callers(db, 1, war_on)
    assert await wr.set_caller(db, 1, war_on, 1, player_tag=BOB, **by_leader, replaces=seen)
    assert not await wr.set_caller(db, 1, war_on, 1, player_tag=ALICE, **by_leader, replaces=seen)
    assert await claims(db, war_on) == {1: (BOB, None)}


# ------------------------------------------------------------------ when a claim is over


async def test_a_claim_is_over_when_its_player_has_no_attack_left(db, war_on):
    await assign(db, LEADER, player=CAROL)
    await attacked(db, war_on, (CAROL, YAN, 1), (BOB, XENO, 2))
    with refused("Base 1 is already claimed for **Carol**. <@7> or a manager can clear it."):
        await assign(db, SAM)  # her second attack can still go there
    await db.execute("UPDATE wars SET war_type = 'cwl', attacks_per_member = 1 WHERE id = ?", (war_on,))
    e = (await use("list", db, SAM))["embed"]
    assert e.description == "**1.** TH17 Xeno ★★☆ → **Carol** · free again"
    assert e.footer.text.endswith("0 of 3 bases claimed")
    await assign(db, SAM)
    assert await claims(db, war_on) == {1: (None, SAM)}


async def test_a_claim_is_over_when_its_player_has_attacked_the_base(db, war_on):
    await assign(db, LEADER, player=CAROL, note="from the left")
    await attacked(db, war_on, (CAROL, XENO, 0))
    e = (await use("list", db, SAM))["embed"]
    assert e.description == "**1.** TH17 Xeno ☆☆☆ → **Carol** · _from the left_ · free again"
    await assign(db, SAM)
    assert await claims(db, war_on) == {1: (None, SAM)}


async def test_a_claim_without_an_account_stays(db, war_on):
    """The bot can't know which attacks are theirs."""
    await assign(db, SAM)
    await attacked(db, war_on, (CAROL, XENO, 1), (BOB, XENO, 2), (ALICE, XENO, 1))
    e = (await use("list", db, SAM))["embed"]
    assert e.description == "**1.** TH17 Xeno ★★☆ → <@6>" and "1 of 3 bases" in e.footer.text
    with refused("Base 1 is already claimed by <@6>. They or a manager can clear it."):
        await assign(db, ROBIN)


# ------------------------------------------------------------------ no war


NO_WAR = "No active war found for that clan yet (it may take a couple of minutes to appear)."


async def used_without_a_war(command, db):
    await use(command, db, ROBIN, *([1] if command == "assign" else []))


@pytest.mark.parametrize("command", ["assign", "clear", "list"])
async def test_a_private_war_log_is_why_there_is_no_war(db, hawks, command):
    await add_war(db, HAWKS)  # one from before
    await db.save_snapshot(f"clan:{HAWKS}", {"settings": {"public_war_log": False}}, "x")
    with refused(
        "**Hawks** has a private war log, so I can't see its wars. "
        "Its leader can make it public in the clan's settings in the game."
    ):
        await used_without_a_war(command, db)


@pytest.mark.parametrize("command", ["assign", "clear", "list"])
@pytest.mark.parametrize("read", [True, False])
async def test_no_war_yet(db, hawks, command, read):
    if read:
        await db.save_snapshot(f"clan:{HAWKS}", {"settings": {"public_war_log": True}}, "x")
    with refused(NO_WAR):
        await used_without_a_war(command, db)


async def test_a_private_war_log_doesnt_matter_while_a_war_is_stored(db, war_on):
    await db.save_snapshot(f"clan:{HAWKS}", {"settings": {"public_war_log": False}}, "x")
    await assign(db, ROBIN)
    assert await claims(db, war_on) == {1: (None, ROBIN)}


async def test_after_a_war_its_claims_are_over_too(db, war_on, monkeypatch):
    async def manager(interaction, scope="bot"):
        return True

    monkeypatch.setattr(war_cog, "require", manager)
    await assign(db, ROBIN)
    await db.execute("UPDATE wars SET state = 'warEnded' WHERE id = ?", (war_on,))
    for command in ("list", "clear"):
        with refused("The war against **Opp** is over, and its claims with it."):
            await used_without_a_war(command, db)
    with refused(NO_WAR):  # the next one may have begun
        await used_without_a_war("assign", db)
