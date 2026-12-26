from datetime import UTC, datetime, timedelta

import pytest
from test_roster_flows import FakeBot, FakeGuild, FakeInteraction

from clashhero.cogs import todo as todo_mod
from clashhero.cogs.todo import account_block, item_line, ping_lines, todo_pages
from clashhero.repos import todo as T
from clashhero.services.emojis import EMOJIS
from clashhero.utils.fmt import display_width
from clashhero.utils.resolve import ResolveError

NOW = datetime(2026, 11, 7, 12, tzinfo=UTC)  # Saturday: raid weekend on, Clan Games off
GAMES_NOW = datetime(2026, 11, 24, 12, tzinfo=UTC)  # Clan Games running, war/raid above are over
WAR_END = "2026-11-08T00:00:00+00:00"


async def seed(db):
    await db.execute(
        "INSERT INTO clans (clan_tag, name, updated_at) VALUES ('#C', 'Main', 'x'), ('#C2', 'Feeder', 'x')"
    )
    for clan in ("#C", "#C2"):
        await db.add_guild_clan(1, clan)
    await db.executemany(
        "INSERT INTO players (player_tag, name, town_hall, league, clan_tag, updated_at) "
        "VALUES (?, ?, ?, ?, ?, 'x')",
        [
            ("#A", "Alice", 16, "Legend I", "#C"),
            ("#B", "Bob", 15, "Legend II", "#C"),
            ("#D", "Dan", 14, "Electro League 32", "#C2"),
            ("#E", "Eve", 10, None, None),
        ],
    )

    async def war(clan, type_, per, end, members, prep):
        wid = await db.execute(
            "INSERT INTO wars (clan_tag, war_type, state, preparation_start, attacks_per_member, "
            "end_time) VALUES (?, ?, 'inWar', ?, ?, ?)",
            (clan, type_, prep, per, end),
        )
        order = 0
        for tag, opp, used in members:
            await db.execute(
                "INSERT INTO war_members (war_id, player_tag, name, town_hall, map_position, is_opponent) "
                "VALUES (?, ?, ?, 15, 1, ?)",
                (wid, tag, tag, opp),
            )
            for _ in range(used):
                order += 1
                await db.execute(
                    "INSERT INTO war_attacks (war_id, attack_order, attacker_tag, defender_tag, stars, "
                    "destruction, is_fresh, is_opponent, seen_at) VALUES (?, ?, ?, '#X', 3, 100, 1, ?, 'x')",
                    (wid, order, tag, opp),
                )

    await war("#C", "random", 2, WAR_END, [("#A", 0, 1), ("#B", 0, 2), ("#X", 1, 0)], "2026-11-06")
    await war("#C2", "cwl", 1, WAR_END, [("#D", 0, 0)], "2026-11-06")
    await war("#C3", "random", 2, "2026-11-01T00:00:00+00:00", [("#E", 0, 0)], "2026-10-30")  # stale
    await war("#C4", "random", 2, WAR_END, [("#A", 1, 0)], "2026-11-06")  # Alice as an opponent

    async def battles(tag, day, n):
        for _ in range(n):
            await db.execute(
                "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, "
                "trophies_after, occurred_at) VALUES (?, ?, 's', 'attack', 30, 5000, 'x')",
                (tag, day),
            )

    await battles("#A", "2026-11-07", 3)
    await battles("#A", "2026-11-06", 2)
    await battles("#B", "2026-11-03", 20)
    await battles("#B", "2026-11-07", 8)
    await battles("#B", "2026-11-01", 5)  # last week
    await battles("#D", "2026-11-07", 4)
    await db.execute(
        "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, trophies_after, "
        "occurred_at) VALUES ('#A', '2026-11-07', 's', 'defense', -20, 5000, 'x')"
    )

    for clan in ("#C", "#C2"):
        await db.execute(
            "INSERT INTO raid_seasons (clan_tag, start_time, end_time, state) "
            "VALUES (?, 's1', '2026-11-09T07:00:00+00:00', 'ongoing')",
            (clan,),
        )
    await db.executemany(
        "INSERT INTO raid_members (clan_tag, start_time, player_tag, name, attacks, attack_limit, loot) "
        "VALUES ('#C', 's1', ?, ?, ?, ?, 0)",
        [("#A", "Alice", 6, 6), ("#B", "Bob", 2, 5)],
    )
    await db.executemany(
        "INSERT INTO clan_games_points (games_id, player_tag, clan_tag, points, updated_at) "
        "VALUES ('2026-11', ?, '#C', ?, 'x')",
        [("#A", 4000), ("#B", 1200)],
    )


