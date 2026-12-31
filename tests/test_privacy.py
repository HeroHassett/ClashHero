import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from test_requirement_embeds import EARLY, member, missed, report, shown, text
from test_roster_flows import FakeGuild
from test_war import add_war, interaction_for

from clashhero.cogs.accounts import MAX_ACCOUNTS
from clashhero.cogs.export import member_names
from clashhero.cogs.privacy import RECORD_NAMES, Privacy
from clashhero.cogs.war import War
from clashhero.repos import autoroles, cwl_bases, push_events, ranks, requirements, war
from clashhero.repos.push_rules import SKIP, PushEvent
from clashhero.repos.requirement_report import public
from clashhero.services import privacy
from clashhero.services.emojis import EMOJIS
from clashhero.utils.fmt import player_link
from clashhero.utils.resolve import ResolveError
from clashhero.utils.seasons import game_season, season_by_id

ROOT = Path(__file__).resolve().parents[1]
POLICY = ROOT / "docs" / "privacy-policy.md"
TERMS = ROOT / "docs" / "terms-of-service.md"

NOW = datetime(2026, 11, 7, 12, tzinfo=UTC)


async def seed_guild(db, guild_id):
    await db.add_guild_clan(guild_id, "#C")
    await db.set_clan_log(guild_id, "#C", "donations", 10)
    await db.get_guild_settings(guild_id)
    await db.execute(
        "INSERT INTO rosters (guild_id, clan_tag, name, category) VALUES (?, '#C', 'R', 'cwl')", (guild_id,)
    )
    rid = await db.fetchval("SELECT id FROM rosters WHERE guild_id = ?", (guild_id,))
    await db.execute(
        "INSERT INTO roster_members (roster_id, player_tag, user_id) VALUES (?, '#P', 42)", (rid,)
    )


async def test_purge_guild_removes_everything_for_that_guild_only(db):
    await seed_guild(db, 1)
    await seed_guild(db, 2)
    report = await privacy.purge_guild(db, 1)
    assert report.total > 0
    for table in ("guild_clans", "clan_logs", "guild_settings", "rosters"):
        assert await db.fetchval(f"SELECT COUNT(*) FROM {table} WHERE guild_id = 1") == 0
        assert await db.fetchval(f"SELECT COUNT(*) FROM {table} WHERE guild_id = 2") == 1
    # cascade removed guild 1's roster members, kept guild 2's
    assert await db.fetchval("SELECT COUNT(*) FROM roster_members") == 1


async def test_purge_user(db):
    await db.link_player("#P", 42)
    await db.link_player("#Q", 7)
    await db.execute(
        "INSERT INTO legend_subscriptions (guild_id, user_id, player_tag, created_by) "
        "VALUES (1, 42, '#P', 42)"
    )
    await db.execute(
        "INSERT INTO reminders (guild_id, type, clans, duration_seconds, message, channel_id, created_by) "
        "VALUES (1, 'war', '#C', 3600, 'hi', 5, 42)"
    )
    summary = await privacy.user_data_summary(db, 42)
    assert summary["player_links"] == 1 and summary["legend_subscriptions"] == 1
    await privacy.purge_user(db, 42)
    assert await db.get_linked_tags(42) == []
    assert await db.get_linked_tags(7) == ["#Q"]
    assert await db.fetchval("SELECT COUNT(*) FROM legend_subscriptions") == 0
    # server config they created stays, but anonymised
    assert await db.fetchval("SELECT created_by FROM reminders") == 0
    assert await privacy.user_data_summary(db, 42) == {}


async def test_departures_grace_period(db):
    await seed_guild(db, 1)
    await seed_guild(db, 2)
    missing = await privacy.note_departures(db, {2}, NOW)
    assert missing == {1}
    assert await privacy.purge_departed_guilds(db, NOW + timedelta(days=1)) == []
    assert await privacy.purge_departed_guilds(db, NOW + timedelta(days=8)) == [1]
    assert await db.get_guild_clans(1) == []
    assert await db.get_guild_clans(2) == ["#C"]


async def test_rejoin_cancels_departure(db):
    await seed_guild(db, 1)
    await privacy.note_departures(db, set(), NOW)
    await privacy.note_departures(db, {1}, NOW + timedelta(days=1))
    assert await privacy.purge_departed_guilds(db, NOW + timedelta(days=30)) == []


async def _alert(db, guild_id, channel_id, user_id=42, tag="#P"):
    await db.execute(
        "INSERT INTO legend_subscriptions (guild_id, user_id, player_tag, channel_id, created_by) "
        "VALUES (?, ?, ?, ?, ?)",
        (guild_id, user_id, tag, channel_id, user_id),
    )


async def test_purge_guild_keeps_dm_alerts(db):
    """An alert sent to someone's DMs is theirs, not the server's: it outlives the server (detached
    from it); alerts posted in the server's channels go with it."""
    await _alert(db, 1, 0)  # DM, set up in server 1
    await _alert(db, 1, 55, tag="#Q")  # posted in a channel of server 1
    await _alert(db, 2, 0, tag="#R")
    await privacy.purge_guild(db, 1)
    rows = await db.fetchall(
        "SELECT guild_id, player_tag, channel_id FROM legend_subscriptions ORDER BY player_tag"
    )
    assert [tuple(r) for r in rows] == [(None, "#P", 0), (2, "#R", 0)]


async def test_alerts_set_up_in_dms_are_not_a_server(db):
    await seed_guild(db, 1)
    await _alert(db, None, 0)  # set up in DMs: no server
    assert await privacy.known_guild_ids(db) == {1}
    assert await privacy.note_departures(db, {1}, NOW) == set()
    assert await db.fetchval("SELECT COUNT(*) FROM guild_departures") == 0


async def test_removal_while_offline_is_cleared_at_startup(db):
    """Kicked while the bot was off: noticed at the next start and deleted then, as a live kick is,
    keeping the DM alerts."""
    await seed_guild(db, 1)
    await seed_guild(db, 2)
    await _alert(db, 1, 0)
    assert await privacy.settle_departures(db, {2}, NOW) == ([1], set())
    assert await db.get_guild_clans(1) == [] and await db.get_guild_clans(2) == ["#C"]
    assert await db.fetchval("SELECT COUNT(*) FROM guild_departures") == 0
    assert await db.fetchval("SELECT guild_id FROM legend_subscriptions") is None  # the DM alert stays
    assert await privacy.settle_departures(db, {2}, NOW) == ([], set())  # nothing left to do


