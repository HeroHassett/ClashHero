from dataclasses import replace

from clashhero.repos import bases, cwl_bases


async def test_settings_default_and_save(db):
    s = await cwl_bases.get_settings(db, 1, "#C")
    assert (s.enabled, s.delivery, s.swap_every, s.only_three_starred, s.reminders) == (
        False,
        "dm",
        1,
        False,
        True,
    )
    assert (s.auto_send, s.auto_send_after_minutes, s.reuse_when_out) == (True, 180, False)
    assert s.channel_id is None
    assert await cwl_bases.enabled_guild_for(db, "#C") is None
    await cwl_bases.save_settings(db, 1, "#C", replace(s, enabled=True, delivery="both", channel_id=5), by=7)
    got = await cwl_bases.get_settings(db, 1, "#C")
    assert (got.enabled, got.delivery, got.channel_id) == (True, "both", 5)
    assert await cwl_bases.enabled_guild_for(db, "#C") == 1
    assert await cwl_bases.enabled_clan_tags(db) == {"#C"}
    await cwl_bases.save_settings(db, 1, "#C", replace(got, enabled=False), by=7)
    assert await cwl_bases.enabled_guild_for(db, "#C") is None
    assert await cwl_bases.enabled_clan_tags(db) == set()


async def test_freshness_is_per_clan_and_season(db):
    a = await bases.add_base(db, 1, "Ring", 16, added_by=7, cc_troops="2 Ice Golems")
    assert (await bases.get_base(db, a))["cc_troops"] == "2 Ice Golems"
    await bases.record_usage(db, a, "2026-12", 1, "#P1", clan_tag="#OTHER")
    assert await bases.used_this_season(db, 1, "#C", "2026-12") == set()
    await bases.record_usage(db, a, "2026-12", 2, "#P2", clan_tag="#C")
    assert await bases.used_this_season(db, 1, "#C", "2026-12") == {a}
    assert await bases.used_this_season(db, 1, "#C", "2027-01") == set()
    await bases.record_usage(db, a, "2026-12", None, None)  # an old row with no clan counts for all
    assert await bases.used_this_season(db, 1, "#OTHER2", "2026-12") == {a}


async def test_past_use_counts_and_last_used(db):
    a = await bases.add_base(db, 1, "Ring", 16, added_by=7)
    b = await bases.add_base(db, 1, "Alpha", 16, added_by=7)
    await bases.record_usage(db, a, "2026-11", 1, "#P1", clan_tag="#C")
    await bases.record_usage(db, a, "2026-12", 1, "#P1", clan_tag="#C")
    await bases.record_usage(db, b, "2026-12", 1, "#P2", clan_tag="#OTHER")
    assert await bases.past_use_counts(db, 1, "#C") == {a: 2}
    await db.execute(
        "UPDATE base_usages SET used_at = '2026-12-02 10:00:00' WHERE base_id = ? AND season_id = '2026-12'",
        (a,),
    )
    await bases.record_usage(db, a, "2026-12", 2, "#P1", clan_tag="#C")
    await db.execute("UPDATE base_usages SET used_at = '2026-12-03 10:00:00' WHERE war_round = 2")
    assert await bases.last_used(db, 1, "#C", "2026-12") == {a: "2026-12-03 10:00:00"}


async def test_round_get_or_create_is_idempotent(db):
    r = await cwl_bases.get_or_create_round(db, 1, "#C", "2026-12", 3, "#WAR", "2026-12-04T09:00:00Z")
    again = await cwl_bases.get_or_create_round(
        db, 1, "#C", "2026-12", 3, "#OTHERWAR", "2026-12-05T09:00:00Z"
    )
    assert again["id"] == r["id"]
    assert (r["war_tag"], r["locks_at"], r["prepared_at"], r["sent_at"]) == (
        "#WAR",
        "2026-12-04T09:00:00Z",
        None,
        None,
    )
    assert r["recorded_at"] is None  # set only once the round's usage is recorded
    assert (await cwl_bases.get_round(db, r["id"]))["round_no"] == 3
    assert await cwl_bases.get_round(db, 999) is None
    assert (await cwl_bases.round_for(db, 1, "#C", "2026-12", 3))["id"] == r["id"]
    assert await cwl_bases.round_for(db, 1, "#C", "2026-12", 4) is None


async def test_assignment_upsert_keeps_one_row_per_player(db):
    r = await cwl_bases.get_or_create_round(db, 1, "#C", "2026-12", 1, None, None)
    a = await bases.add_base(db, 1, "Ring", 16, added_by=7)
    first = await cwl_bases.save_assignment(
        db, r["id"], "#P1", player_name="Alpha", town_hall=16, base_id=a, reason="initial", status="draft"
    )
    second = await cwl_bases.save_assignment(db, r["id"], "#P1", status="sent", reused=1)
    assert second == first
    rows = await cwl_bases.assignments(db, r["id"])
    assert len(rows) == 1
    row = rows[0]
    assert (row["player_name"], row["base_id"], row["reason"], row["status"], row["reused"]) == (
        "Alpha",
        a,
        "initial",
        "sent",
        1,
    )
    await cwl_bases.update_assignment(db, first, status="set", three_starred=1)
    row = (await cwl_bases.assignments(db, r["id"]))[0]
    assert (row["status"], row["three_starred"]) == ("set", 1)