def summary(acc):
    return [(i.kind, i.label, i.done, i.total) for i in acc.items]


async def test_account_todos(db):
    await seed(db)
    accts = {a.player_tag: a for a in await T.account_todos(db, ["#A", "#B", "#D", "#E", "#Z", "#A"], NOW)}
    assert list(accts) == ["#A", "#B", "#D", "#E", "#Z"]
    assert summary(accts["#A"]) == [("war", "Main", 1, 2), ("ranked", "Legend I", 3, 8)]
    assert accts["#A"].items[1].left == 5 and accts["#A"].items[1].period == "today"
    assert accts["#A"].items[0].ends_at == datetime(2026, 11, 8, tzinfo=UTC)
    # Bob: war done; Legend II counts the week (28 of 30), raid 2 of 5
    assert summary(accts["#B"]) == [("ranked", "Legend II", 28, 30), ("raid", "Main", 2, 5)]
    assert accts["#B"].items[0].ends_at == datetime(2026, 11, 9, 5, tzinfo=UTC)
    # Dan: CWL attack left, Electro counts the week (4 of 18), tracked clan mid-raid and not raided yet
    assert summary(accts["#D"]) == [
        ("cwl", "Feeder", 0, 1),
        ("ranked", "Electro League 32", 4, 18),
        ("raid", "Feeder", 0, 5),
    ]
    assert accts["#D"].items[1].pending and not accts["#D"].all_done
    # Eve: only a stale war; unknown tag: nothing, and nobody can tell whether that's all
    assert accts["#E"].items == [] and accts["#E"].all_done
    assert (accts["#Z"].name, accts["#Z"].items, accts["#Z"].all_done) == ("#Z", [], False)
    assert not accts["#A"].all_done


async def test_clan_games_todos(db):
    await seed(db)
    accts = {a.player_tag: a for a in await T.account_todos(db, ["#A", "#B", "#D", "#E"], GAMES_NOW)}
    games = {t: [(i.done, i.total) for i in a.items if i.kind == "games"] for t, a in accts.items()}
    assert games == {"#A": [], "#B": [(1200, 4000)], "#D": [(0, 4000)], "#E": []}
    assert all(i.kind not in ("war", "cwl", "raid") for a in accts.values() for i in a.items)
    assert await T.games_items(db, {"#B": {"clan_tag": "#C"}}, NOW) == {}


@pytest.mark.parametrize(("town_hall", "listed"), [(5, []), (6, ["#F"]), (None, ["#F"])])
async def test_whoever_is_too_low_for_raids_and_clan_games_has_none_left(db, town_hall, listed):
    """Both begin at Town Hall 6."""
    await seed(db)
    account = {"#F": {"clan_tag": "#C", "town_hall": town_hall}}
    assert list(await T.raid_items(db, account, NOW)) == listed
    assert list(await T.games_items(db, account, GAMES_NOW)) == listed


async def test_whoever_takes_part_is_never_too_low(db):
    """Bob has raided and scored."""
    await seed(db)
    bob = {"#B": {"clan_tag": "#C", "town_hall": 5}}
    [raid] = (await T.raid_items(db, bob, NOW))["#B"]
    [games] = (await T.games_items(db, bob, GAMES_NOW))["#B"]
    assert (raid.left, games.done) == (3, 1200)


def test_what_ends_first_stands_first():
    """A war for another 23 hours can wait, the attacks of a day that's over in 45 minutes can't."""
    soon, late = NOW + timedelta(minutes=45), NOW + timedelta(hours=23)
    items = [T.TodoItem(kind, "", 0, 2, late) for kind in ("games", "raid", "war", "cwl")]
    items += [T.TodoItem("war", "no end known", 0, 2), T.TodoItem("ranked", "Legend I", 0, 8, soon)]
    assert [i.kind for i in T.sort_items(items)] == ["ranked", "war", "cwl", "raid", "games", "war"]