async def test_noticed_earlier_is_cleared_at_the_next_start(db):
    """A server already waiting out the old grace period is cleared at the next start too."""
    await seed_guild(db, 1)
    await seed_guild(db, 2)
    await privacy.note_departures(db, {2}, NOW - timedelta(days=2))
    assert await privacy.settle_departures(db, {2}, NOW) == ([1], set())


async def test_most_servers_gone_at_once_waits(db):
    """Missing from most of its servers at once is more likely a wrong token or a Discord problem
    than real removals: nothing is deleted until the grace period ends."""
    for gid in (1, 2, 3):
        await seed_guild(db, gid)
    assert await privacy.settle_departures(db, {3}, NOW) == ([], {1, 2})
    assert await db.get_guild_clans(1) == ["#C"]
    assert await privacy.purge_departed_guilds(db, NOW + timedelta(days=8)) == [1, 2]
    assert await privacy.settle_departures(db, set(), NOW) == ([], {3})  # in no server at all


async def test_retention(db):
    old = (NOW - timedelta(days=500)).isoformat()
    recent = (NOW - timedelta(days=5)).isoformat()
    await db.execute(
        "INSERT INTO activity (player_tag, hour, count) VALUES ('#A', ?, 1), ('#A', ?, 1)",
        ((NOW - timedelta(days=100)).strftime("%Y-%m-%dT%H"), NOW.strftime("%Y-%m-%dT%H")),
    )
    await db.execute(
        "INSERT INTO wars (clan_tag, war_type, state, preparation_start) VALUES ('#C','random','warEnded',?),"
        " ('#C','random','warEnded',?)",
        (old, recent),
    )
    await db.execute(
        "INSERT INTO players (player_tag, name, updated_at) VALUES ('#OLD','x',?), ('#LINKED','y',?)",
        (old, old),
    )
    await db.link_player("#LINKED", 1)
    report = await privacy.purge_old_data(db, NOW)
    assert report.rows["activity"] == 1 and report.rows["wars"] == 1 and report.rows["players"] == 1
    assert await db.fetchval("SELECT COUNT(*) FROM players") == 1


async def about_page(db, **addresses):
    """/about in a copy of the bot with these addresses set."""
    from clashhero.config import Config

    sent = []

    async def send_message(**kwargs):
        sent.append(kwargs)

    config = Config("-", "-", "-", "-", Path(":memory:"), None, 60, 60, 120, 600, "INFO", **addresses)
    cog = Privacy(NS(db=db, config=config, guilds=[]))
    await cog.about.callback(cog, NS(guild_id=1, response=NS(send_message=send_message)))
    [page] = sent
    return page


async def test_about_leads_to_the_website_and_the_commands(db):
    """Also in a copy of the bot whose terms, privacy policy and support addresses aren't set."""
    site = "https://herohassett.github.io/ClashHero/"
    links = {button.label: button.url for button in (await about_page(db))["view"].children}
    assert links == {"Website": site, "All commands": f"{site}commands"}


async def test_about_says_when_the_policy_or_terms_changed(db):
    """Section 9 of both promises a notice of a change."""
    changed = max(
        datetime.strptime(re.search(r"\*\*Effective date:\*\* (.+)", document.read_text())[1], "%B %d, %Y")
        for document in (POLICY, TERMS)
    )
    ours = "https://herohassett.github.io/ClashHero/privacy-policy"
    for address, told in ((ours, True), ("https://example.com/privacy", False), ("", False)):
        page = await about_page(db, privacy_url=address)
        [text] = [f.value for f in page["embed"].fields if f.name == "Your data"]
        assert text.startswith("`/privacy mydata` · `/privacy delete`")
        notice = f"Privacy policy and terms updated {changed:%B} {changed.day}, {changed.year}"
        assert (notice in text) is told, address  # another operator has their own


def test_the_website_address_is_where_the_docs_are_published():
    from clashhero.constants import COMMANDS_URL, WEBSITE_URL

    docs = POLICY.parent
    site = dict(re.findall(r"^(url|baseurl): (\S+)$", (docs / "_config.yml").read_text(), re.MULTILINE))
    assert WEBSITE_URL == f"{site['url']}{site['baseurl']}/"
    assert (docs / f"{COMMANDS_URL.removeprefix(WEBSITE_URL)}.md").is_file()


async def test_retention_deletes_old_daily_ranks_and_promotions(db):
    """400 days before NOW is 2025-10-03."""
    for day in ("2025-10-02", "2025-10-03", "2026-11-06"):
        await db.execute("INSERT INTO legend_day_ranks VALUES ('#P', ?, 1, 5000)", (day,))
        await db.execute("INSERT INTO legend_promotions (player_tag, legend_day) VALUES ('#P', ?)", (day,))
    report = await privacy.purge_old_data(db, NOW)
    assert (report.rows["legend_day_ranks"], report.rows["legend_promotions"]) == (1, 1)
    for table in ("legend_day_ranks", "legend_promotions"):
        days = [r[0] for r in await db.fetchall(f"SELECT legend_day FROM {table} ORDER BY 1")]
        assert days == ["2025-10-03", "2026-11-06"]


async def test_retention_deletes_old_daily_rankings_when_no_new_one_comes(db):
    """Storing a ranking drops the days it makes too old; this is for when none is stored any more.
    62 days before NOW is 2026-09-06."""
    for day in ("2026-09-05", "2026-09-06", "2026-11-06"):
        await db.execute(
            "INSERT INTO legend_day_full_ranks (player_tag, legend_day, rank, trophies) "
            "VALUES ('#P', ?, 1, 5000)",
            (day,),
        )
    assert (await privacy.purge_old_data(db, NOW)).rows == {"legend_day_full_ranks": 1}
    days = [r[0] for r in await db.fetchall("SELECT legend_day FROM legend_day_full_ranks ORDER BY 1")]
    assert days == ["2026-09-06", "2026-11-06"]


