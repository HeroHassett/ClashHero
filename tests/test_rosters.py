from datetime import UTC, datetime, timedelta

import discord
import pytest

from clashhero.cogs._roster_views import render_roster_embed
from clashhero.repos import rosters as repo
from clashhero.utils.fmt import clan_link, ts

NOW_SUGGEST = datetime(2026, 11, 7, tzinfo=UTC)


def roster_row(**kw):
    base = dict(min_th=None, max_th=None, min_heroes=None)
    return {**base, **kw}


def test_parse_tags_any_format():
    text = "#2PPQLRJ, 9yy8 | #2ppqlrj\nnot-a-tag #ABC #Q0L2"
    assert repo.parse_tags(text) == ["#2PPQLRJ", "#9YY8", "#Q0L2"]


def test_check_eligibility():
    r = roster_row(min_th=14, max_th=16, min_heroes=200)
    assert repo.check_eligibility(r, 13, 300).startswith("needs TH14")
    assert repo.check_eligibility(r, 17, 300).startswith("max TH16")
    assert "hero" in repo.check_eligibility(r, 15, 100)
    assert repo.check_eligibility(r, 15, 250) is None
    assert repo.check_eligibility(roster_row(), None, None) is None


def test_a_broken_rule_has_a_heading_for_several_players():
    r = roster_row(min_th=14, max_th=16, min_heroes=200)
    reasons = [repo.check_eligibility(r, *player) for player in ((13, 300), (17, 300), (15, 100))]
    assert [reason.heading for reason in reasons] == [
        "Town Hall below 14",
        "Town Hall above 16",
        "Fewer than 200 hero levels",
    ]


def m(tag, user=None, group=None):
    return {"player_tag": tag, "user_id": user, "group_id": group}


def test_ping_targets():
    members = [m("#A", 1, 10), m("#B", None, 11), m("#GONE", 3, 10)]
    clan = ["#A", "#B", "#C", "#D"]
    links = {"#A": 1, "#B": 2, "#C": 4}  # 3 has unlinked the account since signing it up
    assert repo.compute_ping_targets("unregistered", members, clan, links) == {4}
    assert repo.compute_ping_targets("missing", members, clan, links) == {3}
    assert repo.compute_ping_targets("everyone", members, clan, links) == {1, 2, 3}
    assert repo.compute_ping_targets("everyone", members, clan, links, group_id=11) == {2}


async def make(db, name="CWL", **kw):
    return await repo.create_roster(db, 1, "#C", name, **kw)


async def test_create_has_default_groups_and_clone(db):
    rid = await make(db, category="cwl", max_members=15, min_th=12)
    groups = await repo.list_groups(db, rid)
    assert [(g["name"], g["managers_only"]) for g in groups] == [
        ("Confirmed", 1),
        ("Substitutes", 1),
        ("Available all 7 days", 0),
        ("Available to sub", 0),
        ("Not participating", 0),
    ]
    assert await repo.default_group_id(db, rid) == groups[0]["id"]  # a manager's add
    assert await repo.self_group_id(db, rid) == groups[2]["id"]  # a player's own signup
    war = await make(db, "War", category="war")
    assert [(g["name"], g["managers_only"]) for g in await repo.list_groups(db, war)] == [
        ("Confirmed", 0),
        ("Substitute", 0),
    ]
    await repo.add_member(
        db, rid, "#A", user_id=1, group_id=groups[0]["id"], name="A", town_hall=15, heroes_total=1
    )
    new = await repo.clone_roster(db, rid, "CWL 2")
    clone = await repo.get_roster(db, new)
    assert (clone["min_th"], clone["max_members"], clone["category"]) == (12, 15, "cwl")
    assert [(g["name"], g["managers_only"]) for g in await repo.list_groups(db, new)] == [
        (g["name"], g["managers_only"]) for g in groups
    ]
    assert await repo.member_count(db, new) == 0


async def test_members_move_and_category_rule(db):
    a = await make(db, "A")
    b = await make(db, "B")
    await make(db, "T", category="trophy")
    gid = await repo.default_group_id(db, a)
    assert await repo.add_member(
        db, a, "#P", user_id=7, group_id=gid, name="P", town_hall=16, heroes_total=300
    )
    assert not await repo.add_member(
        db, a, "#P", user_id=None, group_id=gid, name=None, town_hall=None, heroes_total=None
    )
    assert (await repo.get_member(db, a, "#P"))["user_id"] == 7
    rosters = {r["name"]: r for r in await repo.list_rosters(db, 1)}
    other = await repo.other_roster_in_category(db, rosters["B"], "#P")
    assert other["name"] == "A"
    assert await repo.other_roster_in_category(db, rosters["B"], "#P", leaving=a) is None
    assert await repo.other_roster_in_category(db, rosters["T"], "#P") is None
    assert await repo.count_user_accounts(db, a, 7) == 1
    sub = (await repo.list_groups(db, b))[1]["id"]
    assert await repo.move_member(db, a, "#P", to_roster_id=b, group_id=sub)
    assert await repo.member_count(db, a) == 0
    rows = await repo.list_members(db, b)
    assert rows[0]["group_name"] == "Substitutes" and rows[0]["name"] == "P"
    assert rows[0]["placed_by_manager"] == 1
    assert await repo.clear_members(db, b) == 1