def test_ranked_item():
    assert T.ranked_item("Legend I", 8, 0, NOW) is None
    item = T.ranked_item("Legend I", 3, 40, NOW)
    assert (item.left, item.ends_at) == (5, datetime(2026, 11, 8, 5, tzinfo=UTC))
    assert T.ranked_item("Legend III", 0, 24, NOW) is None
    item = T.ranked_item("Legend III", 5, 20, NOW)
    assert (item.left, item.period, item.ends_at) == (4, "this week", datetime(2026, 11, 9, 5, tzinfo=UTC))
    item = T.ranked_item("Electro League 32", 4, 10, NOW)
    assert (item.total, item.done, item.period) == (18, 10, "this week")  # weekly cap for tier 32
    assert T.ranked_item("Wizard League 10", 1, 1, NOW) is None
    assert T.ranked_item(None, 0, 0, NOW) is None


def days_ago(n):
    return None if n is None else (NOW - timedelta(days=n)).isoformat()


def test_pick_inactive():
    def row(name, seen, joined=None):
        return {
            "player_tag": "#" + name,
            "name": name,
            "last_seen": days_ago(seen),
            "joined": days_ago(joined),
        }

    def picked(days, tracked=None):
        tracked = tracked and NOW - timedelta(days=tracked)
        return [r["name"] for r in T.pick_inactive(rows, NOW, days, tracked)]

    rows = [row("fresh", 1), row("old", 10), row("never", None), row("mid", 4), row("edge", 2.9)]
    assert picked(3) == picked(3, tracked=60) == ["never", "old", "mid"]
    assert picked(30) == picked(30, tracked=60) == ["never"]
    # Somebody who joined and was never seen since counts from that day.
    rows += [row("new", None, joined=1), row("newer", None, joined=5)]
    assert picked(3, tracked=60) == ["never", "newer", "old", "mid"]
    # Followed for only 4 days: whoever hasn't been seen in that time.
    assert picked(30, tracked=4) == ["never", "newer", "old", "mid"]
    assert picked(30, tracked=2) == ["never", "newer", "old", "mid", "edge"]


async def test_the_members_and_when_they_joined(db):
    await db.executemany(
        "INSERT INTO players (player_tag, name, town_hall, clan_role, clan_tag, last_seen, updated_at) "
        "VALUES (?, ?, 15, 'member', ?, ?, 'x')",
        [
            ("#A", "a", "#C", (NOW - timedelta(days=5)).isoformat()),
            ("#B", "b", "#C", NOW.isoformat()),
            ("#D", "d", "#OTHER", None),
            ("#E", "e", "#C", None),
        ],
    )
    for kind, ago in (("join", 9), ("leave", 8), ("join", 7)):
        await move(db, "#A", kind, ago)
    await move(db, "#E", "join", 3, clan="#OTHER")
    rows = {r["player_tag"]: r["joined"] for r in await T.clan_member_activity(db, "#C")}
    assert rows == {"#A": days_ago(7), "#B": None, "#E": None}


def test_item_lines():
    end = datetime(2026, 11, 8, tzinfo=UTC)
    stamp = f"<t:{int(end.timestamp())}:R>"
    assert (
        item_line(T.TodoItem("war", "Main", 1, 2, end))
        == f"⚔️ **1** of 2 war attacks left in **Main** · ends {stamp}"
    )
    assert (
        item_line(T.TodoItem("cwl", "Main", 0, 1, end))
        == f"🏆 **1** of 1 CWL attack left in **Main** · ends {stamp}"
    )
    assert (
        item_line(T.TodoItem("ranked", "Legend I", 3, 8, end, "today"))
        == f"🏆 **5** of 8 attacks left today in **Legend I** · resets {stamp}"
    )
    assert item_line(T.TodoItem("ranked", "Electro League 32", 1, None, end, "today")) == (
        "🏆 **1** attack today in **Electro League 32**"
    )
    assert (
        item_line(T.TodoItem("raid", "Main", 2, 5, end))
        == f"🏰 **3** of 5 raid attacks left in **Main** · ends {stamp}"
    )
    assert (
        item_line(T.TodoItem("games", "", 1200, 4000, end))
        == f"🎯 **1,200**/4,000 Clan Games points · ends {stamp}"
    )