async def read_country_board(db, country, days_ago, *tags):
    location = {"id": ord(country[0]), "name": country, "countryCode": country[:2].upper()}
    items = [{"tag": tag, "rank": i + 1, "trophies": 5000} for i, tag in enumerate(tags)]
    await ranks.store_country_rankings(db, location, items, NOW - timedelta(days=days_ago))


async def country_board_tags(db):
    return [r[0] for r in await db.fetchall("SELECT player_tag FROM player_country_ranks ORDER BY 1")]


async def test_retention_deletes_country_boards_the_game_stopped_publishing(db):
    await read_country_board(db, "Andorra", 31, "#A")
    await read_country_board(db, "Belize", 30, "#B")
    await read_country_board(db, "Canada", 0, "#C")
    await read_country_board(db, "Andorra", 0)  # nobody is on it any more: nothing replaces the last one
    assert await country_board_tags(db) == ["#A", "#B", "#C"]
    assert (await privacy.purge_old_data(db, NOW)).rows == {"player_country_ranks": 1}
    assert await country_board_tags(db) == ["#B", "#C"]


async def test_retention_keeps_country_boards_that_are_only_late(db):
    """The game couldn't be reached for weeks: every board is as old as the others."""
    await read_country_board(db, "Andorra", 60, "#A")
    await read_country_board(db, "Canada", 59, "#C")
    await privacy.purge_old_data(db, NOW)
    assert await country_board_tags(db) == ["#A", "#C"]


async def test_retention_forgets_roles_that_should_long_be_gone(db):
    """Nothing takes the note away when the person has left the server or the role was deleted. A
    server that updates its roles by hand may get to the others weeks later."""
    for user, due in ((1, -91), (2, -89), (3, 30)):
        when = (NOW + timedelta(days=due)).isoformat()
        await autoroles.schedule_removal(db, 5, user, 9, when)
    assert (await privacy.purge_old_data(db, NOW)).rows == {"autorole_pending_removals": 1}
    users = await db.fetchall("SELECT user_id FROM autorole_pending_removals ORDER BY user_id")
    assert [r["user_id"] for r in users] == [2, 3]


def test_record_lines_align_counts():
    from clashhero.cogs.privacy import record_lines

    assert record_lines({"flags (created by you)": 1200, "reminders (created by you)": 1}) == [
        "`    1` reminder you set up",
        "`1,200` flags you gave",
    ]
    assert record_lines({}) == []


async def mydata_page(db):
    """User 42's /privacy mydata."""
    sent = []

    async def send_message(**kw):
        sent.append(kw["embed"])

    cog = Privacy(NS(db=db))
    it = NS(user=NS(id=42), guild_id=1, response=NS(send_message=send_message))
    await cog.mydata.callback(cog, it)
    return sent[0]


async def mydata(db):
    """The fields of user 42's /privacy mydata: {heading: lines}."""
    return {f.name: f.value.split("\n") for f in (await mydata_page(db)).fields}


FOR_SERVERS = "What you set up for servers (stays there without your name if you delete your data)"


async def test_mydata_names_records_in_words(db):
    await db.link_player("#P", 42)
    event = await seed_push_event(db, 1, by=42)
    await push_events.update_event(db, event, 42, NOW, note="Good luck")
    for player, user in (("#P", 42), ("#Q", 42), ("#R", 7)):
        await db.execute(
            "INSERT INTO legend_subscriptions (guild_id, user_id, player_tag, created_by) "
            "VALUES (1, ?, ?, 42)",
            (user, player),
        )
    await cwl_bases.save_settings(db, 1, "#C", cwl_bases.CwlBaseSettings(), by=42)
    await seed_requirements(db, 1, by=42)
    fields = await mydata(db)
    assert list(fields) == ["Also stored about you", FOR_SERVERS]
    assert fields["Also stored about you"] == ["`2` ranked battle alerts"]
    assert fields[FOR_SERVERS] == [
        "`1` alert you set up",
        "`1` CWL base setup you changed last",
        "`1` push event you set up or changed last",
        "`2` push event players you added or decided about",
        "`1` clan's requirements you changed last",
        "`3` exceptions you made to clans' requirements",
    ]


async def test_mydata_of_someone_with_only_linked_accounts(db):
    await db.link_player("#P", 42)
    page = await mydata_page(db)
    assert page.description == f"**Linked Clash accounts (1)**\n[#P]({player_link('#P')})"
    assert [(f.name, f.value) for f in page.fields] == [("Also stored about you", "Nothing else stored.")]


async def test_mydata_lists_every_linked_account(db, monkeypatch):
    """As many as somebody can link, with the longest names, tags and icons there are."""
    monkeypatch.setattr(EMOJIS, "_by_name", {"th18": "<:th18:1300000000000000290>"})
    tags = [f"#{a}{b}PYLQGRJC" for a in "PYLQG" for b in "RJCUV"]
    assert len(tags) == MAX_ACCOUNTS
    for tag in tags:
        await db.link_player(tag, 42, verified=True)
        await db.store_player_row(tag, {"name": "_" * 15, "town_hall": 18}, "x")
    page = await mydata_page(db)
    heading, *lines = page.description.split("\n")
    assert heading == "**Linked Clash accounts (25)**"
    assert [line.split("`")[1] for line in lines] == tags
    assert len(page.description) <= 4096 and len(page) <= 6000


async def test_mydata_of_someone_new(db):
    page = await mydata_page(db)
    assert [(f.name, f.value) for f in page.fields] == [("Stored about you", "Nothing stored.")]
    assert "footer" not in page.to_dict()  # nothing to delete


async def test_mydata_says_how_to_delete_what_is_stored(db):
    await db.link_player("#P", 42)
    assert (await mydata_page(db)).footer.text == "Use /privacy delete to delete your data."


async def delete(db):
    """User 42's /privacy delete: its text, and the buttons with it (None without any)."""
    sent = []

    async def send_message(text, *, ephemeral, view=None):
        assert ephemeral
        sent.append((text, view))

    cog = Privacy(NS(db=db))
    await cog.delete.callback(cog, NS(client=cog.bot, user=NS(id=42), response=NS(send_message=send_message)))
    [answer] = sent
    return answer