async def test_list_members_prefers_live_player_data_and_links(db):
    rid = await make(db)
    await db.execute(
        "INSERT INTO players (player_tag, name, town_hall, heroes_total, updated_at) "
        "VALUES ('#P', 'Live', 17, 400, 'x')"
    )
    await db.link_player("#P", 99)
    await repo.add_member(
        db, rid, "#P", user_id=None, group_id=None, name="Old", town_hall=15, heroes_total=1
    )
    row = (await repo.list_members(db, rid))[0]
    assert (row["name"], row["town_hall"], row["user_id"]) == ("Live", 17, 99)


def test_sort_and_csv_and_embed():
    rows = [
        {
            "player_tag": "#A",
            "name": "b",
            "town_hall": 15,
            "heroes_total": 200,
            "signed_up_at": "2",
            "group_id": 1,
            "group_name": "Confirmed",
            "user_id": 5,
            "trophies": 10,
        },
        {
            "player_tag": "#B",
            "name": "a",
            "town_hall": 16,
            "heroes_total": 100,
            "signed_up_at": "1",
            "group_id": 2,
            "group_name": "Substitute",
            "user_id": None,
            "trophies": 50,
        },
    ]
    assert [r["player_tag"] for r in repo.sort_members(rows, "th_heroes")] == ["#B", "#A"]
    assert [r["player_tag"] for r in repo.sort_members(rows, "heroes")] == ["#A", "#B"]
    assert [r["player_tag"] for r in repo.sort_members(rows, "signup_time")] == ["#B", "#A"]
    csv = repo.members_csv(rows, {}).decode("utf-8-sig")
    assert csv.splitlines()[0].startswith("player_tag,name") and "#B,a,16" in csv
    roster = {
        "id": 3,
        "name": "CWL",
        "clan_tag": "#C",
        "category": "cwl",
        "max_members": 15,
        "min_th": 14,
        "max_th": None,
        "min_heroes": None,
        "start_time": None,
        "end_time": None,
        "closed": 1,
        "color": None,
        "sort_by": "th",
    }
    groups = [{"id": 1, "name": "Confirmed"}, {"id": 2, "name": "Substitute"}]
    e = render_roster_embed(
        roster, groups, rows, "My Clan", discord.Color.blue(), badge_url="https://b/c.png"
    )
    assert e.title == "CWL" and e.url == clan_link("#C")
    assert e.author.name == "My Clan (#C)" and e.author.icon_url == "https://b/c.png"
    assert e.author.url == clan_link("#C")
    assert e.description.split("\n\n")[0].split("\n") == [
        "🏆 CWL · `2/15` signed up",
        "Min **TH14**",
        "🔒 **Signups are closed**",
    ]
    # the column heads, then each group: a bold header with its count, numbering restarting at 1,
    # the name last
    assert e.description.split("\n\n")[1:] == [
        "`TH   HERO TAG       ` NAME\n**Confirmed** · 1\n`15  1 200 #A        ` b",
        "**Substitute** · 1\n`16  1 100 #B        ` a",
    ]
    assert not e.fields
    assert e.footer.text == "Roster #3 · sorted by Town Hall · HERO = hero levels added up"


async def test_signup_rules_end_to_end(db):
    from types import SimpleNamespace as NS

    from clashhero.cogs import _roster_views as views

    bot = NS(db=db, coc=None, get_channel=lambda _id: None)
    guild = NS(id=1, get_role=lambda _id: None, get_member=lambda _id: None)
    me, other = NS(id=7, mention="<@7>"), NS(id=8, mention="<@8>")
    for tag, th in (("#A", 16), ("#B", 11), ("#U", 16)):
        await db.execute(
            "INSERT INTO players (player_tag, name, town_hall, heroes_total, updated_at) "
            "VALUES (?, ?, ?, 300, 'x')",
            (tag, tag[1:], th),
        )
    await db.link_player("#A", 7)
    await db.link_player("#B", 7)
    rid = await make(db, max_members=1, min_th=12, max_accounts_per_user=1)
    roster = await repo.get_roster(db, rid)

    res = await views.signup(bot, guild, roster, ["#A", "#B", "#U"], actor=me)
    assert res.added == [("A", "Available all 7 days")]
    assert any("roster is full" in e for e in res.errors)

    await repo.update_roster(db, rid, max_members=10)
    roster = await repo.get_roster(db, rid)
    res = await views.signup(bot, guild, roster, ["#B", "#U"], actor=me)
    assert res.added == []
    assert any("needs TH12" in e for e in res.errors)
    assert any("isn't linked to you" in e for e in res.errors)

    res = await views.signup(bot, guild, roster, ["#A"], actor=other)
    assert any("isn't linked to you" in e for e in res.errors)

    res = await views.signup(bot, guild, roster, ["#U"], actor=other, as_manager=True)
    assert any("not linked to a Discord user" in e for e in res.errors)

    await repo.update_roster(db, rid, closed=1)
    roster = await repo.get_roster(db, rid)
    closed = (await views.signup(bot, guild, roster, ["#A"], actor=me)).errors
    assert closed == ["**CWL** is closed: signups are locked. Ask a roster manager."]

    assert await views.opt_out(bot, guild, roster, ["#A", "#ZZZ"], actor=me) == ["A"]