def test_item_lines_use_game_icons(monkeypatch):
    end = datetime(2026, 11, 8, tzinfo=UTC)
    monkeypatch.setattr(
        EMOJIS,
        "_by_name",
        {"ui_sword": "<:ui_sword:1>", "lt_legend_i": "<:lt_legend_i:2>", "th16": "<:th16:3>"},
    )
    assert item_line(T.TodoItem("war", "Main", 1, 2, end)).startswith("<:ui_sword:1> **1** of 2")
    assert item_line(T.TodoItem("ranked", "Legend I", 3, 8, end, "today")).startswith(
        "<:lt_legend_i:2> **5**"
    )
    [head] = account_block(T.AccountTodo("#A", "Alice", 16, []))
    assert head.startswith("<:th16:3> **[Alice](")


def test_account_blocks():
    end = datetime(2026, 11, 8, tzinfo=UTC)
    link = "https://link.clashofclans.com/?action=OpenPlayerProfile&tag=A"
    assert account_block(T.AccountTodo("#A", "Alice", 16, [])) == [
        f"TH16 **[Alice]({link})** (#A) · ✅ All done"
    ]
    war = T.TodoItem("war", "Main", 1, 2, end)
    block = account_block(T.AccountTodo("#A", "Al_ice", None, [war]))
    assert block[0] == "**[Al\\_ice](" + link + ")** (#A)"
    assert block[1].startswith("⚔️ **1** of 2 war attacks")


def test_todo_pages_put_pending_accounts_first_and_split():
    end = datetime(2026, 11, 8, tzinfo=UTC)
    done = T.AccountTodo("#D", "Done", 15, [])
    maybe = T.AccountTodo("#M", "Maybe", 15, [], ("clan",))
    busy = T.AccountTodo("#B", "Busy", 16, [T.TodoItem("war", "Main", 0, 2, end)])
    [page] = todo_pages([done, maybe, busy])
    assert page.index("Busy") < page.index("Done") < page.index("Maybe") and "\n\n" in page
    many = [
        T.AccountTodo(f"#{i}", f"Player {i}", 16, [T.TodoItem("war", "Main", 0, 2, end)]) for i in range(40)
    ]
    pages = todo_pages(many, 1000)
    assert len(pages) > 1 and all(len(p) <= 1000 for p in pages)
    assert sum(p.count("**[Player") for p in pages) == 40


def test_ping_lines():
    """A name is only a name, and one that shows nothing gives way to the tag."""
    names = {"#A": "a_1", "#B": "@everyone", "#C": "c", "#D": "\u3164", "#E": "e"}
    rows = [{"player_tag": t, "name": n} for t, n in names.items()]
    lines, away, unlinked = ping_lines(rows, {"#A": 1, "#B": 1, "#D": 1, "#E": 2}, absent={2})
    assert lines == ["<@1> a\\_1, @\u200beveryone, #D"] and away == ["e"] and unlinked == 1


class Sent:
    def __init__(self):
        self.messages = []

    async def send_message(self, *args, **kwargs):
        self.messages.append(kwargs)

    async def send(self, *args, **kwargs):
        self.messages.append(kwargs)


async def test_todo_command(db, monkeypatch):
    from types import SimpleNamespace as NS

    await seed(db)
    for tag in ("#A", "#E"):
        await db.link_player(tag, 7)
    monkeypatch.setattr(todo_mod, "utcnow", lambda: NOW)
    sent = Sent()
    bot = NS(db=db)
    user = NS(id=7, display_name="Al", mention="<@7>")
    inter = NS(client=bot, guild_id=None, user=user, response=sent, followup=sent)
    await todo_mod.Todo.todo.callback(todo_mod.Todo(bot), inter, None)
    [msg] = sent.messages
    e = msg["embed"]
    assert e.title == "To-do · Al"
    summary, alice, eve = e.description.split("\n\n")
    assert summary == "**1** of 2 accounts with something left to do."
    assert alice.startswith("TH16 **[Alice](") and "war attacks left in **Main**" in alice
    assert eve.startswith("TH10 **[Eve](") and eve.endswith("· ✅ All done")

    user.display_name = "__mr_x__"
    await todo_mod.Todo.todo.callback(todo_mod.Todo(bot), inter, None)
    assert sent.messages[-1]["embed"].title == "To-do · \\_\\_mr\\_x\\_\\_"  # as they wrote it


async def account(db, tag, name, league=None, clan=None):
    await db.execute(
        "INSERT INTO players (player_tag, name, town_hall, league, clan_tag, updated_at) "
        "VALUES (?, ?, 16, ?, ?, 'x')",
        (tag, name, league, clan),
    )