async def test_delete_asks_first(db):
    await db.link_player("#P", 42)
    text, view = await delete(db)
    assert "can't be undone" in text and [b.label for b in view.children] == ["Delete my data", "Cancel"]


async def test_delete_with_nothing_stored_asks_nothing(db):
    await db.link_player("#P", 7)  # somebody else's
    assert await delete(db) == ("Nothing is stored about you.", None)


async def test_mydata_shows_no_name_of_a_table_it_does_not_know(db):
    await db.execute("CREATE TABLE new_feature (user_id INTEGER, created_by INTEGER)")
    await db.execute("CREATE TABLE new_feature_2 (created_by INTEGER)")
    await db.execute("INSERT INTO new_feature VALUES (42, 42), (42, 7), (7, 42)")
    await db.execute("INSERT INTO new_feature_2 VALUES (42)")
    assert await mydata(db) == {
        "Stored about you": ["`2` other records"],
        FOR_SERVERS: ["`2` other settings"],
    }


async def test_every_record_about_someone_has_words(db):
    """For a new table: give what it stores a name in RECORD_NAMES (cogs/privacy.py)."""
    keys = set()
    for table, about, made in await privacy.people_tables(db):
        keys |= {table} if about else set()
        keys |= {table + privacy.MADE_BY} if made else set()
    assert keys - {"player_links"} == set(RECORD_NAMES)  # linked accounts have their own list


async def test_a_record_that_names_someone_twice_counts_once(db):
    """An event they created and edited, an alert they set up for themselves and a target they
    claimed: the same count in /privacy mydata and after /privacy delete."""
    event = await seed_push_event(db, 1, by=42)  # with two players
    await push_events.update_event(db, event, 42, NOW, note="Good luck")
    await db.execute(
        "INSERT INTO legend_subscriptions (guild_id, user_id, player_tag, created_by) "
        "VALUES (1, 42, '#P', 42)"
    )
    war = await db.execute(
        "INSERT INTO wars (clan_tag, war_type, state, preparation_start) "
        "VALUES ('#C', 'random', 'inWar', 'x')"
    )
    await db.execute(
        "INSERT INTO war_calls (guild_id, war_id, position, user_id, assigned_by) "
        "VALUES (1, ?, 1, 42, 42), (1, ?, 2, NULL, 42)",
        (war, war),
    )
    summary = await privacy.user_data_summary(db, 42)
    assert summary == {
        "legend_subscriptions": 1,
        "war_calls": 1,
        "push_event_players (created by you)": 2,
        "push_events (created by you)": 1,
        "war_calls (created by you)": 1,
    }
    assert (await privacy.purge_user(db, 42)).total == sum(summary.values()) == 6
    assert tuple(await db.fetchone("SELECT created_by, updated_by FROM push_events")) == (0, 0)


def test_account_line(monkeypatch):
    from clashhero.cogs.privacy import account_line, fit_lines

    row = {"player_tag": "#P", "name": "Ann", "town_hall": 16, "verified": 1}
    assert account_line(row) == f"[Ann]({player_link('#P')}) `#P` · ✅ verified"
    monkeypatch.setattr(EMOJIS, "_by_name", {"th16": "<:th16:1>"})
    assert account_line({**row, "verified": 0}) == f"<:th16:1> [Ann]({player_link('#P')}) `#P`"
    assert account_line({**row, "name": None, "town_hall": None}).startswith(f"[#P]({player_link('#P')}) ·")
    fitted = fit_lines([f"line {i:03}" for i in range(300)], 100)
    assert len(fitted) <= 100 and fitted.endswith("more") and fitted.startswith("line 000\n")


async def seed_cwl_bases(db, guild_id, *, locks_at, clan="#C", round_no=1, tag="#P1"):
    base = await db.execute(
        "INSERT INTO war_bases (guild_id, name, town_hall, added_by) VALUES (?, ?, 16, 7)",
        (guild_id, f"Ring{guild_id}{round_no}"),
    )
    rid = await db.execute(
        "INSERT INTO cwl_base_rounds (guild_id, clan_tag, season_id, round_no, locks_at, prepared_at) "
        "VALUES (?, ?, '2026-11', ?, ?, ?)",
        (guild_id, clan, round_no, locks_at, locks_at),
    )
    await db.execute(
        "INSERT INTO cwl_base_assignments (round_id, player_tag, base_id, status) VALUES (?, ?, ?, 'sent')",
        (rid, tag, base),
    )
    return rid, base


async def test_retention_deletes_old_base_rounds(db):
    assert await db.fetchval("PRAGMA foreign_keys") == 1  # the cascade below is real
    old = (NOW - timedelta(days=500)).isoformat()
    recent = (NOW - timedelta(days=5)).isoformat()
    old_round, old_base = await seed_cwl_bases(db, 1, locks_at=old, round_no=1)
    recent_round, recent_base = await seed_cwl_bases(db, 1, locks_at=recent, round_no=2, tag="#P2")
    await db.execute(  # no lock time yet: judged by when it was prepared
        "INSERT INTO cwl_base_rounds (guild_id, clan_tag, season_id, round_no, prepared_at) "
        "VALUES (1, '#C', '2026-10', 3, ?)",
        (old,),
    )
    await db.execute(
        "INSERT INTO base_usages (base_id, season_id, war_round, player_tag, clan_tag, used_at) "
        "VALUES (?, '2025-06', 1, '#P1', '#C', ?), (?, '2026-11', 2, '#P2', '#C', ?)",
        (old_base, old, recent_base, recent),
    )
    report = await privacy.purge_old_data(db, NOW)
    assert report.rows["cwl_base_rounds"] == 2 and report.rows["base_usages"] == 1
    assert [r["id"] for r in await db.fetchall("SELECT id FROM cwl_base_rounds")] == [recent_round]
    assert [r["round_id"] for r in await db.fetchall("SELECT round_id FROM cwl_base_assignments")] == [
        recent_round
    ]
    assert await db.fetchval("SELECT COUNT(*) FROM base_usages") == 1
    assert await db.fetchval("SELECT COUNT(*) FROM war_bases") == 2  # the library itself stays