def test_dynamic_item_custom_ids():
    from clashhero.cogs._roster_views import OptOutButton, RefreshButton, SignupButton

    assert SignupButton(5).custom_id == "roster:signup:5"
    assert OptOutButton(5).custom_id == "roster:optout:5"
    assert RefreshButton(5).custom_id == "roster:refresh:5"
    assert SignupButton.__discord_ui_compiled_template__.fullmatch("roster:signup:42")["id"] == "42"


# ------------------------------------------------------------------ suggestions


def fake_bot(db, channels=None):
    from types import SimpleNamespace as NS

    channels = channels or {}
    return NS(db=db, coc=None, get_channel=lambda cid: channels.get(cid), get_guild=lambda gid: None)


def fake_guild():
    from types import SimpleNamespace as NS

    return NS(id=1, get_role=lambda _id: None, get_member=lambda _id: None)


async def add_player(db, tag, th=16, heroes=300, clan="#C", last_seen=None, link=None):
    await db.execute(
        "INSERT INTO players (player_tag, name, town_hall, heroes_total, clan_tag, last_seen, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, 'x')",
        (tag, tag[1:], th, heroes, clan, last_seen),
    )
    if link:
        await db.link_player(tag, link)


async def test_suggestion_candidates_and_other_rosters(db):
    await add_player(db, "#IN", link=1)
    await add_player(db, "#SIGNED", clan="#ELSE", link=2)
    await add_player(db, "#AWAY", clan="#ELSE")
    rid = await make(db, "Main")
    other = await make(db, "Other")
    await make(db, "Trophy", category="trophy")
    gid = await repo.default_group_id(db, rid)
    await repo.add_member(
        db, rid, "#SIGNED", user_id=None, group_id=gid, name=None, town_hall=None, heroes_total=None
    )
    await repo.add_member(
        db, rid, "#GHOST", user_id=9, group_id=None, name="Ghost", town_hall=14, heroes_total=200
    )
    await repo.add_member(
        db, other, "#IN", user_id=1, group_id=None, name="In", town_hall=16, heroes_total=300
    )
    rows = {
        r["player_tag"]: r for r in await repo.suggestion_candidate_rows(db, await repo.get_roster(db, rid))
    }
    assert set(rows) == {"#SIGNED", "#GHOST"}  # not #IN: in the clan, but they didn't sign up
    assert (rows["#SIGNED"]["group_name"], rows["#SIGNED"]["user_id"]) == ("Confirmed", 2)
    assert (rows["#GHOST"]["name"], rows["#GHOST"]["town_hall"], rows["#GHOST"]["user_id"]) == (
        "Ghost",
        14,
        9,
    )
    roster = await repo.get_roster(db, rid)
    assert await repo.tags_on_other_rosters(db, roster) == {"#IN": "Other"}
    assert await repo.tags_on_other_rosters(db, {**dict(roster), "category": "trophy"}) == {}
    # who said no there may still play here, but has answered
    no = await repo.get_group_by_name(db, other, "Not participating")
    await repo.set_member_group(db, other, "#IN", no["id"], by_manager=False)
    assert await repo.tags_on_other_rosters(db, roster) == {}
    assert await repo.tags_on_other_rosters(db, roster, said_no=True) == {"#IN": "Other"}
    assert await repo.other_roster_in_category(db, roster, "#IN") is None


@pytest.mark.parametrize(
    "category,mine,theirs,same",
    [
        ("cwl", {"start": "01-01T08"}, {"start": "01-02T20"}, True),
        ("cwl", {"start": "01-01T08"}, {"start": "02-01T08"}, False),
        ("cwl", {"start": "02-01T08"}, {"start": "01-01T08"}, False),
        ("cwl", {"end": "01-01T00"}, {"start": "01-01T08"}, True),  # a deadline says it as well
        ("cwl", {"start": "02-01T08"}, {"end": "01-01T00"}, False),
        ("cwl", {"start": "02-01T08"}, {}, True),  # that one can be for any time
        ("cwl", {}, {"start": "02-01T08"}, True),  # as this one can: it's only over that doesn't count
        ("cwl", {}, {"start": "01-05T08"}, True),
        ("cwl", {}, {"start": "01-03T08"}, False),
        ("war", {"start": "01-03T18"}, {"start": "01-02T18"}, True),
        ("war", {"start": "01-03T18"}, {"start": "01-01T18"}, False),  # one war after the other
        ("trophy", {"start": "01-03T18"}, {"start": "01-01T18"}, True),
    ],
)
def test_which_rosters_are_for_the_same_time(category, mine, theirs, same):
    def row(times):
        dates = {f"{k}_time": f"2027-{v}:00:00+00:00" for k, v in times.items()}
        return {"category": category, "start_time": None, "end_time": None, **dates}

    now = datetime(2027, 1, 10, 12, tzinfo=UTC)
    assert repo.same_time(row(mine), row(theirs), now) is same


async def test_suggestion_groups_fall_back_and_create(db):
    cwl = await make(db, "CWL main")
    cwl_groups = await repo.list_groups(db, cwl)
    assert await repo.suggestion_groups(db, cwl) == (
        cwl_groups[0]["id"],
        cwl_groups[1]["id"],
    )  # "Substitutes"
    rid = await make(db, category="war")
    groups = await repo.list_groups(db, rid)
    assert await repo.suggestion_groups(db, rid) == (groups[0]["id"], groups[1]["id"])
    await repo.rename_group(db, groups[0]["id"], "Main")
    await repo.delete_group(db, groups[1]["id"])
    conf, sub = await repo.suggestion_groups(db, rid)
    assert conf == groups[0]["id"]
    assert [g["name"] for g in await repo.list_groups(db, rid)] == ["Main", "Substitute"]
    assert sub == (await repo.get_group_by_name(db, rid, "Substitute"))["id"]