async def private_log(db, clan):
    await db.execute(
        "INSERT INTO snapshot_cache (key, data, updated_at) VALUES (?, ?, 'x')",
        (f"clan:{clan}", '{"settings": {"public_war_log": false}}'),
    )


async def pages(db, monkeypatch, *tags, now=NOW):
    """What /todo answers somebody with these accounts: the paragraphs of each page."""
    from types import SimpleNamespace as NS

    for tag in tags:
        await db.link_player(tag, 7)
    monkeypatch.setattr(todo_mod, "utcnow", lambda: now)
    sent = Sent()
    user = NS(id=7, display_name="Al", mention="<@7>")
    inter = NS(client=NS(db=db), guild_id=None, user=user, response=sent, followup=sent)
    await todo_mod.Todo.todo.callback(todo_mod.Todo(inter.client), inter, None)
    return [m["embed"].description.split("\n\n") for m in sent.messages]


BELOW = "-# Not counted: ranked attacks below Dragon League 28 "
ELSEWHERE = "-# Not counted: wars and raids in clans ClashHero doesn't follow "
PRIVATE = (
    "-# Not counted: wars of **Main**, its war log is private. "
    "Its leader can make it public in the clan's settings in the game."
)


@pytest.mark.parametrize(
    ("league", "clan", "line"),
    [
        ("P.E.K.K.A League 23", None, BELOW + "(Fay)."),
        (None, "#X", ELSEWHERE + "(Fay)."),
        ("Unranked", "#C", PRIVATE),
    ],
)
async def test_an_account_isnt_all_done_when_something_cant_be_seen(db, monkeypatch, league, clan, line):
    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES ('#C', 'Main', 'x')")
    await db.add_guild_clan(1, "#C")
    await private_log(db, "#C")
    await account(db, "#F", "Fay", league, clan)
    [[summary, fay, small]] = await pages(db, monkeypatch, "#F")
    assert summary == "Nothing left that I can see."
    assert fay.endswith("** (#F) · nothing left that I can see") and small == line


@pytest.mark.parametrize(("league", "clan"), [(None, None), ("Unranked", "#C"), ("Legend II", None)])
async def test_an_account_is_all_done_when_everything_is_known(db, monkeypatch, league, clan):
    await db.add_guild_clan(1, "#C")
    await account(db, "#F", "Fay", league, clan)
    await db.executemany(
        "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, trophies_after, "
        "occurred_at) VALUES ('#F', '2026-11-05', 's', 'attack', 30, ?, 'x')",
        [(n,) for n in range(30)],
    )
    [[summary, fay]] = await pages(db, monkeypatch, "#F")
    assert summary == "✅ All done. Nothing left right now." and fay.endswith("(#F) · ✅ All done")


async def test_an_account_that_was_never_read_isnt_all_done(db, monkeypatch):
    [[summary, account]] = await pages(db, monkeypatch, "#Z")
    assert summary == "Nothing left that I can see."
    assert account.endswith("(#Z) · nothing left that I can see")


async def test_what_cant_be_seen_is_named_once(db, monkeypatch):
    await seed(db)
    await private_log(db, "#C")
    await account(db, "#F", "F*y", "Titan League 25", "#X")
    await account(db, "#G", "\u3164", "Witch League 16", "#Y")
    [[summary, *_, small]] = await pages(db, monkeypatch, "#A", "#B", "#F", "#G")
    assert summary == "**2** of 4 accounts with something left to do."
    assert small.splitlines() == [BELOW + "(F\\*y, #G).", ELSEWHERE + "(F\\*y, #G).", PRIVATE]


@pytest.mark.parametrize(
    ("clans", "named"),
    [(2, "**Clan 1** and **Clan 2**"), (14, "**Clan 1**, **Clan 2**, ")],
)
async def test_one_line_names_every_private_war_log(db, monkeypatch, clans, named):
    for n in range(1, clans + 1):
        await db.execute(
            "INSERT INTO clans (clan_tag, name, updated_at) VALUES (?, ?, 'x')", (f"#C{n}", f"Clan {n}")
        )
        await db.add_guild_clan(1, f"#C{n}")
        await private_log(db, f"#C{n}")
        await account(db, f"#P{n}", f"Player {n}", None, f"#C{n}")
    *_, page = await pages(db, monkeypatch, *(f"#P{n}" for n in range(1, clans + 1)))
    [small] = page[-1].splitlines()
    assert small.startswith(f"-# Not counted: wars of {named}")
    assert small.endswith(
        ", their war logs are private. Their leaders can make them public in the clan settings in the game."
    )
    assert (" and 2 more, their war logs" in small) == (clans == 14)