async def test_purge_guild_removes_cwl_base_data(db):
    for guild in (1, 2):
        await seed_cwl_bases(db, guild, locks_at=NOW.isoformat())
        await db.execute("INSERT INTO cwl_base_settings (guild_id, clan_tag) VALUES (?, '#C')", (guild,))
    await privacy.purge_guild(db, 1)
    for table in ("cwl_base_settings", "cwl_base_rounds"):
        assert await db.fetchval(f"SELECT COUNT(*) FROM {table} WHERE guild_id = 1") == 0
        assert await db.fetchval(f"SELECT COUNT(*) FROM {table} WHERE guild_id = 2") == 1
    assert await db.fetchval("SELECT COUNT(*) FROM cwl_base_assignments") == 1


async def test_purge_user_anonymises_cwl_base_settings_updated_by(db):
    await db.execute("INSERT INTO cwl_base_settings (guild_id, clan_tag, updated_by) VALUES (1, '#C', 42)")
    await db.execute("INSERT INTO cwl_base_settings (guild_id, clan_tag, updated_by) VALUES (1, '#D', 7)")
    assert (await privacy.user_data_summary(db, 42))["cwl_base_settings (created by you)"] == 1
    report = await privacy.purge_user(db, 42)
    assert report.rows["cwl_base_settings (anonymised)"] == 1
    rows = {r["clan_tag"]: r["updated_by"] for r in await db.fetchall("SELECT * FROM cwl_base_settings")}
    assert rows == {"#C": 0, "#D": 7}  # the settings stay, no longer attributed to them
    assert await privacy.user_data_summary(db, 42) == {}


async def test_policy_says_how_long_cwl_base_settings_are_kept(db):
    """Managers can only turn CWL bases off for a clan, which keeps its settings (removing
    the clan from the server keeps them too); they go when the bot leaves the server. The policy
    says that, and promises no way for managers to delete them."""
    on = cwl_bases.CwlBaseSettings(enabled=True, channel_id=5)
    await cwl_bases.save_settings(db, 1, "#C", on, by=7)
    await cwl_bases.save_settings(db, 1, "#C", replace(on, enabled=False), by=7)
    await db.add_guild_clan(1, "#C")
    await db.remove_guild_clan(1, "#C")
    assert await db.fetchval("SELECT COUNT(*) FROM cwl_base_settings") == 1
    await privacy.purge_guild(db, 1)
    assert await db.fetchval("SELECT COUNT(*) FROM cwl_base_settings") == 0
    (row,) = [line for line in POLICY.read_text().splitlines() if line.startswith("| Settings of CWL bases")]
    kept = row.split("|")[2]
    assert "delete" not in kept and "Until the bot is removed from the server" in kept
    assert "turning the feature off keeps them" in kept


async def seed_push_event(db, guild_id, *, season="2026-10-05", by=7) -> int:
    """A push event with two players, both added by ``by``."""
    event = PushEvent(None, guild_id, "#C", season_by_id(season), 14, (), (), 10, 11)
    return await push_events.create_event(db, event, [("#P1", "Ann"), ("#P2", "Ben")], by, NOW)


async def test_retention_deletes_old_push_events(db):
    """Kept as long as the season's other records: HISTORY_DAYS (400) before NOW is 2025-10-03."""
    assert await db.fetchval("PRAGMA foreign_keys") == 1  # the cascade below is real
    await seed_push_event(db, 1, season="2025-09-08")
    kept = [await seed_push_event(db, 1, season=s) for s in ("2025-10-06", "2026-10-05")]
    report = await privacy.purge_old_data(db, NOW)
    assert report.rows["push_events"] == 1
    assert [r["id"] for r in await db.fetchall("SELECT id FROM push_events ORDER BY id")] == kept
    players = await db.fetchall("SELECT event_id FROM push_event_players ORDER BY event_id")
    assert [r["event_id"] for r in players] == [kept[0], kept[0], kept[1], kept[1]]
    # The older one's season began 400 days before Nov 10: it goes the day after.
    for day, left in ((10, kept), (11, kept[1:])):
        await privacy.purge_old_data(db, NOW.replace(day=day))
        assert [r["id"] for r in await db.fetchall("SELECT id FROM push_events ORDER BY id")] == left


async def test_the_cleanup_keeps_the_member_lists_push_events_need(db):
    """A clan's next read is compared with its last member list. Without one nobody can tell that the clan
    wasn't read for a month, and whoever is in it now passes for someone who always was."""
    await db.add_guild_clan(1, "#L")  # linked, so it's read again when the bot is back
    await seed_push_event(db, 1)  # #C isn't linked any more: no read ever replaces its list
    for key in ("clan:#C", "clan:#D", "clan:#L", "player:#P1"):
        await db.save_snapshot(key, {}, NOW.isoformat())

    async def kept(days):
        await privacy.purge_old_data(db, NOW + timedelta(days=days))
        return [r["key"] for r in await db.fetchall("SELECT key FROM snapshot_cache ORDER BY key")]

    assert await kept(30) == ["clan:#C", "clan:#D", "clan:#L", "player:#P1"]
    assert await kept(31) == ["clan:#C", "clan:#L"]
    assert await kept(180) == ["clan:#C", "clan:#L"]
    assert await kept(181) == ["clan:#L"]  # as everything cached about players nobody tracks any more


async def test_purge_guild_removes_push_events(db):
    await seed_push_event(db, 1)
    kept = await seed_push_event(db, 2)
    await privacy.purge_guild(db, 1)
    assert [e.id for e in await push_events.list_events(db)] == [kept]
    players = await db.fetchall("SELECT event_id FROM push_event_players")
    assert [r["event_id"] for r in players] == [kept, kept]


async def test_purge_user_anonymises_push_events(db):
    """The event and the decisions are the server's and stay; who made them doesn't."""
    mine, theirs = await seed_push_event(db, 1, by=42), await seed_push_event(db, 2, by=7)
    await push_events.update_event(db, theirs, 42, NOW, note="Good luck")
    await push_events.decide(db, theirs, "#P1", SKIP, "Missed CWL", 42, NOW)
    await privacy.purge_user(db, 42)
    rows = await db.fetchall("SELECT created_by, updated_by FROM push_events ORDER BY id")
    assert [tuple(r) for r in rows] == [(0, None), (7, 0)]
    rows = await db.fetchall("SELECT event_id, updated_by FROM push_event_players ORDER BY rowid")
    assert [tuple(r) for r in rows] == [(mine, 0), (mine, 0), (theirs, 0), (theirs, 7)]
    assert await privacy.user_data_summary(db, 42) == {}
    ann = (await push_events.entrants(db, theirs))[0]
    assert (ann.decision, ann.reason, ann.decided_by) == (SKIP, "Missed CWL", 0)


