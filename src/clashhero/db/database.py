"""Async SQLite access.

Core queries live here. Feature-specific queries belong in ``clashhero/repos/<feature>.py``
as plain async functions taking a :class:`Database`; feature tables go in
``db/schema_<feature>.sql`` (loaded automatically after ``schema.sql``).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from importlib import resources
from pathlib import Path
from typing import Any, TypeVar

import aiosqlite

from clashhero.utils.ranked import trophy_order

Row = aiosqlite.Row
T = TypeVar("T")

# Data fixes that must run exactly once per database, in order. ``PRAGMA user_version`` counts how
# many have run; a fresh database runs them on empty tables. Append, never edit or reorder.
# (Idempotent fixes go in fixes.sql instead.)
ONE_TIME_FIXES = (
    # Battles stored the battle log's zero-based opponent Town Hall (18 read as 17); raise them.
    "UPDATE legend_events SET opponent_th = opponent_th + 1 WHERE opponent_th > 0",
    # CWL lineups came from the API with gaps in their map positions (1, 2, 3, 5, ... 22): number
    # each side of each war 1-N, as the game shows them (the collector stores them so since), then
    # the attacks' positions from the members. The ranks go through a table first: an UPDATE that
    # counts over the rows it is changing would see some of them already renumbered; its index keeps
    # the lookups quick (without it, a big database took hours, before the bot could start).
    "CREATE TEMP TABLE war_rank_fix AS SELECT war_id, player_tag, ROW_NUMBER() OVER "
    "(PARTITION BY war_id, is_opponent ORDER BY map_position) AS pos "
    "FROM war_members WHERE map_position IS NOT NULL",
    "CREATE UNIQUE INDEX temp.war_rank_fix_key ON war_rank_fix (war_id, player_tag)",
    "UPDATE war_members SET map_position = (SELECT f.pos FROM war_rank_fix f "
    "WHERE f.war_id = war_members.war_id AND f.player_tag = war_members.player_tag) "
    "WHERE map_position IS NOT NULL",
    "UPDATE war_attacks SET "
    "attacker_pos = COALESCE((SELECT m.map_position FROM war_members m WHERE m.war_id = "
    "war_attacks.war_id AND m.player_tag = war_attacks.attacker_tag), attacker_pos), "
    "defender_pos = COALESCE((SELECT m.map_position FROM war_members m WHERE m.war_id = "
    "war_attacks.war_id AND m.player_tag = war_attacks.defender_tag), defender_pos)",
    "DROP TABLE war_rank_fix",
    # Countries are remembered once seen in a country's top 200 (player_countries): start from the
    # rankings already stored.
    "INSERT OR IGNORE INTO player_countries (player_tag, country_code, country_name, seen_at) "
    "SELECT player_tag, country_code, country_name, fetched_at FROM player_country_ranks",
    # Legend I days stored with more battles than a day has (8 attacks and 8 defenses, 7 each on the
    # day of a promotion). A first read after a reset recorded the day's auto defenses before its last
    # real ones, so too many of them, sometimes at a cost no battle has (over 40 trophies); and guesses
    # made from a trophy change stayed next to the real battles. keep: the auto defenses there was
    # room for.
    "CREATE TEMP TABLE legend_day_fix AS SELECT e.player_tag, e.legend_day, "
    "8 - EXISTS (SELECT 1 FROM legend_promotions p WHERE p.player_tag = e.player_tag "
    "AND p.legend_day = e.legend_day) AS cap, "
    "SUM(e.kind = 'attack' AND e.battle_type IS 'legend') AS attacks, "
    "SUM(e.kind = 'defense' AND e.battle_type IS 'legend') AS defenses, "
    "SUM(e.battle_type IS 'autofill') AS fills, "
    "SUM(CASE WHEN e.battle_type IS 'autofill' THEN -e.trophies ELSE 0 END) AS cost, "
    "0 AS keep, NULL AS day_end "
    "FROM legend_events e GROUP BY e.player_tag, e.legend_day "
    "HAVING SUM(e.battle_type IN ('legend', 'autofill')) > 0",
    "CREATE UNIQUE INDEX temp.legend_day_fix_key ON legend_day_fix (player_tag, legend_day)",
    "UPDATE legend_day_fix SET keep = MIN(fills, MAX(cap - defenses, 0))",
    "UPDATE legend_day_fix SET keep = 0 WHERE cost > 40 * keep",
    "DELETE FROM legend_events WHERE battle_type IS NULL AND EXISTS (SELECT 1 FROM legend_day_fix f "
    "WHERE f.player_tag = legend_events.player_tag AND f.legend_day = legend_events.legend_day "
    "AND CASE legend_events.kind WHEN 'attack' THEN f.attacks ELSE f.defenses END >= f.cap)",
    # The auto defenses kept share what all of them cost.
    "CREATE TEMP TABLE legend_fill_fix AS SELECT e.id, f.keep, f.cost, "
    "ROW_NUMBER() OVER (PARTITION BY e.player_tag, e.legend_day ORDER BY e.id) AS n "
    "FROM legend_day_fix f JOIN legend_events e ON e.player_tag = f.player_tag "
    "AND e.legend_day = f.legend_day AND e.battle_type = 'autofill' WHERE f.keep < f.fills",
    "UPDATE legend_events SET trophies = (SELECT -(x.cost / x.keep + (x.n <= x.cost % x.keep)) "
    "FROM legend_fill_fix x WHERE x.id = legend_events.id) "
    "WHERE id IN (SELECT id FROM legend_fill_fix WHERE n <= keep)",
    "DELETE FROM legend_events WHERE id IN (SELECT id FROM legend_fill_fix WHERE n > keep)",
    "DROP TABLE legend_fill_fix",
    # Those days' ends were off too: a day ends at its start plus its battles. A day whose auto
    # defenses were right changes only if the next day began there.
    "UPDATE legend_day_fix SET day_end = (SELECT d.start_trophies + (SELECT COALESCE(SUM(e.trophies), 0) "
    "FROM legend_events e WHERE e.player_tag = d.player_tag AND e.legend_day = d.legend_day) "
    "FROM legend_days d WHERE d.player_tag = legend_day_fix.player_tag "
    "AND d.legend_day = legend_day_fix.legend_day) WHERE fills > 0",
    "UPDATE legend_day_fix SET day_end = NULL WHERE keep = fills AND (day_end IS NOT "
    "(SELECT d.start_trophies FROM legend_days d WHERE d.player_tag = legend_day_fix.player_tag "
    "AND d.legend_day = date(legend_day_fix.legend_day, '+1 day')) OR day_end IS "
    "(SELECT d.end_trophies FROM legend_days d WHERE d.player_tag = legend_day_fix.player_tag "
    "AND d.legend_day = legend_day_fix.legend_day))",
    "DELETE FROM legend_day_fix WHERE day_end IS NULL",
    "UPDATE legend_days SET end_trophies = (SELECT f.day_end FROM legend_day_fix f "
    "WHERE f.player_tag = legend_days.player_tag AND f.legend_day = legend_days.legend_day) "
    "WHERE (player_tag, legend_day) IN (SELECT player_tag, legend_day FROM legend_day_fix)",
    "UPDATE legend_events SET trophies_after = (SELECT f.day_end FROM legend_day_fix f "
    "WHERE f.player_tag = legend_events.player_tag AND f.legend_day = legend_events.legend_day) "
    "- (SELECT COALESCE(SUM(l.trophies), 0) FROM legend_events l WHERE l.player_tag = "
    "legend_events.player_tag AND l.legend_day = legend_events.legend_day "
    "AND l.battle_type = 'autofill' AND l.id > legend_events.id) "
    "WHERE battle_type = 'autofill' "
    "AND (player_tag, legend_day) IN (SELECT player_tag, legend_day FROM legend_day_fix)",
    # ...and the player's place in that day's ranking (repos.ranks.follow_day_end).
    "UPDATE legend_day_full_ranks SET (trophies, rank) = (SELECT f.day_end, 1 + (SELECT COUNT(*) "
    "FROM legend_day_full_ranks o WHERE o.legend_day = f.legend_day AND o.player_tag != f.player_tag "
    "AND o.trophies > f.day_end) FROM legend_day_fix f WHERE f.player_tag = "
    "legend_day_full_ranks.player_tag AND f.legend_day = legend_day_full_ranks.legend_day) "
    "WHERE EXISTS (SELECT 1 FROM legend_day_fix f WHERE f.player_tag = legend_day_full_ranks.player_tag "
    "AND f.legend_day = legend_day_full_ranks.legend_day AND f.day_end != legend_day_full_ranks.trophies)",
    "DROP TABLE legend_day_fix",
    # The nightly Legend I rankings counted the accounts that haven't played this season, all at 5000,
    # so whoever was below that stood over 1000 places too low. They get rank 0 and the others move up,
    # as the nights since do (repos.ranks.store_full_ranking). Seasons start every 28 days.
    "CREATE TEMP TABLE idle_rank_fix AS SELECT r.player_tag, r.legend_day FROM (SELECT player_tag, "
    "legend_day, date(legend_day, '-' || (CAST(julianday(legend_day) - julianday('2026-11-02') AS INTEGER) "
    "% 28) || ' days') AS season FROM legend_day_full_ranks WHERE trophies = 5000 AND rank > 0) r "
    "WHERE NOT EXISTS (SELECT 1 FROM legend_day_full_ranks p WHERE p.player_tag = r.player_tag "
    "AND p.legend_day >= r.season AND p.legend_day < r.legend_day AND p.trophies != 5000) "
    "AND NOT EXISTS (SELECT 1 FROM legend_events e WHERE e.player_tag = r.player_tag "
    "AND e.legend_day BETWEEN r.season AND r.legend_day AND e.battle_type IS NOT 'ranked')",
    "CREATE TEMP TABLE idle_count_fix AS SELECT legend_day, COUNT(*) AS idle FROM idle_rank_fix "
    "GROUP BY legend_day",
    "UPDATE legend_day_full_ranks SET rank = 0 "
    "WHERE (player_tag, legend_day) IN (SELECT player_tag, legend_day FROM idle_rank_fix)",
    "UPDATE legend_day_full_ranks SET rank = rank - (SELECT c.idle FROM idle_count_fix c "
    "WHERE c.legend_day = legend_day_full_ranks.legend_day) "
    "WHERE trophies < 5000 AND legend_day IN (SELECT legend_day FROM idle_count_fix)",
    "DROP TABLE idle_rank_fix",
    "DROP TABLE idle_count_fix",
    # The rankings of December 1 and 2 were read in the morning, hours before those days' ends. They
    # go only now: until here they told who had played by then.
    "DELETE FROM legend_day_full_ranks WHERE legend_day IN ('2026-12-01', '2026-12-02')",
    # The API's top 200 lists take their place, but three were read hours before the day's end too: their
    # 200th place is 40 to 100 trophies higher than the season's other nights lead one to expect.
    "DELETE FROM legend_day_ranks WHERE legend_day IN ('2026-11-09', '2026-11-11', '2026-12-02')",
    # A ranking is read some minutes before the reset, and a battle in between moved the day's end but
    # not the rank. Settle the days whose end is certain: the battles lead there, and the next day began
    # there (or at 5000, where a Monday starts everyone who was lower).
    "CREATE TEMP TABLE late_rank_fix AS SELECT d.player_tag, d.legend_day, d.end_trophies "
    "FROM legend_days d JOIN legend_day_full_ranks r ON r.player_tag = d.player_tag "
    "AND r.legend_day = d.legend_day AND r.trophies != d.end_trophies "
    "JOIN legend_days n ON n.player_tag = d.player_tag AND n.legend_day = date(d.legend_day, '+1 day') "
    "AND (n.start_trophies = d.end_trophies "
    "OR (n.start_trophies = 5000 AND strftime('%w', n.legend_day) = '1')) "
    "WHERE d.end_trophies = d.start_trophies + (SELECT COALESCE(SUM(e.trophies), 0) FROM legend_events e "
    "WHERE e.player_tag = d.player_tag AND e.legend_day = d.legend_day)",
    "UPDATE legend_day_full_ranks SET trophies = (SELECT f.end_trophies FROM late_rank_fix f "
    "WHERE f.player_tag = legend_day_full_ranks.player_tag "
    "AND f.legend_day = legend_day_full_ranks.legend_day) "
    "WHERE (player_tag, legend_day) IN (SELECT player_tag, legend_day FROM late_rank_fix)",
    "UPDATE legend_day_full_ranks SET rank = 1 + (SELECT COUNT(*) FROM legend_day_full_ranks o "
    "WHERE o.legend_day = legend_day_full_ranks.legend_day AND o.rank > 0 "
    "AND o.trophies > legend_day_full_ranks.trophies) "
    "WHERE (player_tag, legend_day) IN (SELECT player_tag, legend_day FROM late_rank_fix)",
    "DROP TABLE late_rank_fix",
    # The other way round for a player nobody read any more that night, as they had left the clans (no
    # next day, and no read since the ranking began at 04:44): the ranking knows how their day ended.
    "UPDATE legend_days SET end_trophies = (SELECT r.trophies FROM legend_day_full_ranks r "
    "WHERE r.player_tag = legend_days.player_tag AND r.legend_day = legend_days.legend_day) "
    "WHERE EXISTS (SELECT 1 FROM legend_day_full_ranks r WHERE r.player_tag = legend_days.player_tag "
    "AND r.legend_day = legend_days.legend_day AND r.trophies IS NOT legend_days.end_trophies) "
    "AND NOT EXISTS (SELECT 1 FROM legend_days n WHERE n.player_tag = legend_days.player_tag "
    "AND n.legend_day = date(legend_days.legend_day, '+1 day')) "
    "AND NOT EXISTS (SELECT 1 FROM snapshot_cache s WHERE s.key = 'player:' || legend_days.player_tag "
    "AND s.updated_at BETWEEN date(legend_days.legend_day, '+1 day') || 'T04:44' "
    "AND date(legend_days.legend_day, '+1 day') || 'T05')",
    # Legend days stored before services.legend_days worked them out, put right by its rules. A battle that
    # ended some minutes after a reset is the ended day's (utils.seasons.battle_day_id; in the leagues below
    # Legend I only Monday's reset counts).
    "CREATE TEMP TABLE overrun_fix AS SELECT id, player_tag, trophies, legend_day AS stored_on, "
    "date(legend_day, '-1 day') AS legend_day, "
    "CASE WHEN legend_day = season_id THEN date(season_id, '-28 days') ELSE season_id END AS season_id "
    "FROM legend_events WHERE battle_time BETWEEN replace(legend_day, '-', '') || 'T0500' "
    "AND replace(legend_day, '-', '') || 'T0505' "
    "AND (battle_type = 'legend' OR strftime('%w', legend_day) = '1')",
    "UPDATE legend_events SET (legend_day, season_id) = (SELECT f.legend_day, f.season_id FROM overrun_fix f "
    "WHERE f.id = legend_events.id) WHERE id IN (SELECT id FROM overrun_fix)",
    # Battles nobody fought: normal wins, stored as ranked battles worth 0; and a pair of guesses that made
    # up for the count when it was late for a battle the log had.
    "DELETE FROM legend_events WHERE battle_type IS NULL AND battle_time IS NULL AND trophies = 0",
    "WITH guess AS (SELECT id, player_tag, legend_day, trophies, ROW_NUMBER() OVER "
    "(PARTITION BY player_tag, legend_day, trophies ORDER BY id) AS n FROM legend_events "
    "WHERE battle_type IS NULL) "
    "DELETE FROM legend_events WHERE id IN (SELECT a.id FROM guess a JOIN guess b "
    "USING (player_tag, legend_day, n) JOIN legend_events e USING (player_tag, legend_day) "
    "WHERE b.trophies = -a.trophies AND e.battle_type = 'legend' AND ABS(e.trophies) = ABS(a.trophies))",
    # Promotions of players who hadn't fought the week before: their league was only seen late.
    "DELETE FROM legend_promotions WHERE NOT EXISTS (SELECT 1 FROM legend_events e "
    "WHERE e.player_tag = legend_promotions.player_tag AND e.legend_day BETWEEN "
    "date(legend_promotions.legend_day, '-7 days') AND date(legend_promotions.legend_day, '-1 day'))",
    # Every Legend I day with what its battles add up to. played: without auto defenses; cost: of those
    # booked; cap: the defenses it had; each: what an auto defense of it costs; led_to: what the next day
    # began with, unless Monday's 5000 hides it. In Legend I nobody can fall below 2760.
    "CREATE TEMP TABLE day_sum_fix AS SELECT d.player_tag, d.legend_day, d.season_id, "
    "date(d.legend_day, '-1 day') AS day_before, date(d.legend_day, '+1 day') AS day_after, "
    "strftime('%w', d.legend_day) = '1' AS monday, d.end_trophies AS old_end, "
    "d.start_trophies + COALESCE((SELECT SUM(o.trophies) FROM overrun_fix o "
    "WHERE o.player_tag = d.player_tag AND o.stored_on = d.legend_day), 0) AS start, "
    "d.end_trophies + COALESCE((SELECT SUM(o.trophies) FROM overrun_fix o "
    "WHERE o.player_tag = d.player_tag AND o.legend_day = d.legend_day), 0) AS end, "
    "COALESCE(SUM(e.trophies * (e.battle_type IS NOT 'autofill')), 0) AS played, "
    "COALESCE(SUM(e.trophies * (e.battle_type IS 'autofill')), 0) AS cost, "
    "SUM(e.battle_type IS 'autofill') AS fills, "
    "SUM(e.kind = 'defense' AND e.battle_type IS NOT 'autofill') AS defenses, "
    "SUM(e.kind = 'defense' AND e.battle_type IS 'legend') AS listed, "
    "SUM(e.trophies * (e.kind = 'defense' AND e.battle_type IS 'legend')) AS lost, "
    "8 - (SUM(e.kind = 'attack') < 8 AND SUM(e.kind = 'defense' AND e.battle_type IS NOT 'autofill') < 8 "
    "AND EXISTS (SELECT 1 FROM legend_promotions p WHERE p.player_tag = d.player_tag "
    "AND p.legend_day = d.legend_day)) AS cap, NULL AS each, NULL AS led_to, 0 AS refill "
    "FROM legend_days d LEFT JOIN legend_events e USING (player_tag, legend_day) "
    "WHERE d.start_trophies >= 2760 AND d.end_trophies >= 2760 GROUP BY d.player_tag, d.legend_day",
    "CREATE UNIQUE INDEX temp.day_sum_fix_key ON day_sum_fix (player_tag, legend_day)",
    "UPDATE day_sum_fix SET each = (SELECT SUM(p.lost) / NULLIF(SUM(p.listed), 0) FROM day_sum_fix p "
    "WHERE p.player_tag = day_sum_fix.player_tag "
    "AND p.legend_day IN (day_sum_fix.day_before, day_sum_fix.legend_day))",
    # No auto defense beside eight real ones: the last of them was only listed late.
    "UPDATE day_sum_fix SET (fills, cost, refill) = (0, 0, 1) WHERE fills > 0 AND defenses >= 8",
    # A day whose start doesn't fit its battles and its end, but the end of the day before does.
    "UPDATE day_sum_fix SET start = end - played - cost WHERE start != end - played - cost "
    "AND end - played - cost = (SELECT CASE WHEN day_sum_fix.legend_day = day_sum_fix.season_id THEN 5000 "
    "WHEN day_sum_fix.monday THEN MAX(p.end, 5000) ELSE p.end END FROM day_sum_fix p "
    "WHERE p.player_tag = day_sum_fix.player_tag AND p.legend_day = day_sum_fix.day_before)",
    # Auto defenses that a made-up defense had left no place for: guessed as battles of the next day.
    "CREATE TEMP TABLE late_fill_fix AS SELECT e.player_tag, e.legend_day, COUNT(*) AS n, "
    "SUM(e.trophies) AS cost FROM legend_events e JOIN day_sum_fix p ON p.player_tag = e.player_tag "
    "AND p.day_after = e.legend_day WHERE e.battle_type IS NULL AND e.kind = 'defense' "
    "AND e.occurred_at BETWEEN e.legend_day || 'T05' AND e.legend_day || 'T07' AND p.fills = 0 "
    "GROUP BY e.player_tag, e.legend_day HAVING SUM(e.trophies) = (p.cap - p.defenses) * p.each",
    "DELETE FROM legend_events WHERE battle_type IS NULL AND kind = 'defense' "
    "AND occurred_at BETWEEN legend_day || 'T05' AND legend_day || 'T07' "
    "AND (player_tag, legend_day) IN (SELECT player_tag, legend_day FROM late_fill_fix)",
    "UPDATE day_sum_fix SET (start, played, defenses) = (SELECT day_sum_fix.start + l.cost, "
    "day_sum_fix.played - l.cost, day_sum_fix.defenses - l.n FROM late_fill_fix l "
    "WHERE l.player_tag = day_sum_fix.player_tag AND l.legend_day = day_sum_fix.legend_day) "
    "WHERE (player_tag, legend_day) IN (SELECT player_tag, legend_day FROM late_fill_fix)",
    "UPDATE day_sum_fix SET led_to = (SELECT n.start FROM day_sum_fix n "
    "WHERE n.player_tag = day_sum_fix.player_tag AND n.legend_day = day_sum_fix.day_after "
    "AND NOT (n.monday AND n.start = 5000))",
    # A Monday can't begin below 5000. This one was worked back from a count that was behind.
    "UPDATE day_sum_fix SET (start, end) = (led_to - played - cost, led_to) WHERE monday AND start < 5000 "
    "AND led_to - played - cost > 5000 AND defenses + fills = cap",
    "UPDATE day_sum_fix SET (end, led_to) = (SELECT n.start, n.start FROM day_sum_fix n "
    "WHERE n.player_tag = day_sum_fix.player_tag AND n.legend_day = day_sum_fix.day_after) "
    "WHERE led_to < 5000 AND EXISTS (SELECT 1 FROM day_sum_fix n WHERE n.player_tag = day_sum_fix.player_tag "
    "AND n.legend_day = day_sum_fix.day_after AND n.monday AND n.start > 5000)",
    # Missing auto defenses, when the next day began where they lead...
    "UPDATE day_sum_fix SET (fills, cost, end, refill) = "
    "(cap - defenses, (cap - defenses) * each, led_to, 1) "
    "WHERE fills != cap - defenses AND cap > defenses AND each < 0 "
    "AND led_to = start + played + (cap - defenses) * each",
    # ...or it was the Monday of a demotion, which doesn't show them.
    "UPDATE day_sum_fix SET (fills, cost, end, refill) = (cap - defenses, (cap - defenses) * each, "
    "end + (cap - defenses) * each, 1) WHERE fills = 0 AND cap > defenses AND each < 0 "
    "AND start + played = end AND strftime('%w', day_after) = '1' "
    "AND EXISTS (SELECT 1 FROM day_sum_fix p WHERE p.player_tag = day_sum_fix.player_tag "
    "AND p.legend_day = day_sum_fix.day_before AND p.end = day_sum_fix.start) "
    "AND EXISTS (SELECT 1 FROM legend_days n WHERE n.player_tag = day_sum_fix.player_tag "
    "AND n.legend_day = day_sum_fix.day_after AND n.start_trophies < 2760)",
    # An end that isn't where the battles lead, but the next day began there.
    "UPDATE day_sum_fix SET end = led_to WHERE led_to = start + played + cost",
    "UPDATE legend_days SET (start_trophies, end_trophies) = (SELECT f.start, f.end FROM day_sum_fix f "
    "WHERE f.player_tag = legend_days.player_tag AND f.legend_day = legend_days.legend_day) "
    "WHERE (player_tag, legend_day) IN (SELECT player_tag, legend_day FROM day_sum_fix)",
    "DELETE FROM legend_events WHERE battle_type = 'autofill' "
    "AND (player_tag, legend_day) IN (SELECT player_tag, legend_day FROM day_sum_fix WHERE refill)",
    "WITH RECURSIVE nth (n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM nth WHERE n < 8) "
    "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, trophies_after, "
    "occurred_at, battle_type) SELECT f.player_tag, f.legend_day, f.season_id, 'defense', f.each, 0, "
    "f.day_after || 'T04:59:59+00:00', 'autofill' FROM day_sum_fix f JOIN nth ON nth.n <= f.fills "
    "WHERE f.refill",
    # Below Legend I a week begins at 0. Once its battles add up to the count of a day, all of them are there,
    # and the days up to that one ended where they lead.
    "CREATE TEMP TABLE week_fix AS SELECT d.player_tag, d.legend_day, d.end_trophies AS counted, "
    "date(d.legend_day, '-6 days', 'weekday 1') AS monday, COALESCE(SUM(e.trophies), 0) AS net, "
    "SUM(COALESCE(SUM(e.trophies), 0)) OVER (PARTITION BY d.player_tag, "
    "date(d.legend_day, '-6 days', 'weekday 1') ORDER BY d.legend_day) AS total "
    "FROM legend_days d LEFT JOIN legend_events e USING (player_tag, legend_day) "
    "WHERE d.start_trophies < 2760 AND d.end_trophies < 2760 GROUP BY d.player_tag, d.legend_day",
    "CREATE UNIQUE INDEX temp.week_fix_key ON week_fix (player_tag, legend_day)",
    "UPDATE legend_days SET (start_trophies, end_trophies) = (SELECT f.total - f.net, f.total "
    "FROM week_fix f WHERE f.player_tag = legend_days.player_tag AND f.legend_day = legend_days.legend_day) "
    "WHERE (player_tag, legend_day) IN (SELECT f.player_tag, f.legend_day FROM week_fix f JOIN week_fix p "
    "USING (player_tag, monday) WHERE p.legend_day >= f.legend_day AND p.counted = p.total)",
    # Legend I days worked out from the count of a league below, after a demotion, and their ranks.
    "DELETE FROM legend_days WHERE MIN(start_trophies, COALESCE(end_trophies, start_trophies)) < 2760 "
    "AND EXISTS (SELECT 1 FROM legend_events e WHERE e.player_tag = legend_days.player_tag "
    "AND e.legend_day = legend_days.legend_day AND e.battle_type = 'legend')",
    "DELETE FROM legend_day_full_ranks WHERE trophies < 2760",
    # The total after each battle, on the days that add up now.
    "CREATE TEMP TABLE total_fix AS SELECT e.id, f.start + SUM(e.trophies) OVER (PARTITION BY e.player_tag, "
    "e.legend_day ORDER BY e.battle_type IS 'autofill', e.occurred_at, e.id) AS total "
    "FROM legend_events e JOIN day_sum_fix f USING (player_tag, legend_day) "
    "WHERE f.start + f.played + f.cost = f.end",
    "CREATE UNIQUE INDEX temp.total_fix_key ON total_fix (id)",
    "UPDATE legend_events SET trophies_after = (SELECT f.total FROM total_fix f "
    "WHERE f.id = legend_events.id) WHERE id IN (SELECT id FROM total_fix)",
    # And the player's place in the ranking of a day that ended elsewhere (repos.ranks.follow_day_end).
    "DELETE FROM day_sum_fix WHERE end = old_end",
    "UPDATE legend_day_full_ranks SET trophies = (SELECT f.end FROM day_sum_fix f "
    "WHERE f.player_tag = legend_day_full_ranks.player_tag "
    "AND f.legend_day = legend_day_full_ranks.legend_day) "
    "WHERE (player_tag, legend_day) IN (SELECT player_tag, legend_day FROM day_sum_fix)",
    "UPDATE legend_day_full_ranks SET rank = 1 + (SELECT COUNT(*) FROM legend_day_full_ranks o "
    "WHERE o.legend_day = legend_day_full_ranks.legend_day AND o.rank > 0 "
    "AND o.trophies > legend_day_full_ranks.trophies) "
    "WHERE (player_tag, legend_day) IN (SELECT player_tag, legend_day FROM day_sum_fix)",
    "DROP TABLE overrun_fix",
    "DROP TABLE late_fill_fix",
    "DROP TABLE total_fix",
    "DROP TABLE week_fix",
    "DROP TABLE day_sum_fix",
    # In ClashHero's nightly rankings everyone with equal trophies had the first of their places. They get
    # the middle, or the game's own place where its top 200 of that day has them with these trophies
    # (repos.ranks._in_tie).
    "UPDATE legend_day_full_ranks SET rank = n.rank FROM (SELECT t.player_tag, t.legend_day, CASE WHEN "
    "g.rank BETWEEN t.first AND t.first + t.tied - 1 THEN g.rank ELSE t.first + (t.tied - 1) / 2 END AS rank "
    "FROM (SELECT player_tag, legend_day, trophies, RANK() OVER (PARTITION BY legend_day ORDER BY trophies "
    "DESC) AS first, COUNT(*) OVER (PARTITION BY legend_day, trophies) AS tied FROM legend_day_full_ranks "
    "WHERE rank > 0) t LEFT JOIN legend_day_ranks g ON g.player_tag = t.player_tag AND g.legend_day = "
    "t.legend_day AND g.trophies = t.trophies) n WHERE n.player_tag = legend_day_full_ranks.player_tag "
    "AND n.legend_day = legend_day_full_ranks.legend_day AND n.rank != legend_day_full_ranks.rank",
    # CWL rosters where managers make the lineup get a group for rotators, after Confirmed. Their
    # substitutes were the next best by points until then, whatever they had answered: whoever is in a
    # lineup counts as able to play all days (the first group players can choose).
    "CREATE TEMP TABLE rotators_fix AS SELECT g.roster_id, g.position FROM roster_groups g "
    "JOIN rosters r ON r.id = g.roster_id WHERE r.category = 'cwl' AND g.managers_only = 1 "
    "AND LOWER(g.name) = 'confirmed' AND NOT EXISTS (SELECT 1 FROM roster_groups o "
    "WHERE o.roster_id = g.roster_id AND LOWER(o.name) IN ('rotators', 'rotator', 'rotation', 'rotations')) "
    "AND (SELECT COUNT(*) FROM roster_groups o WHERE o.roster_id = g.roster_id) < 20",
    "UPDATE roster_groups SET position = position + 1 WHERE position > "
    "(SELECT f.position FROM rotators_fix f WHERE f.roster_id = roster_groups.roster_id)",
    "INSERT INTO roster_groups (roster_id, name, position, managers_only) "
    "SELECT roster_id, 'Rotators', position + 1, 1 FROM rotators_fix",
    "UPDATE roster_members SET answer_group_id = (SELECT g.id FROM roster_groups g "
    "WHERE g.roster_id = roster_members.roster_id AND g.managers_only = 0 "
    "AND LOWER(TRIM(g.name)) != 'not participating' ORDER BY g.position, g.id LIMIT 1) "
    "WHERE roster_id IN (SELECT roster_id FROM rotators_fix) "
    "AND group_id IN (SELECT id FROM roster_groups WHERE managers_only = 1)",
    "DROP TABLE rotators_fix",
    # Attacks in wars didn't count as a sign of life: players who only did that seemed gone for days. (An
    # attack that was first seen after its war was over was made before the end.)
    "UPDATE players SET last_seen = a.at FROM (SELECT x.attacker_tag AS tag, "
    "MAX(MIN(x.seen_at, w.end_time)) AS at FROM war_attacks x JOIN wars w ON w.id = x.war_id "
    "WHERE x.is_opponent = 0 GROUP BY x.attacker_tag) a "
    "WHERE a.tag = players.player_tag AND a.at > COALESCE(players.last_seen, '')",
    # Asked for a roster, the look-up of past leagues missed weeks in Legend League I. A clan's rule about
    # leagues would take these weeks for known: they're asked about again.
    "UPDATE ranked_weeks SET league_asked_at = NULL WHERE league IS NULL",
    # Attacks in wars that brought no new stars weren't activity either: the others showed in the player's
    # war stars. Since December 31, 14:01 UTC they count when they're found. (The first season began on
    # November 2.)
    "CREATE TEMP TABLE attack_fix AS SELECT x.attacker_tag AS player_tag, w.clan_tag, "
    "MIN(x.seen_at, COALESCE(w.end_time, x.seen_at)) AS at FROM war_attacks x JOIN wars w ON w.id = x.war_id "
    "WHERE x.is_opponent = 0 AND x.new_stars = 0 AND julianday(x.seen_at) < julianday('2026-12-31T14:01')",
    "DELETE FROM attack_fix WHERE COALESCE(julianday(at) < julianday('2026-11-02T05:00'), 1)",
    "INSERT INTO activity (player_tag, hour, clan_tag, count) "
    "SELECT player_tag, substr(at, 1, 13), clan_tag, COUNT(*) FROM attack_fix GROUP BY 1, 2 "
    "ON CONFLICT (player_tag, hour) DO UPDATE SET count = count + excluded.count",
    "INSERT INTO season_stats (season_id, player_tag, clan_tag, activity) SELECT date('2026-11-02', "
    "(CAST(julianday(at) - julianday('2026-11-02T05:00') AS INTEGER) / 28 * 28) || ' days'), "
    "player_tag, clan_tag, COUNT(*) FROM attack_fix GROUP BY 1, 2, 3 "
    "ON CONFLICT (season_id, player_tag, clan_tag) DO UPDATE SET activity = activity + excluded.activity",
    "DROP TABLE attack_fix",
)


class Database:
    def __init__(self, path: Path | str) -> None:
        self.path = path if str(path) == ":memory:" else Path(path)
        self._conn: aiosqlite.Connection | None = None
        self._write_lock = asyncio.Lock()  # held by the open transaction, or a write committing at once
        self._batch_owner: asyncio.Task | None = None  # the task whose batch() holds the lock
        self.rollbacks = 0  # transactions rolled back so far

    # ------------------------------------------------------------------ lifecycle

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not connected; call connect() first")
        return self._conn

    async def connect(self) -> None:
        if isinstance(self.path, Path):
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.path)
        try:
            self._conn.row_factory = aiosqlite.Row
            await self._conn.execute("PRAGMA foreign_keys = ON")
            await self._conn.execute("PRAGMA journal_mode = WAL")
            for script in self._schema_scripts():
                await self._conn.executescript(script)
            await self._add_missing_columns()
            await self._conn.executescript(resources.files("clashhero.db").joinpath("fixes.sql").read_text())
            await self._run_one_time_fixes()
            await self._conn.commit()
        except BaseException:  # left open, its thread would keep the program from ending
            await self.close()
            raise

    @staticmethod
    def _schema_scripts() -> list[str]:
        pkg = resources.files("clashhero.db")
        names = sorted(
            p.name for p in pkg.iterdir() if p.name.startswith("schema_") and p.name.endswith(".sql")
        )
        return [pkg.joinpath("schema.sql").read_text()] + [pkg.joinpath(n).read_text() for n in names]

    @staticmethod
    def _declared_columns() -> list[tuple[str, str, str]]:
        """(table, column, declaration) from every ``db/columns_*.py`` module's ``COLUMNS``."""
        import importlib
        import pkgutil

        import clashhero.db as pkg

        out: list[tuple[str, str, str]] = []
        for m in sorted(pkgutil.iter_modules(pkg.__path__), key=lambda m: m.name):
            if m.name.startswith("columns_"):
                out.extend(importlib.import_module(f"{pkg.__name__}.{m.name}").COLUMNS)
        return out

    async def _run_one_time_fixes(self) -> None:
        await self.conn.execute("BEGIN IMMEDIATE")  # a second bot starting now waits, and finds them done
        async with self.conn.execute("PRAGMA user_version") as cur:
            done = (await cur.fetchone())[0]
        for sql in ONE_TIME_FIXES[done:]:
            await self.conn.execute(sql)
        if done < len(ONE_TIME_FIXES):
            await self.conn.execute(f"PRAGMA user_version = {len(ONE_TIME_FIXES)}")

    async def _add_missing_columns(self) -> None:
        """Columns added after a table first shipped. ``CREATE TABLE IF NOT EXISTS`` never alters an
        existing table, so new columns are declared in ``db/columns_<feature>.py`` instead of being
        edited into the CREATE statement, and added here if missing (fresh or existing databases)."""
        for table, column, decl in self._declared_columns():
            async with self.conn.execute(f"PRAGMA table_info({table})") as cur:
                existing = {r[1] for r in await cur.fetchall()}
            if existing and column not in existing:
                await self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    # ------------------------------------------------------------------ generic helpers

    def _in_own_batch(self) -> bool:
        return self._batch_owner is not None and self._batch_owner is asyncio.current_task()

    @asynccontextmanager
    async def batch(self) -> AsyncIterator[None]:
        """Group many writes into one commit (rolls back on error).

        All tasks share one connection, so one transaction is open at a time: the task whose
        outermost batch holds the lock owns it. Other tasks' writes wait for it, so a batch that
        rolls back undoes only its own writes. A batch inside the owner's batch just joins it.
        """
        if self._in_own_batch():
            yield
            return
        async with self._write_lock:
            self._batch_owner = asyncio.current_task()
            try:
                yield
                await self.conn.commit()
            except BaseException:  # the body failed, or the commit: either way none of it stays open
                await self.conn.rollback()
                self.rollbacks += 1  # lets caches of what was written notice the loss
                raise
            finally:
                self._batch_owner = None

    async def _write(self, run: Callable[[], Awaitable[T]]) -> T:
        """Run a write: as part of this task's own batch, or committed at once, never inside
        another task's open transaction (its rollback would undo this write too)."""
        if self._in_own_batch():
            return await run()
        async with self._write_lock:
            try:
                result = await run()
                await self.conn.commit()
            except BaseException:
                await self.conn.rollback()  # nothing it did half-way is left for the next transaction
                raise
            return result

    async def execute(self, sql: str, params: Iterable[Any] = ()) -> int:
        """Run a write statement. Returns lastrowid. Commits unless inside ``batch()``."""
        args = tuple(params)
        cur = await self._write(lambda: self.conn.execute(sql, args))
        return cur.lastrowid or 0

    async def execute_rowcount(self, sql: str, params: Iterable[Any] = ()) -> int:
        args = tuple(params)
        cur = await self._write(lambda: self.conn.execute(sql, args))
        return cur.rowcount

    async def executemany(self, sql: str, rows: Iterable[Iterable[Any]]) -> None:
        args = [tuple(r) for r in rows]
        await self._write(lambda: self.conn.executemany(sql, args))

    async def fetchone(self, sql: str, params: Iterable[Any] = ()) -> Row | None:
        async with self.conn.execute(sql, tuple(params)) as cur:
            return await cur.fetchone()

    async def fetchall(self, sql: str, params: Iterable[Any] = ()) -> list[Row]:
        async with self.conn.execute(sql, tuple(params)) as cur:
            return list(await cur.fetchall())

    async def fetchval(self, sql: str, params: Iterable[Any] = (), default: Any = None) -> Any:
        row = await self.fetchone(sql, params)
        return default if row is None else row[0]

    # ------------------------------------------------------------------ guild settings

    async def get_guild_settings(self, guild_id: int) -> Row:
        # Read first: most commands read these before replying, and a write would queue them
        # behind whatever transaction is open. Only a server's first read creates its row.
        row = await self.fetchone("SELECT * FROM guild_settings WHERE guild_id = ?", (guild_id,))
        if row is None:
            await self.execute("INSERT OR IGNORE INTO guild_settings (guild_id) VALUES (?)", (guild_id,))
            row = await self.fetchone("SELECT * FROM guild_settings WHERE guild_id = ?", (guild_id,))
        assert row is not None
        return row

    _SETTINGS_COLUMNS = frozenset(
        {
            "bot_manager_role",
            "roster_manager_role",
            "links_manager_role",
            "flags_manager_role",
            "embed_color",
            "timezone_offset_min",
            "roster_pass_on",
        }
    )

    async def set_guild_setting(self, guild_id: int, column: str, value: Any) -> None:
        if column not in self._SETTINGS_COLUMNS:
            raise ValueError(f"Unknown guild setting {column!r}")
        await self.get_guild_settings(guild_id)
        await self.execute(f"UPDATE guild_settings SET {column} = ? WHERE guild_id = ?", (value, guild_id))

    # ------------------------------------------------------------------ guild clans

    async def add_guild_clan(self, guild_id: int, clan_tag: str) -> None:
        await self.execute(
            "INSERT OR IGNORE INTO guild_clans (guild_id, clan_tag) VALUES (?, ?)",
            (guild_id, clan_tag),
        )

    async def remove_guild_clan(self, guild_id: int, clan_tag: str) -> None:
        """Remove a clan and every per-clan feature configured for it in this guild."""
        async with self.batch():
            for table in ("guild_clans", "clan_logs"):
                await self.execute(
                    f"DELETE FROM {table} WHERE guild_id = ? AND clan_tag = ?",
                    (guild_id, clan_tag),
                )
            await self.execute(
                "DELETE FROM channel_clans WHERE guild_id = ? AND clan_tag = ?",
                (guild_id, clan_tag),
            )
            await self.execute(
                "DELETE FROM live_messages WHERE guild_id = ? AND scope = ?", (guild_id, clan_tag)
            )
            # CWL base layouts stop for it here; the settings stay for if it's linked again.
            await self.execute(
                "UPDATE cwl_base_settings SET enabled = 0 WHERE guild_id = ? AND clan_tag = ?",
                (guild_id, clan_tag),
            )
            # Nor are its requirements posted anywhere; the rules stay, too.
            await self.execute(
                "UPDATE clan_requirements SET channel_id = NULL WHERE guild_id = ? AND clan_tag = ?",
                (guild_id, clan_tag),
            )

    async def get_guild_clan_rows(self, guild_id: int) -> list[Row]:
        """Guild clans joined with cached clan info, in display order."""
        return await self.fetchall(
            "SELECT g.*, c.name, c.level, c.member_count, c.war_league, c.badge_url "
            "FROM guild_clans g LEFT JOIN clans c ON c.clan_tag = g.clan_tag "
            "WHERE g.guild_id = ? ORDER BY g.category IS NULL, g.category, g.sort_order, "
            "g.added_at",
            (guild_id,),
        )

    async def get_guild_clans(self, guild_id: int) -> list[str]:
        return [r["clan_tag"] for r in await self.get_guild_clan_rows(guild_id)]

    async def all_clan_tags(self) -> list[str]:
        rows = await self.fetchall("SELECT DISTINCT clan_tag FROM guild_clans")
        return [r["clan_tag"] for r in rows]

    async def guilds_for_clan(self, clan_tag: str) -> list[int]:
        rows = await self.fetchall("SELECT guild_id FROM guild_clans WHERE clan_tag = ?", (clan_tag,))
        return [r["guild_id"] for r in rows]

    async def set_clan_alias(self, guild_id: int, clan_tag: str, alias: str | None) -> None:
        await self.execute(
            "UPDATE guild_clans SET alias = ? WHERE guild_id = ? AND clan_tag = ?",
            (alias, guild_id, clan_tag),
        )

    async def set_clan_category(
        self, guild_id: int, clan_tag: str, category: str | None, sort_order: int = 0
    ) -> None:
        await self.execute(
            "UPDATE guild_clans SET category = ?, sort_order = ? WHERE guild_id = ? AND clan_tag = ?",
            (category, sort_order, guild_id, clan_tag),
        )

    async def clan_by_alias(self, guild_id: int, alias: str) -> str | None:
        return await self.fetchval(
            "SELECT clan_tag FROM guild_clans WHERE guild_id = ? AND alias = ? COLLATE NOCASE",
            (guild_id, alias),
        )

    async def set_channel_clan(self, channel_id: int, guild_id: int, clan_tag: str | None) -> None:
        if clan_tag is None:
            await self.execute("DELETE FROM channel_clans WHERE channel_id = ?", (channel_id,))
        else:
            await self.execute(
                "INSERT INTO channel_clans (channel_id, guild_id, clan_tag) VALUES (?, ?, ?) "
                "ON CONFLICT (channel_id) DO UPDATE SET clan_tag = excluded.clan_tag",
                (channel_id, guild_id, clan_tag),
            )

    async def get_channel_clan(self, channel_id: int) -> str | None:
        return await self.fetchval("SELECT clan_tag FROM channel_clans WHERE channel_id = ?", (channel_id,))

    # ------------------------------------------------------------------ player links

    async def link_player(self, player_tag: str, discord_user_id: int, *, verified: bool = False) -> None:
        """Link (or re-link) an account. A user's first account becomes their default; a user
        it's moved away from gets their oldest remaining account as default if it was theirs."""
        async with self.batch():
            previous = await self.fetchval(
                "SELECT discord_user_id FROM player_links WHERE player_tag = ?", (player_tag,)
            )
            has_default = await self.fetchval(
                "SELECT 1 FROM player_links WHERE discord_user_id = ? AND is_default = 1 AND player_tag != ?",
                (discord_user_id, player_tag),
            )
            await self.execute(
                "INSERT INTO player_links (player_tag, discord_user_id, is_default, verified) "
                "VALUES (?, ?, ?, ?) ON CONFLICT (player_tag) DO UPDATE SET "
                "discord_user_id = excluded.discord_user_id, is_default = excluded.is_default, "
                "verified = MAX(excluded.verified, CASE WHEN player_links.discord_user_id = "
                "excluded.discord_user_id THEN player_links.verified ELSE 0 END), "
                "linked_at = CASE WHEN player_links.discord_user_id = excluded.discord_user_id "
                "THEN player_links.linked_at ELSE datetime('now') END",
                (player_tag, discord_user_id, 0 if has_default else 1, int(verified)),
            )
            if previous is not None and previous != discord_user_id:
                await self._ensure_default(previous)

    async def _ensure_default(self, discord_user_id: int) -> None:
        """Make the user's oldest link their default when none of their links is."""
        await self.execute(
            "UPDATE player_links SET is_default = 1 WHERE player_tag = (SELECT player_tag FROM "
            "player_links WHERE discord_user_id = ? ORDER BY linked_at, rowid LIMIT 1) AND NOT EXISTS "
            "(SELECT 1 FROM player_links WHERE discord_user_id = ? AND is_default = 1)",
            (discord_user_id, discord_user_id),
        )

    async def set_default_account(self, discord_user_id: int, player_tag: str) -> None:
        async with self.batch():
            await self.execute(
                "UPDATE player_links SET is_default = (player_tag = ?) WHERE discord_user_id = ?",
                (player_tag, discord_user_id),
            )

    async def unlink_player(self, player_tag: str) -> None:
        """Remove a link. When it was the owner's default, their oldest remaining account
        becomes the default."""
        async with self.batch():
            owner = await self.fetchval(
                "SELECT discord_user_id FROM player_links WHERE player_tag = ?", (player_tag,)
            )
            await self.execute("DELETE FROM player_links WHERE player_tag = ?", (player_tag,))
            if owner is not None:
                await self._ensure_default(owner)

    async def get_links(self, discord_user_id: int) -> list[Row]:
        """A user's links, default first, joined with cached player info."""
        return await self.fetchall(
            "SELECT l.*, p.name, p.town_hall, p.trophies, p.league, p.clan_tag, p.clan_role "
            "FROM player_links l LEFT JOIN players p ON p.player_tag = l.player_tag "
            "WHERE l.discord_user_id = ? ORDER BY l.is_default DESC, l.linked_at, l.rowid",
            (discord_user_id,),
        )

    async def get_linked_tags(self, discord_user_id: int) -> list[str]:
        return [r["player_tag"] for r in await self.get_links(discord_user_id)]

    async def get_link(self, player_tag: str) -> Row | None:
        return await self.fetchone("SELECT * FROM player_links WHERE player_tag = ?", (player_tag,))

    async def links_for_tags(self, tags: Iterable[str]) -> dict[str, int]:
        tags = list(tags)
        if not tags:
            return {}
        q = ",".join("?" * len(tags))
        rows = await self.fetchall(
            f"SELECT player_tag, discord_user_id FROM player_links WHERE player_tag IN ({q})",
            tags,
        )
        return {r["player_tag"]: r["discord_user_id"] for r in rows}

    async def link_rows(self, tags: Iterable[str]) -> dict[str, Row]:
        """Like :meth:`links_for_tags`, but the whole link of each account: also whether it's verified."""
        tags = list(tags)
        if not tags:
            return {}
        q = ",".join("?" * len(tags))
        rows = await self.fetchall(f"SELECT * FROM player_links WHERE player_tag IN ({q})", tags)
        return {r["player_tag"]: r for r in rows}

    async def count_linked(self, clan_tags: Iterable[str]) -> tuple[int, int]:
        """How many of these clans' members are linked to a Discord user, and how many members there are."""
        tags = list(clan_tags)
        row = await self.fetchone(
            "SELECT COUNT(l.player_tag), COUNT(*) FROM players p "
            "LEFT JOIN player_links l ON l.player_tag = p.player_tag "
            f"WHERE p.clan_tag IN ({','.join('?' * len(tags))})",
            tags,
        )
        return row[0], row[1]

    async def all_linked_tags(self) -> list[str]:
        return [r["player_tag"] for r in await self.fetchall("SELECT player_tag FROM player_links")]

    # ------------------------------------------------------------------ log routing

    async def set_clan_log(
        self,
        guild_id: int,
        clan_tag: str,
        log_type: str,
        channel_id: int | None,
        ping_role_id: int | None = None,
        color: int | None = None,
    ) -> None:
        if channel_id is None:
            await self.execute(
                "DELETE FROM clan_logs WHERE guild_id = ? AND clan_tag = ? AND log_type = ?",
                (guild_id, clan_tag, log_type),
            )
            return
        await self.execute(
            "INSERT INTO clan_logs (guild_id, clan_tag, log_type, channel_id, ping_role_id, color) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (guild_id, clan_tag, log_type) DO UPDATE SET "
            "channel_id = excluded.channel_id, ping_role_id = excluded.ping_role_id, "
            "color = excluded.color",
            (guild_id, clan_tag, log_type, channel_id, ping_role_id, color),
        )

    async def set_clan_logs(
        self, guild_id: int, clan_tags: Iterable[str], log_types: Iterable[str], channel_id: int | None
    ) -> None:
        """Point each of ``log_types`` of each of ``clan_tags`` at a channel (None: off), all of them
        or none. Unlike :meth:`set_clan_log`, one that's already on keeps its ping role and color."""
        log_types = list(log_types)
        keys = [(guild_id, tag, log_type) for tag in clan_tags for log_type in log_types]
        if channel_id is None:
            await self.executemany(
                "DELETE FROM clan_logs WHERE guild_id = ? AND clan_tag = ? AND log_type = ?", keys
            )
            return
        await self.executemany(
            "INSERT INTO clan_logs (guild_id, clan_tag, log_type, channel_id) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (guild_id, clan_tag, log_type) DO UPDATE SET channel_id = excluded.channel_id",
            [(*key, channel_id) for key in keys],
        )

    async def clan_log_targets(self, clan_tag: str, log_type: str) -> list[Row]:
        """Every (guild, channel, ping role, color) subscribed to a clan's log type."""
        return await self.fetchall(
            "SELECT * FROM clan_logs WHERE clan_tag = ? AND log_type = ?", (clan_tag, log_type)
        )

    async def get_clan_logs(self, guild_id: int) -> list[Row]:
        return await self.fetchall(
            "SELECT * FROM clan_logs WHERE guild_id = ? ORDER BY clan_tag, log_type", (guild_id,)
        )

    async def set_server_log(self, guild_id: int, log_type: str, channel_id: int | None) -> None:
        if channel_id is None:
            await self.execute(
                "DELETE FROM server_logs WHERE guild_id = ? AND log_type = ?", (guild_id, log_type)
            )
            return
        await self.execute(
            "INSERT INTO server_logs (guild_id, log_type, channel_id) VALUES (?, ?, ?) "
            "ON CONFLICT (guild_id, log_type) DO UPDATE SET channel_id = excluded.channel_id",
            (guild_id, log_type, channel_id),
        )

    async def server_log_channel(self, guild_id: int, log_type: str) -> int | None:
        return await self.fetchval(
            "SELECT channel_id FROM server_logs WHERE guild_id = ? AND log_type = ?",
            (guild_id, log_type),
        )

    async def server_log_targets(self, log_type: str) -> list[Row]:
        return await self.fetchall("SELECT * FROM server_logs WHERE log_type = ?", (log_type,))

    # ------------------------------------------------------------------ live messages

    async def upsert_live_message(
        self,
        guild_id: int,
        kind: str,
        scope: str,
        channel_id: int,
        message_id: int | None = None,
        options: dict | None = None,
    ) -> None:
        await self.execute(
            "INSERT INTO live_messages (guild_id, kind, scope, channel_id, message_id, options) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (guild_id, kind, scope) DO UPDATE SET "
            "channel_id = excluded.channel_id, message_id = excluded.message_id, "
            "options = COALESCE(excluded.options, live_messages.options)",
            (
                guild_id,
                kind,
                scope,
                channel_id,
                message_id,
                json.dumps(options) if options else None,
            ),
        )

    async def set_live_message_id(self, guild_id: int, kind: str, scope: str, message_id: int | None) -> None:
        await self.execute(
            "UPDATE live_messages SET message_id = ? WHERE guild_id = ? AND kind = ? AND scope = ?",
            (message_id, guild_id, kind, scope),
        )

    async def forget_live_message(self, message_id: int) -> None:
        """Somebody deleted the message: its row has none until another one is posted."""
        await self.execute("UPDATE live_messages SET message_id = NULL WHERE message_id = ?", (message_id,))

    async def delete_live_message(
        self, guild_id: int, kind: str, scope: str, channel_id: int | None = None
    ) -> Row | None:
        """Returns the row as it was (None: there's none), to delete its message by. All in one step: a
        message that's posted at this moment is either in that row, or finds none and goes again.
        ``channel_id``: see ``live_message``."""
        async with self.batch():
            row = await self.live_message(guild_id, kind, scope, channel_id)
            if row is not None:
                await self.execute(
                    "DELETE FROM live_messages WHERE guild_id = ? AND kind = ? AND scope = ?",
                    (guild_id, kind, scope),
                )
        return row

    async def live_message(
        self, guild_id: int, kind: str, scope: str, channel_id: int | None = None
    ) -> Row | None:
        """One live message's row; with a ``channel_id`` only if that's where it is."""
        return await self.fetchone(
            "SELECT * FROM live_messages WHERE guild_id = ? AND kind = ? AND scope = ? "
            "AND channel_id = COALESCE(?, channel_id)",
            (guild_id, kind, scope, channel_id),
        )

    async def live_messages(self, kind: str) -> list[Row]:
        return await self.fetchall("SELECT * FROM live_messages WHERE kind = ?", (kind,))

    # ------------------------------------------------------------------ collected data reads

    async def get_player_row(self, player_tag: str) -> Row | None:
        return await self.fetchone("SELECT * FROM players WHERE player_tag = ?", (player_tag,))

    async def knows_player(self, player_tag: str) -> bool:
        """Whether ClashHero follows a player, or did: it keeps their wars longer than their profile."""
        return await self.fetchval(
            "SELECT EXISTS (SELECT 1 FROM players WHERE player_tag = ?) "
            "OR EXISTS (SELECT 1 FROM war_members WHERE player_tag = ? AND is_opponent = 0)",
            (player_tag, player_tag),
        )

    _PLAYER_COLUMNS = frozenset(
        {
            "name",
            "town_hall",
            "exp_level",
            "trophies",
            "best_trophies",
            "league",
            "war_stars",
            "attack_wins",
            "defense_wins",
            "war_opted_in",
            "clan_tag",
            "clan_role",
            "heroes_total",
            "builder_hall",
            "builder_trophies",
            "builder_league",
            "hero_pct",
            "rushed_pct",
            "cwl_stars_total",
        }
    )

    async def store_player_row(self, player_tag: str, values: dict[str, Any], updated_at: str) -> None:
        """Save what's known about a player (e.g. just fetched for /link), so lists show their
        name and Town Hall before the collector's next pass. ``values`` maps ``players`` columns
        to values; last_seen is left alone."""
        cols = {k: v for k, v in values.items() if k in self._PLAYER_COLUMNS}
        if "name" not in cols:
            raise ValueError("a player row needs a name")
        names = [*cols, "updated_at"]
        updates = ", ".join(f"{c} = excluded.{c}" for c in names)
        await self.execute(
            f"INSERT INTO players (player_tag, {', '.join(names)}) "
            f"VALUES (?, {', '.join('?' * len(names))}) "
            f"ON CONFLICT (player_tag) DO UPDATE SET {updates}",
            (player_tag, *cols.values(), updated_at),
        )

    async def player_clan_seasons(self, player_tag: str) -> list[Row]:
        """The clans a player was seen in each season (from season stats), newest season first,
        with the clan's name when it's tracked."""
        return await self.fetchall(
            "SELECT s.season_id, s.clan_tag, c.name AS clan_name, SUM(s.activity) AS activity "
            "FROM season_stats s LEFT JOIN clans c ON c.clan_tag = s.clan_tag "
            "WHERE s.player_tag = ? AND s.clan_tag != '' "
            "GROUP BY s.season_id, s.clan_tag ORDER BY s.season_id DESC, activity DESC",
            (player_tag,),
        )

    async def get_clan_row(self, clan_tag: str) -> Row | None:
        return await self.fetchone("SELECT * FROM clans WHERE clan_tag = ?", (clan_tag,))

    async def clan_member_rows(self, clan_tag: str) -> list[Row]:
        """The clan's members in the order of the game: by league, then trophies."""
        rows = await self.fetchall("SELECT * FROM players WHERE clan_tag = ?", (clan_tag,))
        return sorted(rows, key=lambda r: trophy_order(r["league"], r["trophies"]))

    async def name_history(self, player_tag: str) -> list[Row]:
        return await self.fetchall(
            "SELECT * FROM player_names WHERE player_tag = ? ORDER BY first_seen", (player_tag,)
        )

    # ------------------------------------------------------------------ snapshot cache

    async def load_snapshots(self, prefix: str) -> dict[str, dict]:
        rows = await self.fetchall("SELECT key, data FROM snapshot_cache WHERE key LIKE ?", (prefix + "%",))
        return {r["key"]: json.loads(r["data"]) for r in rows}

    async def load_snapshot(self, key: str) -> dict | None:
        data = await self.fetchval("SELECT data FROM snapshot_cache WHERE key = ?", (key,))
        return json.loads(data) if data else None

    async def load_snapshot_times(self, prefix: str) -> dict[str, str]:
        rows = await self.fetchall(
            "SELECT key, updated_at FROM snapshot_cache WHERE key LIKE ?", (prefix + "%",)
        )
        return {r["key"]: r["updated_at"] for r in rows}

    async def save_snapshot(self, key: str, data: dict | str, now_iso: str) -> None:
        """Store a snapshot; ``data`` is a dict, or JSON text that's stored as it is."""
        await self.execute(
            "INSERT INTO snapshot_cache (key, data, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT (key) DO UPDATE SET data = excluded.data, updated_at = excluded.updated_at",
            (key, data if isinstance(data, str) else json.dumps(data), now_iso),
        )

    async def touch_snapshot(self, key: str, now_iso: str) -> bool:
        """Mark an unchanged snapshot as read again, without rewriting its data. False when there's
        no such snapshot (the cleanup removed it)."""
        return (
            await self.execute_rowcount(
                "UPDATE snapshot_cache SET updated_at = ? WHERE key = ?", (now_iso, key)
            )
            > 0
        )