async def test_a_war_that_went_private_isnt_counted(db):
    """Its attacks can't be seen any more. The rounds of the Clan War League always can."""
    await seed(db)
    for clan in ("#C", "#C2"):
        await private_log(db, clan)
    items = await T.war_items(db, ["#A", "#D"], NOW)
    assert {tag: [i.kind for i in left] for tag, left in items.items()} == {"#D": ["cwl"]}


async def test_the_small_lines_end_the_last_page(db, monkeypatch):
    """Whatever room the accounts leave there."""
    tags = [f"#P{i}" for i in range(12)]
    for tag in tags:
        await account(db, tag, tag[1:], "Titan League 25")
    for limit in range(600, 900, 20):
        monkeypatch.setattr(todo_mod, "PAGE_LIMIT", limit)
        *first, last = await pages(db, monkeypatch, *tags)
        assert last[-1] == BELOW + f"({', '.join(t[1:] for t in tags)})."
        assert first and not any(part.startswith("-#") for page in first for part in page)
        assert all(len("\n\n".join(page)) <= limit for page in (*first, last))


FIRST_GAMES_DAY = datetime(2026, 11, 22, 15, tzinfo=UTC)  # they began at 08:00


def counted_from(day, who):
    day = f"<t:{int(day.timestamp())}:D>"
    return f"-# Clan Games points count from {day}, when ClashHero began to follow {who}."


@pytest.mark.parametrize(
    ("first_seen", "lines"),
    [
        ({"#F": -30, "#G": -0.3}, []),  # both before the games
        ({"#F": 0, "#G": -30}, [counted_from(FIRST_GAMES_DAY, "**Fay**")]),
        ({"#F": 0, "#G": 0.1}, [counted_from(FIRST_GAMES_DAY, "**Fay** and **Gus**")]),
        (
            {"#F": 1, "#G": 0},
            [
                counted_from(FIRST_GAMES_DAY, "**Gus**"),
                counted_from(FIRST_GAMES_DAY + timedelta(days=1), "**Fay**"),
            ],
        ),
    ],
)
async def test_clan_games_points_from_before_the_account_was_known(db, monkeypatch, first_seen, lines):
    await db.add_guild_clan(1, "#C")
    for tag, name in (("#F", "Fay"), ("#G", "Gus")):
        await account(db, tag, name, clan="#C")
        first = FIRST_GAMES_DAY + timedelta(days=first_seen[tag])
        await db.executemany(
            "INSERT INTO player_names (player_tag, name, first_seen) VALUES (?, ?, ?)",
            [(tag, name, first.isoformat()), (tag, "new " + name, (first + timedelta(days=1)).isoformat())],
        )
    [[_, *accounts]] = await pages(db, monkeypatch, "#F", "#G", now=GAMES_NOW)
    small = accounts.pop().splitlines() if lines else []
    assert small == lines and len(accounts) == 2


async def test_only_missing_clan_games_points_are_worth_a_line(db, monkeypatch):
    """Not those of an account that has all it needs, or that can't take part."""
    await db.add_guild_clan(1, "#C")
    for tag, name, clan in (("#F", "Fay", "#C"), ("#G", "Gus", None)):
        await account(db, tag, name, clan=clan)
        await db.execute(
            "INSERT INTO player_names (player_tag, name, first_seen) VALUES (?, ?, ?)",
            (tag, name, FIRST_GAMES_DAY.isoformat()),
        )
    await db.execute(
        "INSERT INTO clan_games_points (games_id, player_tag, clan_tag, points, updated_at) "
        "VALUES ('2026-11', '#F', '#C', 4000, 'x')"
    )
    [[_, *accounts]] = await pages(db, monkeypatch, "#F", "#G", now=GAMES_NOW)
    assert len(accounts) == 2 and not any("-#" in a for a in accounts)