async def test_not_participating_is_never_a_group_by_default(db):
    """It's an answer: only somebody who picks it gives it."""
    rid = await make(db, category="cwl")
    for g in await repo.list_groups(db, rid):
        if g["name"] != "Not participating":
            await repo.delete_group(db, g["id"])
    assert await repo.default_group_id(db, rid) is None and await repo.self_group_id(db, rid) is None
    assert await repo.find_suggestion_groups(db, rid) == (None, None)
    lineup = await repo.create_group(db, rid, "Lineup", managers_only=True)
    own = await repo.create_group(db, rid, "I can play")
    assert await repo.default_group_id(db, rid) == lineup and await repo.self_group_id(db, rid) == own
    assert await repo.find_suggestion_groups(db, rid) == (lineup, own)


async def test_apply_suggestion_end_to_end(db):
    from types import SimpleNamespace as NS

    from clashhero.cogs import _roster_views as views

    for i, tag in enumerate(("#A", "#B", "#C1", "#D", "#OLD")):
        await add_player(db, tag, th=16, link=10 + i)
    rid = await make(db, max_members=10)
    conf, sub = await repo.suggestion_groups(db, rid)
    await repo.add_member(
        db, rid, "#OLD", user_id=14, group_id=conf, name="OLD", town_hall=16, heroes_total=1
    )
    await repo.add_member(db, rid, "#B", user_id=11, group_id=sub, name="B", town_hall=16, heroes_total=1)
    await repo.add_member(db, rid, "#A", user_id=10, group_id=conf, name="A", town_hall=16, heroes_total=1)
    await repo.add_member(db, rid, "#C1", user_id=12, group_id=None, name="C1", town_hall=16, heroes_total=1)
    roster = await repo.get_roster(db, rid)
    actor = NS(id=1, mention="<@1>")

    done = await views.apply_suggestion(
        fake_bot(db), fake_guild(), roster, ["#A", "#B", "#C1"], ["#D"], actor=actor
    )
    groups = {m["player_tag"]: m["group_name"] for m in await repo.list_members(db, rid)}
    assert groups == {
        "#A": "Confirmed",  # already there: untouched
        "#B": "Confirmed",  # promoted
        "#C1": "Confirmed",
        "#OLD": "Substitutes",  # demoted, not removed
    }
    placed = {m["player_tag"]: m["placed_by_manager"] for m in await repo.list_members(db, rid)}
    assert placed == {"#A": 0, "#B": 1, "#C1": 1, "#OLD": 1}  # #A was left as it was
    assert done.counts == {"Confirmed": 3} and done.demoted == ["OLD"]
    assert done.errors == ["**D** (`#D`): no longer on the roster."]  # nobody is ever added
    again = await views.apply_suggestion(
        fake_bot(db), fake_guild(), roster, ["#A", "#B", "#C1"], ["#D"], actor=actor
    )
    assert not again.changed and again.counts == done.counts


async def test_apply_suggestion_never_moves_locked_players(db):
    from types import SimpleNamespace as NS

    from clashhero.cogs import _roster_views as views

    for i, tag in enumerate(("#A", "#KEEP", "#SUB", "#OUT")):
        await add_player(db, tag, th=16, link=10 + i)
    rid = await make(db, max_members=10)
    conf, sub = await repo.suggestion_groups(db, rid)
    for tag, gid in (("#KEEP", conf), ("#SUB", sub), ("#A", sub), ("#OUT", None)):
        await repo.add_member(
            db, rid, tag, user_id=1, group_id=gid, name=tag[1:], town_hall=16, heroes_total=1
        )
    await repo.set_locked(db, rid, "#KEEP", True)
    await repo.set_locked(db, rid, "#SUB", True)
    roster = await repo.get_roster(db, rid)
    done = await views.apply_suggestion(
        fake_bot(db), fake_guild(), roster, ["#A", "#SUB"], ["#OUT"], actor=NS(id=1, mention="<@1>")
    )
    groups = {m["player_tag"]: m["group_name"] for m in await repo.list_members(db, rid)}
    assert groups == {"#KEEP": "Confirmed", "#SUB": "Substitutes", "#A": "Confirmed", "#OUT": "Substitutes"}
    assert done.demoted == [] and done.counts == {"Confirmed": 1, "Substitutes": 1}  # as they stand now
    assert done.errors == ["**SUB** (`#SUB`): locked in Substitutes."]  # why a pick isn't in its group