async def test_players_are_sorted_without_regard_to_capital_letters(db):
    r = (await cwl_bases.get_or_create_round(db, 1, "#C", "2026-12", 1, None, None))["id"]
    ring = await bases.add_base(db, 1, "Ring", 16, added_by=7)
    for i, (name, th) in enumerate((("Zed", 16), ("amy", 16), ("Bob", 16), ("carl", 17))):
        await cwl_bases.save_assignment(
            db, r, f"#P{i}", player_name=name, town_hall=th, base_id=ring, status="sent"
        )
    rows = await cwl_bases.assignments(db, r)
    assert [a["player_name"] for a in rows] == ["carl", "amy", "Bob", "Zed"]  # the highest Town Hall first
    holders = await cwl_bases.open_round_holders(db, ring)
    assert [h["player_name"] for h in holders] == ["amy", "Bob", "carl", "Zed"]


async def test_deleting_base_nulls_assignment_and_deleting_round_cascades(db):
    r = await cwl_bases.get_or_create_round(db, 1, "#C", "2026-12", 1, None, None)
    a = await bases.add_base(db, 1, "Ring", 16, added_by=7)
    await cwl_bases.save_assignment(db, r["id"], "#P1", base_id=a, status="draft")
    await bases.delete_base(db, a)
    assert (await cwl_bases.assignments(db, r["id"]))[0]["base_id"] is None
    await db.execute("DELETE FROM cwl_base_rounds WHERE id = ?", (r["id"],))
    assert await cwl_bases.assignments(db, r["id"]) == []


async def test_season_history_joins_round_numbers(db):
    r1 = await cwl_bases.get_or_create_round(db, 1, "#C", "2026-12", 1, None, None)
    r2 = await cwl_bases.get_or_create_round(db, 1, "#C", "2026-12", 2, None, None)
    other = await cwl_bases.get_or_create_round(db, 1, "#C", "2027-01", 1, None, None)
    await cwl_bases.save_assignment(db, r2["id"], "#P1", status="sent")
    await cwl_bases.save_assignment(db, r1["id"], "#P2", status="set")
    await cwl_bases.save_assignment(db, r1["id"], "#P1", status="set")
    await cwl_bases.save_assignment(db, other["id"], "#P1", status="set")
    hist = await cwl_bases.season_history(db, 1, "#C", "2026-12")
    assert [(h["round_no"], h["player_tag"]) for h in hist] == [(1, "#P1"), (1, "#P2"), (2, "#P1")]


async def test_assigned_this_season_counts_held_bases_in_earlier_rounds(db):
    ids = {n: await bases.add_base(db, 1, n, 16, added_by=7) for n in "ABCDEFGHIJ"}
    r1 = (await cwl_bases.get_or_create_round(db, 1, "#C", "2026-12", 1, None, None))["id"]
    r2 = (await cwl_bases.get_or_create_round(db, 1, "#C", "2026-12", 2, None, None))["id"]
    r3 = (await cwl_bases.get_or_create_round(db, 1, "#C", "2026-12", 3, None, None))["id"]
    for tag, name, status in (
        ("#P1", "A", "sent"),
        ("#P2", "B", "set"),
        ("#P3", "C", "kept"),
        ("#P4", "D", "draft"),  # never sent
        ("#P5", "E", "withdrawn"),
    ):
        await cwl_bases.save_assignment(db, r1, tag, base_id=ids[name], status=status)
    await cwl_bases.save_assignment(db, r1, "#P6", base_id=None, status="kept")  # unknown base
    await cwl_bases.save_assignment(db, r2, "#P1", base_id=ids["A"], status="kept")
    await cwl_bases.save_assignment(db, r2, "#P7", base_id=ids["F"], status="sent")
    await cwl_bases.save_assignment(db, r3, "#P8", base_id=ids["G"], status="sent")
    for guild, clan, season, name in (
        (1, "#D", "2026-12", "H"),
        (1, "#C", "2027-01", "I"),
        (2, "#C", "2026-12", "J"),
    ):
        other = (await cwl_bases.get_or_create_round(db, guild, clan, season, 1, None, None))["id"]
        await cwl_bases.save_assignment(db, other, "#P9", base_id=ids[name], status="sent")
    held = {name: ids[name] for name in "ABCF"}
    assert await cwl_bases.assigned_this_season(db, 1, "#C", "2026-12", before_round=3) == set(held.values())
    assert await cwl_bases.assigned_this_season(db, 1, "#C", "2026-12", before_round=2) == {
        ids["A"],
        ids["B"],
        ids["C"],
    }
    assert await cwl_bases.assigned_this_season(db, 1, "#C", "2026-12", before_round=1) == set()


async def test_removing_a_clan_turns_its_cwl_base_layouts_off_in_that_server(db):
    on = replace(cwl_bases.CwlBaseSettings(), enabled=True, channel_id=5)
    for guild, clan in ((1, "#C"), (1, "#E"), (2, "#D")):
        await db.add_guild_clan(guild, clan)
        await cwl_bases.save_settings(db, guild, clan, on, by=7)
    await db.remove_guild_clan(1, "#C")
    kept = await cwl_bases.get_settings(db, 1, "#C")
    assert not kept.enabled and kept.channel_id == 5  # the rest stays, for if it's linked again
    assert await cwl_bases.enabled_guild_for(db, "#C") is None  # free for another server
    assert await cwl_bases.enabled_clan_tags(db) == {"#E", "#D"}  # the collector stops looking