@pytest.mark.parametrize(
    ("asked_about", "answer"),
    [
        (7, "You have no linked accounts. Use `/link create` first."),
        (20, "<@20> has no linked accounts."),
    ],
)
async def test_todo_hints_at_linking_only_for_yourself(db, asked_about, answer):
    from types import SimpleNamespace as NS

    from clashhero.cogs.todo import Todo

    you, target = (NS(id=uid, mention=f"<@{uid}>") for uid in (7, asked_about))
    with pytest.raises(ResolveError) as e:
        await Todo.todo.callback(Todo(NS(db=db)), NS(user=you), target)
    assert str(e.value) == answer


async def test_a_war_without_its_attack_count_uses_the_game_rule(db):
    for kind, prep in (("random", "2026-11-06T00:00:00+00:00"), ("cwl", "2026-11-06T01:00:00+00:00")):
        war_id = await db.execute(
            "INSERT INTO wars (clan_tag, war_type, state, preparation_start, end_time) "
            "VALUES ('#C', ?, 'inWar', ?, ?)",
            (kind, prep, WAR_END),
        )
        await db.execute(
            "INSERT INTO war_members (war_id, player_tag, name, town_hall, map_position, is_opponent) "
            "VALUES (?, '#B', 'Bob', 16, 1, 0)",
            (war_id,),
        )
    items = (await T.war_items(db, ["#B"], NOW))["#B"]
    assert sorted((i.kind, i.total) for i in items) == [("cwl", 1), ("war", 2)]


# ------------------------------------------------------------------ /inactive


async def inactive_world(db, monkeypatch, tracked, *members):
    """Clan #C, linked ``tracked`` days ago, with ``members`` (name, last seen, joined: days ago)."""

    async def allowed(interaction, scope):
        return None

    monkeypatch.setattr(todo_mod, "utcnow", lambda: NOW)
    monkeypatch.setattr(todo_mod, "require", allowed)
    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES ('#C', 'Main', 'x')")
    await db.add_guild_clan(1, "#C")
    await db.execute("UPDATE guild_clans SET added_at = ?", (days_ago(tracked),))
    for i, (name, seen, joined) in enumerate(members):
        await db.execute(
            "INSERT INTO players (player_tag, name, town_hall, clan_role, clan_tag, last_seen, updated_at) "
            "VALUES (?, ?, 17, 'coLeader', '#C', ?, 'x')",
            (f"#P{i}", name, days_ago(seen)),
        )
        if joined is not None:
            await move(db, f"#P{i}", "join", joined)


async def move(db, player, kind, ago, clan="#C"):
    await db.execute(
        "INSERT INTO clan_membership_events (clan_tag, player_tag, kind, occurred_at) VALUES (?, ?, ?, ?)",
        (clan, player, kind, days_ago(ago)),
    )


async def inactive(db, days=3, ping=False, without=()):
    """What /inactive answers: (the text with the pings, the embeds). ``without``: who isn't on the server."""
    it = FakeInteraction(FakeBot(db), guild=FakeGuild(without=without))
    await todo_mod.Todo.inactive.callback(todo_mod.Todo(it.client), it, None, days, ping)
    [(_, text, kw)] = it.response.calls
    return text, kw.get("embeds") or [kw["embed"]]


def names(embed):
    """The names in the table, and its first line."""
    head, *rows = embed.description.split("```")[1].strip().splitlines()
    return [r.split(maxsplit=head.split().index("NAME"))[-1] for r in rows], head


SINCE = f"<t:{int((NOW - timedelta(days=2)).timestamp())}:D>"  # two days ago


@pytest.mark.parametrize("days", [3, 30])
async def test_inactive_in_a_clan_followed_for_less_time(db, monkeypatch, days):
    await inactive_world(db, monkeypatch, 2, ("Ann", None, None), ("Ben", 0.5, None), ("Cay", None, 1))
    await db.link_player("#P0", 70)
    text, [embed] = await inactive(db, days, ping=True)
    assert embed.title == "Not seen yet"
    assert embed.description.startswith(
        f"**1** of 3 members not seen since {SINCE}, when ClashHero started tracking this clan.\n"
    )
    assert names(embed)[0] == ["Ann"]  # Cay only joined yesterday
    assert text.splitlines() == [f"Not seen in Main since {SINCE}:", "<@70> Ann"]