def test_render_suggestion_embeds():
    from datetime import UTC, datetime

    from clashhero.cogs._roster_views import render_suggestion_embeds
    from clashhero.repos import roster_scoring as S
    from clashhero.repos.roster_weights import ScoringSetting, describe, preset_setting, set_factor

    now = datetime(2026, 11, 7, tzinfo=UTC)
    cands = [S.Candidate(f"#P{i}", f"Player`{i}", 17 - i % 3, 400, now.isoformat()) for i in range(8)]
    hist = {
        "#P0": S.History(
            cwl_attacks=4, cwl_value=3.5, cwl_triples=3, cwl_stars=11, cwl_used=4, cwl_available=4
        )
    }
    setting = ScoringSetting("cwl_first", set_factor(preset_setting("cwl_first").weights, "cwl", 50))
    ranked = S.score_candidates(cands, hist, now, setting.weights, roster_clan_tag="#C", clan_tracked=True)
    conf, subs = S.pick(ranked, 5, 2, confirmed_gid=1, substitute_gid=2)
    roster = {"name": "CWL", "clan_tag": "#C"}
    excluded = [(S.Candidate("#LOW", "Low", 12), repo.check_eligibility(roster_row(min_th=14), 12, 0))]

    def render(**kw):
        args = dict(size=5, substitutes=2, setting=setting, counts=(4, 1), seasons=["2026-10"],
                    locked_confirmed=0, color=discord.Color.blue())  # fmt: skip
        return render_suggestion_embeds(roster, ranked, excluded, **{**args, **kw})

    embeds = render()
    assert len(embeds) == 1
    e = embeds[0]
    assert e.title == "Suggested lineup · CWL"
    assert "**8** players to choose from\n4 CWL rounds and 1 war on record" in e.description
    headings = [x for x in e.description.split("\n") if x.startswith("**") and " · " in x]
    assert headings == ["**Confirmed** · 5", "**Substitutes** · 2", "**Not picked** · 1"]
    short = render(size=10, substitutes=0)[0].description  # 8 eligible for 10 places
    assert "**Confirmed** · 8 of 10" in short and "Substitutes" not in short
    rows = [x for x in e.description.split("\n") if "Player" in x]
    assert len(rows) == 8 and all(x.count("`") == 2 for x in rows)  # names can't break the boxes
    assert "locked players are already" not in e.description
    assert [f.name for f in e.fields] == ["How the score works", "Not eligible"]
    how = e.fields[0].value
    assert setting.label in how and describe(setting.weights) in how and "in CWL Oct 2026 and in wars" in how
    assert e.fields[1].value == "**Low** (`#LOW`): needs TH14+ (is TH12)."
    assert "No CWL round or war on record yet" in render(counts=(0, 0))[0].description
    assert "1 CWL round and 2 wars on record" in render(counts=(1, 2))[0].description
    over = render(size=3, locked_confirmed=4)[0].description
    assert "-# 4 locked players are already in Confirmed (size 3)" in over
    assert "locked players are already" not in render(size=3, locked_confirmed=3)[0].description
    empty = render_suggestion_embeds(
        roster, [], [], size=5, substitutes=0, setting=setting, counts=(0, 0), seasons=[],
        locked_confirmed=0, color=discord.Color.blue(),
    )  # fmt: skip
    assert empty[0].description == "Nobody has signed up yet."


def test_suggestion_footer_keeps_the_weights_for_managers():
    from clashhero.cogs._roster_views import render_suggestion_embeds
    from clashhero.repos import roster_scoring as S
    from clashhero.repos.roster_weights import describe, preset_setting

    setting = preset_setting("legends")
    ranked = S.score_candidates([S.Candidate("#A", "A", 16)], {}, NOW_SUGGEST, setting.weights,
                                roster_clan_tag="#C", clan_tracked=True)  # fmt: skip

    def how(show):
        e = render_suggestion_embeds(
            {"name": "CWL", "clan_tag": "#C"}, ranked, [], size=1, substitutes=0, setting=setting,
            counts=(0, 0), seasons=[], locked_confirmed=0, color=None, show_scoring=show,
        )  # fmt: skip
        return e[-1].fields[0].value

    assert "Legends" in how(True) and describe(setting.weights) in how(True)
    assert "Legends" not in how(False) and describe(setting.weights) not in how(False)
    assert "roster managers" in how(False)


# ------------------------------------------------------------------ auto-ping


def test_autoping_due_windows():
    from datetime import UTC, datetime

    now = datetime(2026, 11, 7, 12, tzinfo=UTC)
    r = {
        "closed": 0,
        "start_time": "2026-11-08T08:00:00+00:00",
        "end_time": "2026-11-07T15:00:00+00:00",
        "autoping_start_hours": 24,
        "autoping_end_hours": 2,
        "autoping_start_sent": None,
        "autoping_end_sent": None,
    }
    assert repo.autoping_due(r, now) == [("start", r["start_time"])]  # end window opens at 13:00
    later = now.replace(hour=13, minute=30)
    assert repo.autoping_due(r, later) == [("start", r["start_time"]), ("end", r["end_time"])]
    sent = {**r, "autoping_start_sent": r["start_time"], "autoping_end_sent": r["end_time"]}
    assert repo.autoping_due(sent, later) == []
    moved = {**sent, "end_time": "2026-11-07T14:00:00+00:00"}  # editing the time re-arms it
    assert repo.autoping_due(moved, later) == [("end", "2026-11-07T14:00:00+00:00")]
    assert repo.autoping_due(r, now.replace(hour=16)) == []  # signups have closed
    assert repo.autoping_due({**r, "closed": 1}, later) == []
    assert repo.autoping_due({"closed": 0, "start_time": None, "end_time": None}, now) == []