SEASON = game_season(NOW)
REQUIREMENT_TABLES = ("clan_requirements", "clan_requirement_skips", "clan_requirement_notes")


async def seed_requirements(db, guild_id, *, by=7):
    """A clan with rules and a leaders' channel, three accounts excused from them, and somebody its leaders
    were told about."""
    where = (db, guild_id, "#2PP")
    await db.add_guild_clan(guild_id, "#2PP")
    await requirements.save_rules(*where, {"town_hall": 17, "war_missed": 4}, by, NOW)
    await requirements.set_channel(*where, 5, by, NOW)
    for tag, what, until in (("#P1", "all", None), ("#P2", "all", SEASON.end), ("#P3", "join", None)):
        await requirements.skip(*where, [tag], what, until, by, NOW)
    await requirements.told(*where, [("#P4", f"war_missed 4 {SEASON.id}")], NOW)


async def test_purge_guild_removes_a_clans_requirements(db):
    for guild in (1, 2):
        await seed_requirements(db, guild)
    await privacy.purge_guild(db, 1)
    for table in REQUIREMENT_TABLES:
        assert {r["guild_id"] for r in await db.fetchall(f"SELECT guild_id FROM {table}")} == {2}


async def test_purge_user_anonymises_a_clans_requirements(db):
    """The rules and who is excused from them are the server's and stay, also what is about the person's own
    account; who set them up doesn't."""
    await seed_requirements(db, 1, by=42)
    await seed_requirements(db, 2, by=7)
    await db.link_player("#P1", 42)
    before = await requirements.get(db, 1, "#2PP"), await requirements.skips(db, 1, "#2PP", NOW)
    summary = await privacy.user_data_summary(db, 42)
    assert summary == {
        "clan_requirement_skips (created by you)": 3,
        "clan_requirements (created by you)": 1,
        "player_links": 1,
    }
    assert (await privacy.purge_user(db, 42)).total == sum(summary.values())
    after = await requirements.get(db, 1, "#2PP"), await requirements.skips(db, 1, "#2PP", NOW)
    assert after == (replace(before[0], updated_by=0), before[1])
    for table, column in (("clan_requirements", "updated_by"), ("clan_requirement_skips", "added_by")):
        rows = await db.fetchall(f"SELECT DISTINCT guild_id, {column} FROM {table} ORDER BY guild_id")
        assert [tuple(r) for r in rows] == [(1, 0), (2, 7)]
    assert await privacy.user_data_summary(db, 42) == {}


async def test_retention_forgets_what_leaders_were_told_and_excuses_that_ended(db):
    """60 days before NOW is 2026-09-08."""
    where = (db, 1, "#2PP")
    for tag, days in (("#P1", 61), ("#P2", 60), ("#P3", 1)):
        ago = NOW - timedelta(days=days)
        await requirements.told(*where, [(tag, "join")], ago)
        await requirements.skip(*where, [tag], "all", ago, 7, NOW - timedelta(days=80))
    await requirements.skip(*where, ["#P4"], "all", SEASON.end, 7, NOW)
    for what in ("all", "join"):  # for good, however long ago
        await requirements.skip(*where, ["#P5"], what, None, 7, NOW - timedelta(days=900))
    assert (await privacy.purge_old_data(db, NOW)).rows == {
        "clan_requirement_notes": 1,
        "clan_requirement_skips": 1,
    }
    told = await db.fetchall("SELECT player_tag FROM clan_requirement_notes ORDER BY 1")
    assert [r["player_tag"] for r in told] == ["#P2", "#P3"]
    excused = await db.fetchall("SELECT player_tag FROM clan_requirement_skips ORDER BY 1")
    assert [r["player_tag"] for r in excused] == ["#P2", "#P3", "#P4", "#P5", "#P5"]


async def test_retention_forgets_who_was_fine_with_the_leaders_and_left(db):
    """They're out of the clan's reports by then, so no manager can take it back."""
    moves = {
        "#GONE": [("join", 300), ("leave", 61)],
        "#JUSTLEFT": [("leave", 100), ("join", 99), ("leave", 59)],
        "#BACK": [("leave", 100), ("join", 99)],
        "#UNSEEN": [("leave", 100)],
        "#TOOLATE": [("leave", 100)],
        "#ALWAYS": [],
    }
    for tag, events in moves.items():
        for clan, kind, days in [*(("#2PP", *event) for event in events), ("#8QQ", "leave", 200)]:
            await db.execute(
                "INSERT INTO clan_membership_events (clan_tag, player_tag, kind, occurred_at) "
                "VALUES (?, ?, ?, ?)",
                (clan, tag, kind, (NOW - timedelta(days=days)).isoformat()),
            )
        for what in ("all", "join"):
            await requirements.skip(db, 1, "#2PP", [tag], what, None, 7, NOW - timedelta(days=299))
    # The leaders said so right after they had left. One of them has come back since, which the bot missed.
    await requirements.skip(db, 1, "#2PP", ["#UNSEEN", "#TOOLATE"], "join", None, 7, NOW - timedelta(days=99))
    await db.execute(
        "INSERT INTO players (player_tag, name, clan_tag, updated_at) VALUES ('#UNSEEN', 'Una', '#2PP', ?)",
        (NOW.isoformat(),),
    )
    assert (await privacy.purge_old_data(db, NOW)).rows == {"clan_requirement_skips": 2}
    for tag in ("#GONE", "#TOOLATE"):
        rows = await db.fetchall("SELECT what FROM clan_requirement_skips WHERE player_tag = ?", (tag,))
        assert [r["what"] for r in rows] == ["all"]