async def test_inactive_for_a_time_the_clan_was_followed(db, monkeypatch):
    await inactive_world(db, monkeypatch, 2, ("Ann", None, None), ("Ben", 0.5, None), ("Dan", 1.5, None))
    await db.link_player("#P0", 70)
    text, [embed] = await inactive(db, 1, ping=True)
    assert embed.title == "Inactive 1+ days"
    assert embed.description.startswith("**2** of 3 members not seen for **1+** days\n")
    assert names(embed) == (["Ann", "Dan"], "SEEN TH ROLE      NAME")
    assert "— means not seen since tracking began." in embed.footer.text
    assert text.splitlines() == ["Not seen in Main for 1+ days:", "<@70> Ann", "(1 more not linked)"]


async def test_inactive_names_who_isnt_on_the_server(db, monkeypatch):
    """A mention wouldn't reach them."""
    await inactive_world(db, monkeypatch, 60, ("Ann", None, None), ("Ben", None, None))
    for tag, user in (("#P0", 70), ("#P1", 71)):
        await db.link_player(tag, user)
    text, _ = await inactive(db, ping=True, without=[71])
    assert text.splitlines() == ["Not seen in Main for 3+ days:", "<@70> Ann", "Not on this server: Ben"]
    text, [_, why] = await inactive(db, ping=True, without=[70, 71])
    assert text is None
    assert why.description == (
        "❌ None of them have a linked Discord account on this server, so nobody was pinged."
    )


async def test_inactive_leaves_out_an_empty_column(db, monkeypatch):
    """With nobody on the list ever seen there would only be dashes, and a line about what they mean."""
    for tracked, days in ((60, 30), (2, 30)):
        await db.execute("DELETE FROM guild_clans")
        await db.execute("DELETE FROM players")
        await db.execute("DELETE FROM clans")
        await inactive_world(db, monkeypatch, tracked, ("Ann", None, None), ("Ben", 0.5, None))
        _, [embed] = await inactive(db, days)
        assert names(embed) == (["Ann"], "TH ROLE      NAME")
        assert embed.footer.text == "Last seen is estimated from observed activity."


@pytest.mark.parametrize("ping", [False, True])
async def test_inactive_in_a_clan_linked_today_names_nobody(db, monkeypatch, ping):
    await inactive_world(db, monkeypatch, 0.001, ("Ann", None, None), ("Ben", None, None))
    await db.link_player("#P0", 70)
    text, [embed] = await inactive(db, 3, ping)
    began = f"<t:{int((NOW - timedelta(days=0.001)).timestamp())}:R>"
    assert embed.description == (
        f"ClashHero started tracking **Main** {began}, so it can't tell yet who's inactive."
    )
    assert text is None and not embed.fields


async def test_inactive_when_everybody_was_seen(db, monkeypatch):
    await inactive_world(db, monkeypatch, 2, ("Ann", 1, None), ("Cay", None, 1))
    _, [embed] = await inactive(db, 30)
    assert embed.description == (
        f"✅ Everyone in **Main** has been seen since {SINCE}, when ClashHero started tracking this clan."
    )
    _, [embed] = await inactive(db, 2)
    assert embed.description == "✅ Everyone in **Main** has been seen in the last 2 days."


async def test_inactive_in_a_clan_that_was_taken_off_and_added_again(db, monkeypatch):
    """It was followed before, so it doesn't start from nothing."""
    await inactive_world(db, monkeypatch, 1.5, ("Ann", None, None))
    await move(db, "#X", "leave", 50)
    await move(db, "#X", "join", 40)
    _, [embed] = await inactive(db, 30)
    assert embed.title == "Not seen yet"  # nothing tells whether it was followed in these 30 days
    await move(db, "#X", "leave", 20)
    _, [embed] = await inactive(db, 30)
    assert embed.title == "Inactive 30+ days" and names(embed)[0] == ["Ann"]


async def test_inactive_rows_fit_a_small_phone(db, monkeypatch):
    """33 letters on one that is 375 points wide: the longest role beside the longest names. A Chinese
    letter is as wide as two others, so that name is shortened."""
    longest = [(letter * 15, 120, None) for letter in "W王"]
    await inactive_world(db, monkeypatch, 365, *longest, ("Ann", None, None))
    _, [embed] = await inactive(db)
    lines = embed.description.split("```")[1].strip().splitlines()
    assert lines[-2:] == [f"120d 17 Co-Leader {'W' * 15}", f"120d 17 Co-Leader {'王' * 7}…"]
    assert max(map(display_width, lines)) == 33