def test_describe_autoping_and_format_hours():
    assert repo.format_hours(1.5) == "1h30m"
    assert repo.format_hours(0.25) == "15m"
    assert repo.format_hours(24) == "24h"
    assert repo.describe_autoping({"autoping_end_hours": None, "autoping_start_hours": None}) is None
    assert repo.describe_autoping({}) is None
    text = repo.describe_autoping({"autoping_end_hours": 6, "autoping_start_hours": 0.5})
    assert text == "Auto-ping unregistered members 6h before signups close and 30m before start"


async def test_autopings_stop_with_the_clan_and_come_back_with_it(db):
    await db.add_guild_clan(1, "#C")
    await db.add_guild_clan(2, "#C")  # another server's clan stays another server's
    rid = await make(db, end_time="2026-11-08T00:00:00+00:00")
    await repo.set_autoping(db, rid, start_hours=None, end_hours=3, message=None, channel_id=55)
    await db.remove_guild_clan(1, "#C")
    assert await repo.autoping_rosters(db) == []
    await db.add_guild_clan(1, "#C")
    assert [r["id"] for r in await repo.autoping_rosters(db)] == [rid]


async def test_autoping_columns(db):
    await db.add_guild_clan(1, "#C")
    rid = await make(db, end_time="2026-11-08T00:00:00+00:00")
    await repo.set_autoping(db, rid, start_hours=None, end_hours=3, message="go", channel_id=55)
    await repo.mark_autoping_sent(db, rid, "end", "2026-11-08T00:00:00+00:00")
    row = await repo.get_roster(db, rid)
    assert (row["autoping_end_hours"], row["autoping_message"], row["autoping_channel_id"]) == (3, "go", 55)
    assert [r["id"] for r in await repo.autoping_rosters(db)] == [rid]
    await repo.set_autoping(db, rid, start_hours=None, end_hours=None, message=None, channel_id=None)
    row = await repo.get_roster(db, rid)
    assert row["autoping_end_hours"] is None and row["autoping_end_sent"] == "2026-11-08T00:00:00+00:00"
    assert await repo.autoping_rosters(db) == []
    with pytest.raises(ValueError):
        await repo.mark_autoping_sent(db, rid, "middle", "x")


def test_ping_chunks_and_embed_line():
    from clashhero.cogs._roster_views import ping_chunks

    chunks = ping_chunks("Header", range(1000, 1400), limit=200)
    assert chunks[0].startswith("Header\n<@1000>")
    assert all(len(c) <= 200 for c in chunks)
    assert sum(c.count("<@") for c in chunks) == 400
    assert ping_chunks("Only", []) == ["Only"]

    roster = {
        "id": 1,
        "name": "CWL",
        "clan_tag": "#C",
        "category": "cwl",
        "max_members": 15,
        "min_th": None,
        "max_th": None,
        "min_heroes": None,
        "start_time": None,
        "end_time": "2026-11-08T00:00:00+00:00",
        "closed": 0,
        "color": None,
        "sort_by": "th",
        "autoping_end_hours": 6,
        "autoping_start_hours": None,
    }
    now = datetime(2026, 11, 7, tzinfo=UTC)
    e = render_roster_embed(roster, [], [], None, discord.Color.blue(), now=now)
    assert "🔔 Auto-ping unregistered members 6h before signups close" in e.description


async def test_run_autopings_pings_unregistered_once(db, monkeypatch):
    from datetime import UTC, datetime
    from types import SimpleNamespace as NS

    from clashhero.cogs.rosters import Rosters
    from clashhero.services import outbox

    sent = []

    async def send(**kw):
        sent.append(kw["content"])

    channel = NS(send=send)
    await db.add_guild_clan(1, "#C")
    await add_player(db, "#SIGNED", link=1)
    await add_player(db, "#LAZY", link=2)
    await add_player(db, "#LAZY2", link=2)  # same user, one ping
    await add_player(db, "#SMALL", th=10, link=3)  # below the roster's minimum TH
    await add_player(db, "#NOLINK")
    await add_player(db, "#ELSEWHERE", clan="#X", link=4)
    rid = await make(db, min_th=14, end_time="2026-11-07T15:00:00+00:00")
    await repo.update_roster(db, rid, channel_id=77, message_id=88)
    await repo.add_member(
        db, rid, "#SIGNED", user_id=1, group_id=None, name="S", town_hall=16, heroes_total=300
    )
    await repo.set_autoping(db, rid, start_hours=None, end_hours=6, message=None, channel_id=None)

    cog = Rosters(fake_bot(db, {77: channel}))
    now = datetime(2026, 11, 7, 12, tzinfo=UTC)
    monkeypatch.setattr(outbox, "_now", lambda: now)  # nothing is posted once signups are closed
    assert await cog.run_autopings(now) == 1
    assert len(sent) == 1
    assert "Signups for **CWL** close" in sent[0] and "<@2>" in sent[0]
    assert "<@1>" not in sent[0] and "<@3>" not in sent[0] and "<@4>" not in sent[0]
    assert "https://discord.com/channels/1/77/88" in sent[0]
    assert await cog.run_autopings(now) == 0 and len(sent) == 1  # once per window

    # a new end time is a new window; a custom message is used
    await repo.update_roster(db, rid, end_time="2026-11-07T16:00:00+00:00", autoping_message="Last call!")
    assert await cog.run_autopings(now) == 1
    assert "Last call!" in sent[-1]

    # closed rosters stay quiet
    await repo.update_roster(db, rid, end_time="2026-11-07T17:00:00+00:00", closed=1)
    assert await cog.run_autopings(now) == 0 and len(sent) == 2