async def test_the_cleanup_keeps_what_last_seasons_report_needs(db):
    """It can be opened until the next season is over, and whoever was excused for that season still is in
    it. What the leaders were told on its first day isn't told again on its last."""
    await requirements.skip(db, 1, "#2PP", ["#P1"], "all", SEASON.end, 7, SEASON.start)
    note = ("#P2", f"war_missed 4 {SEASON.id}")
    await requirements.told(db, 1, "#2PP", [note], SEASON.start)
    await privacy.purge_old_data(db, SEASON.end)
    assert await requirements.untold(db, 1, "#2PP", [note]) == []
    await privacy.purge_old_data(db, SEASON.end + timedelta(days=28))
    assert set(await requirements.skips(db, 1, "#2PP", SEASON.end - timedelta(seconds=1))) == {"#P1"}


# What section 4 of the policy says about each table: its lines, and the tables each one covers.
HISTORY = (
    "War, raid, legend, Clan Games, season, CWL star, attack win and membership history, ranked leagues by "
    "week, and looked-up Clan War League and ranked results"
)
CWL_BASES = "Bases handed out in each CWL round, and base usage history"
PUSH_EVENTS = "Push events, with their players, decisions and posted winners"
REQUIREMENTS = "A clan's requirements, and who is excused from them"
TOLD = "Which players a clan's managers were told about because of its requirements"
ACTIVITY = "Hourly activity estimates"
PLAYERS = 'Other saved data on players (name, earlier names, levels, "last seen" and similar)'
RAID_ATTACKS = "Single attacks in Raid Weekends (who attacked which district, and the destruction)"
DAILY_TOP_200 = "The game's top 200 at the end of each day"
DAILY_RANKING = "ClashHero's daily Legend League I ranking"
LEADERBOARDS = "The game's leaderboards as last read"
COUNTRIES = "Countries and final season rankings from the game's leaderboards"
TARGET_CALLS = "Target calls (who claimed which base, and the note)"
PENDING_ROLES = "Roles waiting to be removed"
IN_THE_POLICY = {
    "Linked accounts": "player_links",
    "Alerts sent to your DMs": "legend_subscriptions legend_reminders_sent",
    "Alerts posted in a server's channels, roster signups": "legend_subscriptions legend_reminders_sent "
    "roster_members",
    TARGET_CALLS: "war_calls war_callers",
    PENDING_ROLES: "autorole_pending_removals",
    "Server settings and server-created content (rosters, flags, reminders, bases)": "guild_settings "
    "guild_clans channel_clans clan_logs server_logs live_messages autoboards autoroles autorole_settings "
    "reminders reminder_sent reminder_config rosters roster_groups flags war_bases base_settings "
    "legend_board_players",
    "Settings of CWL bases for a clan": "cwl_base_settings",
    CWL_BASES: "cwl_base_rounds cwl_base_assignments base_usages",
    "Base images": "base_images",
    PUSH_EVENTS: "push_events push_event_players",
    REQUIREMENTS: "clan_requirements clan_requirement_skips",
    TOLD: "clan_requirement_notes",
    ACTIVITY: "activity",
    HISTORY: "wars war_members war_attacks raid_seasons raid_members legend_events legend_days "
    "legend_promotions clan_games_points season_stats cwl_star_marks battle_marks cwl_lookups "
    "ranked_weeks clan_membership_events",
    RAID_ATTACKS: "raid_attacks",
    DAILY_TOP_200: "legend_day_ranks",
    DAILY_RANKING: "legend_day_full_ranks",
    LEADERBOARDS: "player_ranks player_country_ranks",
    COUNTRIES: "player_countries season_finishes",
    PLAYERS: "players player_names snapshot_cache",
}
NOT_ABOUT_PEOPLE = "clans cwl_season_leagues cwl_round_posts legend_daily_posted guild_departures"


def kept_for() -> dict[str, str]:
    """The table in section 4 of the policy: what is kept, and for how long."""
    section = POLICY.read_text().split("\n## 4. ")[1].split("\n## ")[0]
    rows = [line.strip("| ").split(" | ") for line in section.splitlines() if line.startswith("| ")]
    return dict(rows[2:])  # after the headings and the line below them


async def test_the_policy_covers_every_table(db):
    """Make sure the policy says what a new table holds and for how long, then list the table here."""
    columns = await privacy._table_columns(db)
    listed = " ".join([*IN_THE_POLICY.values(), NOT_ABOUT_PEOPLE])
    assert set(columns) == set(listed.split())
    assert set(kept_for()) == set(IN_THE_POLICY)
    people = {"player_tag", *privacy.USER_COLUMNS, *privacy.CREATOR_COLUMNS}
    assert [table for table in NOT_ABOUT_PEOPLE.split() if people & columns[table]] == []


async def test_the_policy_was_checked_for_everything_kept_about_players_and_links(db):
    """Most new facts about people go into these two tables: when a column is added, check that section
    1 of the policy covers it."""
    columns = await privacy._table_columns(db)
    assert columns["player_links"] == {"player_tag", "discord_user_id", "is_default", "verified", "linked_at"}
    assert columns["players"] == set(
        "player_tag name town_hall exp_level trophies best_trophies league war_stars attack_wins "
        "defense_wins war_opted_in clan_tag clan_role heroes_total hero_pct rushed_pct cwl_stars_total "
        "builder_hall builder_trophies builder_league last_seen updated_at".split()
    )


def test_the_policy_names_the_periods_the_clean_up_uses():
    kept = kept_for()
    assert kept[ACTIVITY] == f"{privacy.ACTIVITY_DAYS} days"
    assert kept[RAID_ATTACKS] == f"{privacy.RAID_ATTACK_DAYS} days"
    assert kept[REQUIREMENTS].endswith(f"for a season: {privacy.REQUIREMENT_DAYS} days after it ended")
    assert kept[TOLD].startswith(f"{privacy.REQUIREMENT_DAYS} days, ")
    assert privacy.HISTORY_DAYS // 30 == 13
    months = (HISTORY, CWL_BASES, PUSH_EVENTS, DAILY_TOP_200, TARGET_CALLS)
    assert [line for line in months if "About 13 months" not in kept[line]] == []
    assert kept[DAILY_RANKING] == f"{ranks.FULL_RANK_DAYS} days"
    assert f"about {privacy.COUNTRY_BOARD_DAYS} days" in kept[LEADERBOARDS]
    assert kept[PENDING_ROLES] == (  # when a moderator takes the role away, the note stays until then
        f"Until the bot removes the role, at most {privacy.PENDING_ROLE_DAYS} days after the planned date"
    )
    assert kept[PLAYERS].startswith(f"{privacy.STALE_PLAYER_DAYS} days after")
    assert privacy.DEPARTURE_GRACE_DAYS == 7 and "waits about a week" in " ".join(POLICY.read_text().split())