def test_roster_list_line():
    from clashhero.cogs.rosters import roster_list_line

    r = {
        "name": "CWL main",
        "category": "cwl",
        "clan_name": None,
        "clan_tag": "#C",
        "member_count": 3,
        "max_members": 15,
        "closed": 1,
        "end_time": None,
        "autoping_end_hours": 6,
        "guild_id": 1,
        "channel_id": None,
        "message_id": None,
    }
    assert roster_list_line(r, 5) == "` 3/15` **CWL main**\n-# #C · 🏆 CWL · 🔒 closed"  # it won't ping
    plain = {**r, "clan_name": "Clan_1", "closed": 0, "autoping_end_hours": None, "category": "esports"}
    assert roster_list_line(plain) == "`3/15` **CWL main**\n-# Clan\\_1 · 🎮 E-Sports"
    # posted, with a deadline: the name is the way to the post
    end = datetime(2026, 12, 31, 20, tzinfo=UTC)
    posted = {**plain, "name": "CWL_1", "end_time": end.isoformat(), "channel_id": 5, "message_id": 6}
    name, about = roster_list_line(posted, now=end - timedelta(days=7)).split("\n")
    assert name == "`3/15` **[CWL\\_1](https://discord.com/channels/1/5/6)**"
    assert about == f"-# Clan\\_1 · 🎮 E-Sports · closes {ts(end, 'R')}"
    assert roster_list_line(posted, now=end).endswith(" · 🔒 closed")
    pings = {**plain, "end_time": end.isoformat(), "autoping_end_hours": 6}
    assert roster_list_line(pings, now=end - timedelta(hours=7)).startswith("`3/15` **CWL main** 🔔\n")
    pinged = {**pings, "autoping_end_sent": end.isoformat()}
    assert roster_list_line(pinged, now=end - timedelta(hours=5)).startswith("`3/15` **CWL main**\n")


def test_signup_result_embeds():
    from clashhero.cogs._roster_views import SignupResult
    from clashhero.utils.style import FAILURE, SUCCESS

    ok = SignupResult(
        added=[("A", "Main"), ("B_c", "Main")],
        moved=[("C", "Subs")],
        errors=["`#X`: player not found."],
    )
    e = ok.embed("CWL")
    assert e.color == SUCCESS
    assert e.description == (
        "✅ Signed up **A**, **B\\_c** for **CWL** in **Main**.\nMoved **C** to **Subs**.\n\n"
        "Not added:\n`#X`: player not found."
    )
    one = SignupResult(errors=["This roster is closed."]).embed("CWL")
    assert one.color == FAILURE and one.description == "❌ This roster is closed." and not one.fields
    many = SignupResult(errors=["a", "b"]).embed("CWL")
    assert many.color == FAILURE and many.description == "❌ Nobody was signed up.\n\na\nb"
    assert SignupResult().embed("CWL").description == "❌ Nothing changed."


def test_roster_result_helpers():
    from clashhero.cogs import _roster_views as views
    from clashhero.utils.style import FAILURE, SUCCESS

    assert views.clip_lines(["a", "b"]) == "a\nb"
    clipped = views.clip_lines([f"line {i:03}" for i in range(300)], limit=100)
    assert len(clipped) <= 100 and clipped.endswith("more") and clipped.startswith("line 000\n")
    # An item with two lines goes as a whole, and counts once.
    assert views.clip_items(["Alice\nfirst", "Bob\nsecond", "Cara\nthird"], limit=25) == [
        "Alice\nfirst",
        "… 2 more",
    ]
    assert views.clip_items(["Alice\nfirst"], limit=25) == ["Alice\nfirst"]
    assert views.names_text(["A", "B"]) == "**A**, **B**"
    assert views.names_text([f"N{i}" for i in range(50)], limit=30) == "**N0**, **N1**, **N2**, … 47 more"
    assert views.removed_embed(["A"], "CWL").description == "✅ Removed **A** from **CWL**."
    assert views.removed_embed([], "CWL").color == FAILURE
    res = views.MoveResult(moved=["A"], unchanged=["C"], errors=["**B** (`#B`): Subs is full (15)."])
    moved = views.move_embed(res, "Subs", "Confirmed")
    assert moved.color == SUCCESS
    assert moved.description == (
        "✅ Moved **A** to **Subs** · **Confirmed**.\nAlready there: **C**."
        "\n\nNot moved:\n**B** (`#B`): Subs is full (15)."
    )
    assert views.move_embed(views.MoveResult(errors=["x"]), "Subs", None).color == FAILURE


ROSTER = {
    "id": 4,
    "name": "CWL main",
    "clan_tag": "#C",
    "category": "cwl",
    "max_members": 65,
    "min_th": 14,
    "max_th": 16,
    "min_heroes": 250,
    "start_time": "2026-11-08T08:00:00+00:00",
    "end_time": "2026-11-07T15:00:00+00:00",
    "closed": 0,
    "color": None,
    "sort_by": "th",
}


def _member(i: int, th: int = 16) -> dict:
    return {
        "player_tag": f"#P{i:03}",
        "name": f"Player_{i}",
        "town_hall": th,
        "heroes_total": 300,
        "signed_up_at": str(i),
        "group_id": 1,
        "user_id": 100000000000000000 + i,
        "trophies": 5000,
    }