def test_the_log_has_a_fixed_size_as_the_policy_says():
    assert "It has a fixed size" in POLICY.read_text()
    compose = (ROOT / "docker-compose.yml").read_text()
    assert "max-size:" in compose and "max-file:" in compose


async def test_target_calls_can_be_cleared_while_the_war_is_on_as_the_policy_says(db):
    await db.add_guild_clan(1, "#C")
    war_id = await add_war(db, state="warEnded")
    cog, interaction, _ = interaction_for(db)  # user 5, who claimed base 2
    await war.set_caller(db, 1, war_id, 2, player_tag="#A", user_id=5, note=None, assigned_by=5)
    with pytest.raises(ResolveError, match="is over, and its claims with it"):
        await War.caller_clear.callback(cog, interaction, 2)
    assert len(await war.get_callers(db, 1, war_id)) == 1
    await db.execute("UPDATE wars SET state = 'inWar'")
    await War.caller_clear.callback(cog, interaction, 2)
    assert await war.get_callers(db, 1, war_id) == []
    assert "or until you or a manager clears them while the war is on," in kept_for()[TARGET_CALLS]
    assert "takes back a target call while the war is on" in " ".join(POLICY.read_text().split())


async def test_countries_and_final_rankings_stay_as_the_policy_says(db):
    """They have no end date: a player's flag and past finishes stay on their cards. Nothing keeps a
    player out who was deleted on request."""
    await db.execute("INSERT INTO player_countries VALUES ('#P', 'US', 'United States', '2020-01-01')")
    await db.execute("INSERT INTO season_finishes VALUES ('v2-2020-01-01T05:00:00Z', '#P', 7, 6000)")
    await privacy.purge_old_data(db, NOW)
    for table in ("player_countries", "season_finishes"):
        assert await db.fetchval(f"SELECT COUNT(*) FROM {table}") == 1
    assert kept_for()[COUNTRIES].startswith("No end date.")
    assert "the bot saves them again" in kept_for()[COUNTRIES]


def policy_text() -> str:
    """The policy on one line, for sentences that go over several."""
    return " ".join(POLICY.read_text().split())


async def test_a_clans_requirements_are_kept_as_long_as_the_policy_says(db):
    """Taking the clan off the server keeps them, so that nobody has to type them again; the bot forgets only
    where to post. Deleting them takes everything with it."""
    await seed_requirements(db, 1)
    await db.remove_guild_clan(1, "#2PP")
    there = await requirements.get(db, 1, "#2PP")
    assert (there.rules, there.channel_id) == ({"town_hall": 17, "war_missed": 4}, None)
    assert len(await requirements.skips(db, 1, "#2PP", NOW)) == 3
    await requirements.delete(db, 1, "#2PP")
    for table in REQUIREMENT_TABLES:
        assert await db.fetchval(f"SELECT COUNT(*) FROM {table}") == 0
    kept = kept_for()
    assert kept[REQUIREMENTS].startswith(
        "Until the server's managers delete them or the bot is removed from the server (taking the clan off "
        "the server keeps them, in case it's added again)."
    )
    assert "or until the server's managers delete the requirements" in kept[TOLD]


def test_a_report_for_everyone_leaves_out_what_the_policy_says():
    """The one that a manager posts, and those in a channel that everyone can read."""
    full = report(
        {"war_missed": 4, "strikes": 3},
        member("Alice", strikes=3),
        member("Bob", banned=True),
        member("Cara", wars=missed(4)),
        member("Dan", wars=missed(4)),
        skips=[requirements.Skip("#DAN", "all", None, EARLY)],
    )

    def named(rep):
        return [name for name in ("Alice", "Bob", "Cara", "Dan") if name in text(shown(rep))]

    assert named(full) == ["Alice", "Bob", "Cara", "Dan"] and named(public(full)) == ["Cara"]
    assert "Such a post leaves out bans, strikes and who is excused." in policy_text()


async def test_downloads_only_name_people_of_the_server_as_the_policy_says():
    """Links count in every server, and anyone can add any clan to a server of theirs."""
    assert await member_names(FakeGuild(without=[42]), [7, 42]) == {7: "user7"}
    says = "name the Discord user linked to an account only if that person is in the server"
    assert f"its lists and downloads {says}" in policy_text()


async def test_linked_accounts_stay_when_the_bot_leaves_as_the_policy_says(db):
    """They are the person's, not the server's, and no table says where a link was made."""
    await seed_guild(db, 1)
    await db.link_player("#P", 42)
    await privacy.purge_guild(db, 1)
    assert [r["player_tag"] for r in await db.get_links(42)] == ["#P"]
    assert "Linked accounts and alerts sent to your DMs are kept either way" in policy_text()
    summary = policy_text().split("## Summary")[1].split("## 1.")[0]
    assert "alerts sent to your own DMs are yours, not the server's, so they stay" in summary


async def test_a_clans_own_details_stay_as_the_policy_says(db):
    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES ('#C', 'Clan', '2020-01-01')")
    await privacy.purge_old_data(db, NOW)
    assert await db.fetchval("SELECT name FROM clans") == "Clan"
    assert "only a clan's own details, such as its name, level and leagues, stay" in policy_text()


async def test_signups_from_before_the_link_stay_as_the_policy_says(db):
    """They carry the player's tag, not the Discord user who linked the account later."""
    await seed_guild(db, 1)  # signed up #P, linked to 42
    await db.execute("INSERT INTO roster_members (roster_id, player_tag) SELECT id, '#Q' FROM rosters")
    await db.link_player("#Q", 42)
    await privacy.purge_user(db, 42)
    assert [r[0] for r in await db.fetchall("SELECT player_tag FROM roster_members")] == ["#Q"]
    assert "roster signups or target calls entered before the account was linked to you" in policy_text()