def test_roster_embed_uses_game_icons(monkeypatch):
    from clashhero.services.emojis import EMOJIS

    icons = {"th14": "<:th14:14>", "th16": "<:th16:16>", "ui_heroes": "<:ui_heroes:9>"}
    icons |= {"ui_cwl_star": "<:ui_cwl_star:8>", "ui_stopwatch": "<:ui_stopwatch:7>", "res_trophy": "<:t:6>"}
    monkeypatch.setattr(EMOJIS, "_by_name", icons)
    now = datetime(2026, 11, 7, tzinfo=UTC)
    e = render_roster_embed(
        ROSTER, [{"id": 1, "name": "Confirmed"}], [_member(1)], "Clan", discord.Color.blue(), now=now
    )
    info = e.description.split("\n")
    assert info[0] == "<:ui_cwl_star:8> CWL · `1/65` signed up"
    assert info[1] == "<:th14:14>**14**–<:th16:16>**16** · <:ui_heroes:9> **250+** hero levels"
    assert info[2].startswith("<:ui_stopwatch:7> Starts <t:")
    assert info[3].startswith("<:ui_stopwatch:7> Signups ")
    # names are escaped so markdown in them can't break the line
    assert info[-1] == "<:th16:16> ` 1 300 #P001     ` Player\\_1"


def test_a_full_roster_shows_everybody_in_one_block(monkeypatch):
    from clashhero.services.emojis import EMOJIS

    monkeypatch.setattr(EMOJIS, "_by_name", {"th16": "<:th16:1234567890123456789>"})
    groups = [{"id": 1, "name": "Confirmed"}]
    big = render_roster_embed(ROSTER, groups, [_member(i) for i in range(65)], "Clan", discord.Color.blue())
    assert len(big) <= 6000 and len(big.description) <= 4096 and not big.fields
    assert all(f"#P{i:03} " in big.description for i in range(65))  # nobody dropped


def test_roster_change_embed():
    from clashhero.cogs._roster_views import change_embed

    joined = change_embed(
        ROSTER, "joined", ["A", "B_c"], "<@7>", signed_up=12, clan_name="Clan", badge_url="u"
    )
    assert joined.title == "CWL main" and joined.color == discord.Color.green()
    assert joined.description == "▲ **A**, **B\\_c** signed up\nby <@7>"
    assert joined.author.name == "Clan" and joined.author.icon_url == "u"
    assert joined.footer.text == "Roster #4 · 12/65 signed up"
    left = change_embed(ROSTER, "left", ["A"], "<@7>")
    assert left.description.startswith("▼ **A** left") and left.color == discord.Color.red()
    assert left.author.name == "#C" and left.footer.text == "Roster #4"
    moved = change_embed(ROSTER, "moved", ["A"], "<@7>", groups=["Substitute"])
    assert moved.description == "**A** moved to **Substitute**\nby <@7>"
    assert moved.color == discord.Color.blue()


# ------------------------------------------------------------------ roster scoring storage


async def test_scoring_is_stored_and_cloned(db):
    from clashhero.repos.roster_weights import PRESETS, ScoringSetting, scoring_setting, set_factor

    rid = await make(db, category="cwl")
    assert scoring_setting(await repo.get_roster(db, rid)).label == "CWL first"
    custom = ScoringSetting("cwl_first", set_factor(PRESETS["cwl_first"][1], "cwl", 50))
    await repo.set_scoring(db, rid, custom)
    stored = scoring_setting(await repo.get_roster(db, rid))
    assert stored == custom and stored.label == "Custom (from CWL first)"
    clone = await repo.get_roster(db, await repo.clone_roster(db, rid, "CWL 2"))
    assert scoring_setting(clone) == custom
    await repo.update_roster(db, rid, scoring_preset="legends", scoring_weights=None)
    assert scoring_setting(await repo.get_roster(db, rid)).label == "Legends"


async def test_set_locked(db):
    rid = await make(db, category="cwl")
    gid = (await repo.list_groups(db, rid))[0]["id"]
    await repo.add_member(db, rid, "#A", user_id=1, group_id=gid, name="A", town_hall=15, heroes_total=1)
    assert (await repo.get_member(db, rid, "#A"))["locked"] == 0
    assert await repo.set_locked(db, rid, "#A", True) is True
    assert (await repo.get_member(db, rid, "#A"))["locked"] == 1
    assert await repo.set_locked(db, rid, "#A", False) is True
    assert (await repo.get_member(db, rid, "#A"))["locked"] == 0
    assert await repo.set_locked(db, rid, "#NOPE", True) is False


async def test_find_suggestion_groups_creates_nothing(db):
    rid = await make(db, category="cwl")
    groups = {g["name"]: g["id"] for g in await repo.list_groups(db, rid)}
    assert await repo.find_suggestion_groups(db, rid) == (groups["Confirmed"], groups["Substitutes"])
    assert len(await repo.list_groups(db, rid)) == 5
    bare = await make(db, "Bare", category="war")
    for g in await repo.list_groups(db, bare):
        await repo.delete_group(db, g["id"])
    assert await repo.find_suggestion_groups(db, bare) == (None, None)
    assert await repo.list_groups(db, bare) == []
    conf, sub = await repo.suggestion_groups(db, bare)  # this one still creates them
    assert conf and sub and len(await repo.list_groups(db, bare)) == 2
