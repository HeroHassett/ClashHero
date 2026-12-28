"""Pure embed builders for legend features (no I/O; unit-tested)."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from datetime import date, datetime, timedelta
from typing import Any

import discord

from clashhero.cogs import _log_embeds as L
from clashhero.cogs._war_embeds import (
    LEFT_MARK,
    LONGEST_NAME,
    NAME_WIDTH,
    SMALL_PHONE_WIDTH,
    grouped_table,
    league_headings,
    name_room,
    phone_table,
    rank_table,
)
from clashhero.cogs.army import add_army_fields
from clashhero.repos.legends import BoardEntry, DayStats, Hit, SeasonSummary, Standing, WeekDay, has_details
from clashhero.services.battlelog import estimate_legend_result, known_opponent
from clashhero.services.emojis import EMOJIS
from clashhero.utils.fmt import (
    MISSING,
    NO_ROWS,
    cell_text,
    chunk_lines,
    clip,
    defense_change,
    display_width,
    name_and_tag,
    net_change,
    pad,
    player_link,
    shown_name,
    signed,
    ts,
)
from clashhero.utils.fmt import stars as text_stars
from clashhero.utils.ranked import LEGEND_ONE, LEGEND_RESET_TROPHIES, is_tracked_ranked
from clashhero.utils.seasons import Window, season_by_id, season_for_date, season_label
from clashhero.utils.style import ICONS, SEP

GAIN_COLOR = discord.Color.green()
LOSS_COLOR = discord.Color.red()
LATEST_BATTLES = 8
TABLE_LIMIT = 4000  # characters of table in an embed description (Discord allows 4,096)
NO_RANKING = "The game has no ranking for this location."
BATTLES_MISSING = "ℹ️ Some battles of this week are missing here."
NO_OPPONENT = "opponent unknown"  # the game's log names none for some battles


def sym(name: str, fallback: str) -> str:
    """A game-symbol emoji (``ui_sword``, ``ui_shield``), or ``fallback`` until it's uploaded."""
    return EMOJIS.get(name) or fallback


def kind_icon(kind: str) -> str:
    """The sword for an attack, the shield for a defense."""
    return sym("ui_sword", "⚔️") if kind == "attack" else sym("ui_shield", "🛡️")


def _hits(values: Sequence[int]) -> str:
    return " ".join(signed(v) for v in values) or "—"


def _esc(text: str | None, width: int = 2 * LONGEST_NAME) -> str:
    """A name for markdown text: cut to ``width`` columns (never inside an emoji or accent; a
    15-character name in wide letters fits), markdown escaped; MISSING when unknown."""
    return discord.utils.escape_markdown(shown_name(clip(text or "", width)))


def _cell(value: object) -> str:
    """A number for a table cell, MISSING when it isn't known."""
    return MISSING if value is None else str(value)


def adds_up(start: int | None, end: int | None, net: int) -> bool:
    """Whether a day's battles lead from its start to its end, as far as those are known. Else some of them
    weren't recorded."""
    return start is None or end is None or start + net == end


def _stars(n: int) -> str:
    """Plain star characters, for monospace lines (icons don't line up there)."""
    return text_stars(max(0, min(3, n)))


def _player_embed(name: str, tag: str, color: discord.Color | None) -> discord.Embed:
    """An embed titled "Name (#TAG)" and linked to the player's in-game profile (just the tag
    when the name isn't known)."""
    return discord.Embed(title=name_and_tag(name, tag)[:256], url=player_link(tag), color=color)


def _date(day: str) -> str:
    """A legend day as ``Nov 7`` (legend days run 05:00 to 05:00 UTC, so a Discord timestamp would
    show some viewers the day before)."""
    d = date.fromisoformat(day)
    return f"{d:%b} {d.day}"


def _unbroken(text: str) -> str:
    """A phone doesn't break the line in the middle of it."""
    return text.replace(" ", NBSP)


def _range(first: str, last: str) -> str:
    """Two dates with a dash between them: a phone breaks the line there, never inside a date."""
    return " – ".join(map(_unbroken, (first, last)))


def week_span(week_id: str) -> str:
    """A ranked week's dates, ``Dec 28 – Jan 4`` (the last one is the day it ends, at 05:00 UTC)."""
    end = date.fromisoformat(week_id) + timedelta(days=7)
    return _range(_date(week_id), _date(end.isoformat()))


def week_period(week_id: str, through: str | None = None) -> str:
    """A ranked week by name: ``Week of Dec 21 – Dec 28``, and ``· through Dec 23`` for a page that has only
    the battles up to that day."""
    return f"Week of {week_span(week_id)}" + (f" · through {_unbroken(_date(through))}" if through else "")


def _season_name(season_id: str) -> tuple[str, str]:
    """A legend season for a table: the year it ended in and its dates, ``Oct 5–Nov 2`` (28-day seasons
    don't line up with months: two can end in the same one). The id itself when it isn't a date."""
    window = season_for_date(season_id)
    if window is None:
        return "", season_id
    s, e = window.start, window.end
    return str(e.year), f"{s:%b} {s.day}–{e:%b} {e.day}"


def _about(trophies: int, estimated: bool) -> str:
    """``5,209``, or ``~5,209`` when that's only about right."""
    return f"~{trophies:,}" if estimated else f"{trophies:,}"


def _profile_line(
    town_hall: int | None,
    league: str | None,
    trophies: int | None,
    day: str | None = None,
    estimated: bool = False,
) -> str:
    """The player's Town Hall and trophies with their game icons (plain words until they're
    uploaded): ``{th} Town Hall 18 · {league} **5,252** trophies``, then ``on Dec 23`` when that's the
    ``day`` they were last known."""
    parts = []
    if town_hall:
        th = EMOJIS.town_hall(town_hall)
        parts.append(f"{th} Town Hall {town_hall}" if th else f"Town Hall {town_hall}")
    if trophies is not None:
        icon = EMOJIS.league(league) or sym("res_trophy", "")
        when = f" on {_date(day)}" if day else ""
        parts.append(f"{icon} **{_about(trophies, estimated)}** trophies{when}".strip())
    return SEP.join(parts)


def _change(h: Hit) -> str:
    """A battle's trophies: ``+40`` for an attack, ``-16`` for a defense (``-0`` when none lost), or
    ``+12`` for one below Legend League I (``+0`` when none earned). ``~-28``: about that many."""
    if h.kind == "attack":
        return signed(h.trophies)
    return ("~" if h.estimated else "") + defense_change(h.trophies, gains=h.battle_type == "ranked")


def _against(kind: str, who: str | None, town_hall: int | None) -> str:
    """Whom a battle was against, for the end of its line: "vs Name TH17", or "by" for a defense."""
    if not who:
        return f"· {NO_OPPONENT}"
    return " ".join(x for x in ("vs" if kind == "attack" else "by", who, L.th_icon(town_hall)) if x)


def _opponent_ref(name: str | None, tag: str | None) -> str | None:
    """An opponent linked to their profile, None when the game named nobody."""
    if tag:
        return L.player_ref(name, tag)
    return f"**{_esc(name, 32)}**" if name else None


def hit_line(h: Hit) -> str:
    """One battle: trophies, then stars, destruction and opponent with their Town Hall when read
    from the battle log (`` `+40` ★★★ 100% vs Name TH17``, as icons); inferred battles show only
    the trophies. The trophies stay a fixed-width chip so a list of battles lines up."""
    base = f"`{_change(h):>4}`"
    if h.autofill:
        return f"{base} Auto Defense"
    if not h.detailed:
        return base
    opponent = h.opponent_name or h.opponent_tag
    against = _against(h.kind, opponent and _esc(opponent), h.opponent_th)
    return f"{base} {L.war_stars(h.stars or 0)} {h.destruction or 0}% {against}"


def hit_chunks(hits: Sequence[Hit], limit: int = 1024, max_chunks: int | None = None) -> list[str]:
    """Field values listing ``hits``: one line per battle when any has battle-log details,
    otherwise the compact trophy list. With ``max_chunks``, the oldest battles are left out (as
    "… N earlier") so the list takes at most that many fields: with the star and Town Hall icons
    a line is ~150 characters, and a busy day would pass the 6,000 an embed may hold."""
    if not has_details(hits) and not any(h.autofill for h in hits):
        return [_hits([h.trophies for h in hits])]
    lines = [hit_line(h) for h in hits]
    dropped = 0
    while True:
        shown = [f"… {dropped} earlier", *lines[dropped:]] if dropped else lines
        chunks = [c.rstrip() for c in chunk_lines(shown, limit)]
        if max_chunks is None or len(chunks) <= max_chunks or dropped >= len(lines) - 1:
            return chunks
        dropped += 1


def source_note(hits: Sequence[Hit]) -> str:
    """Where the battles come from. The game's auto defenses have no details, but nobody guessed them."""
    detailed = sum(1 for h in hits if h.detailed)
    if all(h.detailed or h.autofill for h in hits):
        return "from the battle log"
    if detailed:
        return "some battles inferred from trophy changes"
    return "battles are inferred from trophy changes"


def _day_hits(stats: DayStats) -> list[Hit]:
    return stats.hits("attack") + stats.hits("defense")


def count(hits: Sequence[int], cap: int | None) -> str:
    """ "3/8" for tiers with a daily cap (Legend I), plain "3" otherwise."""
    return f"{len(hits)}/{cap}" if cap else str(len(hits))


def _counted(change: str, battles: int, digits: int) -> str:
    """A day's trophies and its number of battles, ``+272⁸``, as in :func:`season_table`. ``digits``: the
    most in the column, so that the trophies stay in line."""
    return change + str(battles).translate(SUPERSCRIPT).ljust(digits)


def _fought(kind: str, hits: Sequence[int], cap: int | None) -> str:
    """The attacks or the defenses of a day or a week, and what they made when there were any:
    ``**24/30** attacks · ▲ **+960**``."""
    noun = kind if len(hits) == 1 and not cap else f"{kind}s"
    return SEP.join([f"**{count(hits, cap)}** {noun}", *([_trophies(sum(hits))] if hits else [])])


WEEK_HEADS = ("DAY", "END", "ATK", "DEF", "NET")


def week_embed(
    *,
    name: str,
    tag: str,
    league: str | None,
    week_id: str,
    days: Sequence[WeekDay],
    weekly_cap: int | None,
    color: discord.Color | None = None,
    missing: int = 0,
    note: str | None = None,
    cut_short: Collection[str] = (),
) -> discord.Embed:
    """A ranked week (Monday 05:00 UTC to Monday): the player as the title, the league (its icon)
    and the week's dates, one table row per legend day (dashes for battles nobody recorded, and
    for a day still to come; ``~-175`` when it's not certain what its auto defenses cost), then a line
    each for the attacks, the defenses and the net, with green up / red down arrows. A day starts where
    the row above ends; where it doesn't, a row says what it starts with.
    ``missing``: the trophies of battles that aren't in ``days``; the net counts them, and a line
    says so. ``note``: the line about a week that nobody knows the total of, which has no net then.
    ``cut_short``: days recorded only in part, their end marked * and explained in the footer."""
    rows = []
    attacks = [trophies for d in days for trophies in d.stats.attacks]
    defenses = [trophies for d in days for trophies in d.stats.defenses]
    att_digits = max(len(str(len(d.stats.attacks))) for d in days)
    dfn_digits = max(len(str(len(d.stats.defenses))) for d in days)
    unmarked = " " * any(d.day in cut_short for d in days)  # keeps the numbers in line with a marked one
    for before, d in zip((None, *days), days, strict=False):
        s = d.stats
        known = s.tracked or d.start is not None or d.end is not None
        if known and (before is None or d.start != before.end):
            rows.append(["Start", _cell(d.start) + unmarked, "", "", ""])
        if not s.tracked:
            rows.append([_date(d.day), _cell(d.end) + unmarked, *[MISSING] * 3])
            continue
        about = "~" if any(h.estimated for h in s.defense_hits) else ""
        lost = about + defense_change(s.defense, gains=s.weekly)
        rows.append(
            [
                _date(d.day),
                _cell(d.end) + (PART_MARK if d.day in cut_short else unmarked),
                _counted(signed(s.offense), len(s.attacks), att_digits),
                _counted(lost, len(s.defenses), dfn_digits),
                about + net_change(s.net),
            ]
        )
    e = _player_embed(name, tag, color)
    span = week_span(week_id)
    if league:
        head = " ".join(x for x in (EMOJIS.league(league), f"**{league}**", f"· Week of {span}") if x)
    else:
        head = f"**Ranked week of {span}**"
    lines = [head, phone_table(rows, WEEK_HEADS, left=(0,), named=False)]
    if missing or note:
        lines.append(note or BATTLES_MISSING)
    if not any(d.stats.tracked for d in days):  # nothing to add up
        e.description = "\n".join(lines)
        e.set_footer(text="days reset 05:00 UTC")
        return e
    lines.append(f"{kind_icon('attack')} {_fought('attack', attacks, weekly_cap)}")
    lines.append(f"{kind_icon('defense')} {_fought('defense', defenses, weekly_cap)}")
    if (attacks or defenses or missing) and not note:
        net = _trophies(sum(attacks) + sum(defenses) + missing)
        lines.append(f"{EMOJIS.get('res_trophy', '🏆')} {net} net")
    e.description = "\n".join(lines)
    hits = [h for d in days for h in _day_hits(d.stats)]
    footer = [source_note(hits), "days reset 05:00 UTC"]
    if any(d.day in cut_short for d in days):
        footer.append(PART_KEY)
    e.set_footer(text=SEP.join(footer))
    return e


def alert_embed(
    *,
    name: str,
    tag: str,
    kind: str,
    trophies: int,
    trophies_after: int,
    stats: DayStats,
    occurred_at: datetime | None = None,
    opponent_tag: str | None = None,
    opponent_name: str | None = None,
    opponent_th: int | None = None,
    stars: int | None = None,
    destruction: int | None = None,
    battle_type: str | None = None,
    clan_name: str | None = None,
    badge_url: str | None = None,
    now: datetime | None = None,
    over: bool = False,
    note: str | None = None,
) -> discord.Embed:
    """A battle alert, laid out like the other player posts: "Name (#TAG)" linked as the title;
    attack or defense with the trophy change (green up / red down) and the new total; the stars,
    destruction and opponent when read from the battle log; the day so far, or below Legend League I
    the week (``stats``), with a ``note`` about it; the clan's badge and name in the footer. One that
    comes long after the battle says how long ago that ended (``now``), and ``over``: its day, or week,
    is over."""
    is_attack = kind == "attack"
    change = signed(trophies) if is_attack else defense_change(trophies, gains=battle_type == "ranked")
    icon = sym("ui_sword", "⚔️") if is_attack else sym("ui_shield", "🛡️")
    arrow = L.arrow("up" if trophies > 0 else "down") if trophies else ""
    trophy = EMOJIS.get("res_trophy", "🏆")
    lines = [
        " ".join(
            x
            for x in (
                icon,
                "**Attack**" if is_attack else "**Defense**",
                "·",
                arrow,
                f"**{change}**",
                "→",
                trophy,
                f"**{trophies_after:,}**",
            )
            if x
        )
    ]
    if opponent_tag is not None:
        opponent_tag, opponent_name, opponent_th = known_opponent(opponent_tag, opponent_name, opponent_th)
        against = _against(kind, _opponent_ref(opponent_name, opponent_tag), opponent_th)
        lines.append(f"{L.war_stars(stars or 0)} **{destruction or 0}%** {against}")
    lines += L._ended(occurred_at, now)
    if note:
        lines.append(f"-# {note}")
    won = stars != 0 if is_attack else trophies > 0 or stars == 0  # a held defense is a won one
    e = discord.Embed(
        title=name_and_tag(name, tag),
        url=player_link(tag),
        color=GAIN_COLOR if won else LOSS_COLOR,
        description="\n".join(lines),
    )
    when = f" {'that' if over else 'this'} week" if stats.weekly else ""
    defenses = count(stats.defenses, None if stats.weekly else stats.cap)  # a week has no limit of them
    e.add_field(
        name=f"Attacks{when}", value=f"**{count(stats.attacks, stats.cap)}** · {_trophies(stats.offense)}"
    )
    e.add_field(name=f"Defenses{when}", value=f"**{defenses}** · {_trophies(stats.defense)}")
    if not stats.weekly:  # a week adds up to the trophies above
        e.add_field(name="Net that day" if over else "Net today", value=_trophies(stats.net))
    kind_label = {"legend": f"{LEGEND_ONE} battle", "ranked": "Ranked battle"}.get(battle_type or "")
    footer = " · ".join(x for x in (clan_name, kind_label) if x)
    if footer:
        e.set_footer(text=footer, icon_url=badge_url if clan_name and badge_url else None)
    if occurred_at:
        e.timestamp = occurred_at
    return e


def reminder_embed(
    *,
    name: str,
    tag: str,
    left: int,
    cap: int,
    ends_at: datetime,
    weekly: bool,
    season_ends: bool = False,
    note: str | None = None,
    color: discord.Color | None = None,
) -> discord.Embed:
    """The one-hour reminder: "Name (#TAG)" linked as the title, then how many attacks are still to do
    and until when, with game icons. Discord counts the time, so it's right when trouble held one up, and
    the words fit before and after that moment. ``season_ends``: these are the season's last attacks (only
    Legend League I has seasons). ``note``: that some battles are missing, so fewer can be left."""
    if weekly:
        what = "End of the ranked week"
    else:
        what = "End of the legend season" if season_ends else "Legend day reset"
    e = _player_embed(name, tag, color)
    e.description = "\n".join(
        (
            f"{kind_icon('attack')} {'At most ' if note else ''}**{left}** of **{cap}** attacks left",
            f"{sym('ui_stopwatch', '⏱️')} {what}: {ts(ends_at, 'R')}",
            *([f"-# {note}"] if note else []),
        )
    )
    return e


def _trophies(n: int) -> str:
    """Trophies won or lost with a green up or red down arrow."""
    if not n:
        return "**0**"
    return f"{L.arrow('up' if n > 0 else 'down')} **{n:+,d}**"


def _arrowed(n: int) -> str:
    """Trophies with a green up or red down arrow, not bold (for field names)."""
    return f"{L.arrow('up' if n > 0 else 'down')} {signed(n)}" if n else net_change(n)


def army_embed(
    *, battle: Any, fields: Sequence[tuple[str, str]], color: discord.Color | None = None
) -> discord.Embed:
    """Army used in a battle-log battle (a legend_events row with ``player_name``). On attacks the
    army is the tracked player's; on defenses it's the attacker's. The title names whose army it
    is (linked to their profile); the battle reads as in the alerts, from the tracked player's
    side (attack or defense with the trophies, then the stars, destruction and opponent), and the
    tracked player is in the footer."""
    tag = battle["player_tag"]
    player = battle["player_name"] or tag
    opp_tag, opp_name, opp_th = known_opponent(
        battle["opponent_tag"], battle["opponent_name"], battle["opponent_th"]
    )
    is_attack = battle["kind"] == "attack"
    attacker, attacker_tag = (player, tag) if is_attack else (opp_name or opp_tag or MISSING, opp_tag)
    e = discord.Embed(
        title=f"{discord.utils.escape_markdown(attacker)}'s army"[:256] if attacker != MISSING else "Army",
        url=player_link(attacker_tag) if attacker_tag else None,
        color=color,
    )
    side = "**Attack**" if is_attack else "**Defense**"
    lines = [f"{kind_icon(battle['kind'])} {side} · {_trophies(battle['trophies'])}"]
    if battle["stars"] is not None:
        against = _against(battle["kind"], _opponent_ref(opp_name, opp_tag), opp_th)
        lines.append(f"{L.war_stars(battle['stars'])} **{battle['destruction'] or 0}%** {against}")
    e.description = "\n".join(lines)
    add_army_fields(e, fields)
    e.set_footer(text=tag if player == tag else f"{player} ({tag})")
    if battle["occurred_at"]:
        e.timestamp = datetime.fromisoformat(battle["occurred_at"])
    return e


def day_embed(
    *,
    name: str,
    tag: str,
    day: str,
    stats: DayStats,
    start: int | None,
    end: int | None,
    color: discord.Color | None = None,
) -> discord.Embed:
    """A player's legend day as text (when its image can't be drawn): the trophies over the day and
    the net, then each attack and defense, the totals with green up / red down arrows. Of a day
    nobody recorded, the trophies."""
    e = _player_embed(name, tag, color)
    lines = [f"**Legend day · {_date(day)}**"]
    net = _trophies(stats.net) if stats.tracked else MISSING
    if start is not None:
        trophy = EMOJIS.get("res_trophy", "🏆")
        after = f"{end:,}" if end is not None else MISSING
        lines.append(f"{trophy} **{start:,}** → **{after}** · {net}")
    else:
        lines.append(f"Net {net}")
    e.description = "\n".join(lines)
    if not stats.tracked:
        return e
    for kind, label, values, total in (
        ("attack", "Attacks", stats.attacks, stats.offense),
        ("defense", "Defenses", stats.defenses, stats.defense),
    ):
        title = f"{kind_icon(kind)} {label} {count(values, stats.cap)} · {_arrowed(total)}"
        for i, value in enumerate(hit_chunks(stats.hits(kind), max_chunks=2)):
            e.add_field(name=title if i == 0 else f"{label} (cont.)", value=value, inline=False)
    if stats.attacks_left is not None:
        e.add_field(name="Attacks left", value=f"**{stats.attacks_left}**")
    if has_details(stats.hits("attack")):
        e.add_field(name="Triples", value=f"**{stats.triples}/{len(stats.attacks)}**")
    e.set_footer(text=source_note(_day_hits(stats)))
    return e


def armies_embed(
    *,
    name: str,
    tag: str,
    day: str,
    kind: str,
    hits: Sequence[Hit],
    cap: int | None,
    trophies: int | None,
    estimated: bool = False,
    color: discord.Color | None = None,
    battles: bool = True,
    tracked: bool = True,
    period: str | None = None,
    through: bool = False,
) -> discord.Embed:
    """The /legends armies reply: the day's totals for one side (defenses or attacks). The
    armies themselves are on the image card; with ``battles`` (the text fallback when the card
    can't be drawn) each battle is listed as a line instead. The player is the title; under it
    which armies these are and the day, then the trophies (``~`` in front when ``estimated``) and the
    side's total (green up / red down; a dash when nobody recorded the day: it isn't ``tracked``).
    ``period``: the ranked week they're of instead (see :func:`week_period`), ``through``: up to the day."""
    noun = "Defenses" if kind == "defense" else "Attacks"
    e = _player_embed(name, tag, color)
    values = [h.trophies for h in hits]
    side = "Defense" if kind == "defense" else "Attack"
    head = f"{kind_icon(kind)} **{side} armies** · {period or f'Legend day {_unbroken(_date(day))}'}"
    totals = []
    if trophies is not None:
        totals.append(f"{EMOJIS.get('res_trophy', '🏆')} **{_about(trophies, estimated)}**")
    if tracked:
        totals.append(_fought(kind, values, cap))
    else:
        totals.append(f"{MISSING} {noun.lower()}")
    e.description = head + "\n" + SEP.join(totals)
    if battles:
        when = "up to this day" if through else "for this week" if period else "for this day"
        chunks = hit_chunks(hits, max_chunks=4) if hits else [f"None recorded {when}."]
        for i, value in enumerate(chunks):
            e.add_field(name=noun if i == 0 else f"{noun} (cont.)", value=value, inline=False)
    if hits:
        e.set_footer(text=source_note(hits))
    return e


def season_rows(summary: SeasonSummary) -> list[list[Any]]:
    rows = []
    for d in summary.days:
        s = d.stats
        rows.append(
            [
                _date(d.day),
                _cell(d.start),
                _cell(d.end),
                signed(s.offense),
                defense_change(s.defense, gains=s.weekly),
                f"{len(s.attacks)}/{len(s.defenses)}",
            ]
        )
    return rows


def season_embed(
    *, name: str, tag: str, season_id: str, summary: SeasonSummary, color: discord.Color | None = None
) -> discord.Embed:
    e = discord.Embed(
        title=f"{discord.utils.escape_markdown(name)} · Season {season_label(season_by_id(season_id))}",
        url=player_link(tag),
        color=color,
    )
    if not summary.days:
        e.description = "No legend data recorded for this season."
        return e
    heads = ["DAY", "FROM", "TO", "OFF", "DEF", "A/D"]
    e.description = phone_table(season_rows(summary), heads, left=(0,), named=False)
    a, d = summary.all_attacks, summary.all_defenses
    e.add_field(name="Attacks", value=f"{len(a)} · avg {summary.avg_offense:+.1f}")
    e.add_field(name="Defenses", value=f"{len(d)} · avg {summary.avg_defense:+.1f}")
    if summary.avg_attack_stars is not None:
        est = summary.estimated_triples
        e.add_field(
            name="3★ rate", value=f"{summary.triple_rate:.0%}" + (f" ({est} by trophies)" if est else "")
        )
    else:
        e.add_field(name="Max-trophy hits", value=f"{summary.triple_rate:.0%}")
    e.add_field(name="Avg lost on defense / day", value=f"{summary.avg_defense_per_day:+.1f}")
    star_avgs = [
        f"{label} {v:.2f}★"
        for label, v in (("atk", summary.avg_attack_stars), ("def", summary.avg_defense_stars))
        if v is not None
    ]
    if star_avgs:
        e.add_field(name="Avg stars", value=" · ".join(star_avgs))
    e.set_footer(text=tag)
    return e


FINAL_KEY = "~ last count recorded, not the game's official final"


def history_embed(
    *,
    name: str,
    tag: str,
    seasons: Sequence[Any],
    best_trophies: int | None,
    names: Sequence[str],
    color: discord.Color | None = None,
) -> discord.Embed:
    """/legends history: the player as the title, a table of their seasons (each year above those that
    ended in it), their all-time best trophies and their earlier names. A final that isn't ``certain``
    has ~ in front."""
    e = _player_embed(name, tag, color)
    if seasons:
        guesses = [not s["certain"] and s["final_trophies"] is not None for s in seasons]
        if any(guesses):
            e.set_footer(text=FINAL_KEY)
        years, spans = zip(*(_season_name(s["season_id"]) for s in seasons), strict=True)
        rows = [
            [
                span,
                "~" * guess + _cell(s["final_trophies"]),
                _cell(s["peak_trophies"]),
                s["days"],
                s["attacks"],
            ]
            for span, s, guess in zip(spans, seasons, guesses, strict=True)
        ]
        head = "**Legend history**\n"  # the oldest seasons are left off when they don't fit
        e.description = head + phone_table(
            rows,
            ["SEASON", "FINAL", "PEAK", "DAYS", "ATK"],
            limit=TABLE_LIMIT - len(head),
            left=(0,),
            named=False,
            groups=years,
        )
    else:
        e.description = "**Legend history**\nNo seasons recorded yet."
    if best_trophies:
        e.add_field(name="All-time best", value=f"{EMOJIS.get('res_trophy', '🏆')} **{best_trophies:,}**")
    if len(names) > 1:
        e.add_field(name="Name history", value=_name_history(names), inline=False)
    return e


def _name_history(names: Sequence[str], limit: int = 1024) -> str:
    """``Old → Older → Now``, markdown escaped; the oldest left off ("… →") when it's too long."""
    escaped = [discord.utils.escape_markdown(n) for n in names]
    for keep in range(len(escaped), 0, -1):
        text = " → ".join(["…"] * (keep < len(escaped)) + escaped[-keep:])
        if len(text) <= limit:
            return text
    return clip(escaped[-1], limit)


BOARD_HEADS = ("#", "CUPS", "TODAY", "A/D", "NAME")


def battles_known(entry: BoardEntry) -> bool:
    """Whether a player without battles on a board had none. Below Dragon League 28 they aren't recorded.
    Of an earlier week no league is known."""
    fought = entry.stats.attacks or entry.stats.defenses
    return bool(fought) or entry.league is None or is_tracked_ranked(entry.league)


def board_lines(entries: Sequence[BoardEntry]) -> list[list[Any]]:
    """Table rows: the place, the trophies, what today brought, how many attacks and defenses it had
    (``8/8``) and the name. The stars and each battle are on the player's day, their Town Hall is on
    /legends logs."""
    rows = []
    for i, e in enumerate(entries, 1):
        today = [net_change(e.stats.net), f"{len(e.stats.attacks)}/{len(e.stats.defenses)}"]
        rows.append([i, _cell(e.trophies), *(today if battles_known(e) else [MISSING, MISSING]), e.name])
    return rows


def latest_battles(entries: Sequence[BoardEntry], limit: int = LATEST_BATTLES) -> list[tuple[str, Hit]]:
    """The most recent battles across ``entries``, newest first, as (player name, hit)."""
    out = [(e.name, h) for e in entries for h in _day_hits(e.stats) if h.occurred_at]
    out.sort(key=lambda x: x[1].occurred_at or "", reverse=True)
    return out[:limit]


def latest_battles_value(battles: Sequence[tuple[str, Hit]]) -> str:
    """One line per battle: the time, the sword or shield, the player and the battle."""
    lines = []
    for name, h in battles:
        when = ts(h.occurred_at, "t") + " " if h.occurred_at else ""
        lines.append(f"{when}{kind_icon(h.kind)} **{_esc(name)}** {hit_line(h)}")
    return chunk_lines(lines, 1024)[0].rstrip()


def board_embed(
    *,
    title: str,
    entries: Sequence[BoardEntry],
    updated: datetime | None = None,
    color: discord.Color | None = None,
    latest: int = 0,
    clan_name: str | None = None,
    clan_tag: str | None = None,
    badge_url: str | None = None,
    empty: str = NO_ROWS,
) -> discord.Embed:
    """Leaderboard table, a box for each league (a column would take the room of their names); with
    ``latest`` > 0 also a "Latest battles" field listing that many of today's most recent battles
    (opponent, stars and % when known). A board of one clan has the clan (badge and name, linked) as its
    author. ``empty``: what it says without players."""
    e = discord.Embed(title=title, color=color)
    L.clan_author(e, clan_name, clan_tag, badge_url)
    e.description = grouped_table(
        board_lines(entries),
        BOARD_HEADS,
        league_headings([entry.league for entry in entries]),
        limit=TABLE_LIMIT,
        empty=empty,
    )
    battles = latest_battles(entries, latest) if latest > 0 else []
    if battles:
        e.add_field(name="Latest battles", value=latest_battles_value(battles), inline=False)
    if updated:
        e.add_field(name="Updated", value=ts(updated))
    return e


def empty_board(waiting: int) -> str:
    """What the live leaderboard says without a row. ``waiting``: players on it the bot hasn't read yet."""
    if waiting:
        who = "1 player" if waiting == 1 else f"{waiting} players"
        return f"{who} added. Their trophies follow within a few minutes."
    return (
        "Nobody is on this leaderboard yet. `/legendboard import` adds a clan's players, "
        "`/legendboard add` one player."
    )


def nobody_ranked(clans: int) -> str:
    """What today's boards of ``clans`` clans say without a player in the leagues they list."""
    whose = "this clan" if clans == 1 else "these clans"
    return f"Nobody in {whose} is in Dragon League 28 or higher at the moment."


def not_final() -> str:
    """The line above a finished season's standings until the game's final ranking is stored."""
    return (
        f"{ICONS['time']} **Not final yet.** The game hasn't published its final ranking. "
        "These are the bot's own numbers.\n"
    )


def still_counting(until: datetime) -> str:
    """The line above a page with yesterday's trophies and rank while these can still change, ``until``
    about then."""
    return (
        f"{ICONS['warning']} **Not final yet.** Auto Defenses can still change yesterday's trophies and rank "
        f"until about {ts(until, 't')} ({ts(until)})."
    )


def last_season_open() -> str:
    """The line above a day's page with what a season ended with, until the game's final ranking is stored."""
    return (
        f"{ICONS['time']} **Last season isn't final yet.** The game hasn't published its ranking, so its "
        "trophies and rank here are the bot's own count."
    )


def not_here(standings: Sequence[Standing], clans: int) -> str:
    """The small line under a season's standings that says what a star behind a name means, if there's one."""
    if not any(s.gone for s in standings):
        return ""
    return f"\n-# \\{LEFT_MARK} = not in the clan{'s' if clans > 1 else ''} now"


def standings_embed(
    *,
    season: Window,
    standings: Sequence[Standing],
    official: bool,
    then: bool = True,
    clans: int = 1,
    color: discord.Color | None = None,
    clan_name: str | None = None,
    clan_tag: str | None = None,
    badge_url: str | None = None,
) -> discord.Embed:
    """How the players of ``clans`` clans finished a season, best first; one clan is the author, as on
    :func:`board_embed`. ``official``: by the game's final ranking. ``then``: with those who were there at
    its end, not only who is now. A player who wasn't recorded to the end has no place."""
    e = discord.Embed(
        title=f"{'Final' if official else 'Season'} standings · {season_label(season)}", color=color
    )
    L.clan_author(e, clan_name, clan_tag, badge_url)
    if not standings:
        whose = "this clan" if clans == 1 else "these clans"
        e.description = f"No finishes in Legend League I recorded for {whose}."
        return e
    # Of a season from before the bot followed most of them, only how they finished is known.
    days = 2 * sum(bool(s.days) for s in standings) >= len(standings)
    rows = [
        [
            i if s.final else MISSING,
            _cell(s.final),
            *([_cell(s.peak), _cell(s.days or None)] if days else []),
            s.name,
        ]
        for i, s in enumerate(standings, 1)
    ]
    head, note = "" if official else not_final(), not_here(standings, clans)
    table = phone_table(
        rows,
        ["#", "CUPS", *(["PEAK", "DAYS"] if days else []), "NAME"],
        limit=TABLE_LIMIT - len(head) - len(note),
        tails=[LEFT_MARK * s.gone for s in standings],
    )
    e.description = head + table + note
    whose = f"{clans} clans" if clans > 1 else ""
    if not then:
        whose = "Today's members" + (f" of {whose}" if whose else "")
    facts = (whose, "Legend League I only", "DAYS = days on record" if days else "")
    e.set_footer(text=SEP.join(x for x in facts if x))
    return e


def clan_day_embed(
    *,
    clan_name: str,
    clan_tag: str,
    day: str,
    rows: Sequence[dict],
    color: discord.Color | None = None,
    badge_url: str | None = None,
) -> discord.Embed:
    """A clan's legend day, posted after the reset: the clan (badge and name) as the author, a
    table of its members' day (what it ended with and what it brought), then the clan's offense, defense
    and net (green up / red down). A day whose battles don't lead to its end has that marked *,
    explained in the footer."""
    e = discord.Embed(title=f"Legend day summary · {_date(day)}", color=color)
    L.clan_author(e, clan_name, clan_tag, badge_url)
    if not rows:
        e.description = "No legend activity recorded."
        return e
    marks = ["" if adds_up(r["start"], r["end"], r["net"]) else PART_MARK for r in rows]
    unmarked = " " * any(marks)  # keeps the numbers in line with a marked one
    lines = [
        [
            _cell(r["end"]) + (mark or unmarked),
            r["offense"],  # attacks never cost trophies: a plus sign would only take a letter off the names
            defense_change(r["defense"], gains=bool(r.get("weekly"))),
            net_change(r["net"]),
            r["name"] or r.get("player_tag"),
        ]
        for r, mark in zip(rows, marks, strict=True)
    ]
    heads = ["END", "OFF", "DEF", "NET", "NAME"]
    e.description = grouped_table(
        lines, heads, league_headings([r.get("league") for r in rows]), limit=TABLE_LIMIT
    )
    tot_off = sum(r["offense"] for r in rows)
    tot_def = sum(r["defense"] for r in rows)
    e.add_field(name="Clan offense", value=_trophies(tot_off))
    e.add_field(name="Clan defense", value=_trophies(tot_def))
    e.add_field(name="Net", value=_trophies(tot_off + tot_def))
    if any(marks):
        e.set_footer(text=PART_KEY)
    return e


def _player_and_clan(p: Any) -> str:
    """The name, as wide as in every table, then the clan when they have one."""
    clan = getattr(p.clan, "name", None) if getattr(p, "clan", None) else None
    name = cell_text(p.name, NAME_WIDTH)
    return f"{name} · {cell_text(clan)}" if clan else name


def top_players_embed(
    *,
    title: str,
    players: Sequence[Any],
    page: int,
    pages: int,
    highlight: set[str],
    show_clans: bool = False,
    color: discord.Color | None = None,
) -> discord.Embed:
    """A page of /top players: place, trophies and name, or with ``show_clans`` the clan behind the
    name, in the room of the trophies."""
    places = [("★" if p.tag in highlight else "") + str(p.rank) for p in players]
    if show_clans:
        heads = ["#", "NAME · CLAN"]
        rows = [[place, _player_and_clan(p)] for place, p in zip(places, players, strict=True)]
        room = name_room(rows, heads, most=SMALL_PHONE_WIDTH, gap=1, width=SMALL_PHONE_WIDTH)
        body = rank_table(rows, heads, name_width=room, gap=1, empty=NO_RANKING)
    else:
        rows = [[place, _cell(p.trophies), p.name] for place, p in zip(places, players, strict=True)]
        body = phone_table(rows, ["#", "CUPS", "NAME"], empty=NO_RANKING)
    e = discord.Embed(title=title, color=color, description=body)
    star = "★ = in this server's clans or on its leaderboard"
    e.set_footer(text=_page_and_star(page, pages, star, places))
    return e


def _page_and_star(page: int, pages: int, star: str, places: Sequence[str]) -> str:
    """The footer of a page of /top players or clans, with what the ``star`` before a place means only
    where there is one: a name can have a star of its own, and a private chat has no server."""
    marked = any(place.startswith("★") for place in places)
    return f"Page {page + 1}/{max(pages, 1)}" + (SEP + star if marked else "")


def top_clans_embed(
    *,
    title: str,
    clans: Sequence[Any],
    page: int,
    pages: int,
    highlight: set[str],
    color: discord.Color | None = None,
) -> discord.Embed:
    rows = [
        [("★" if c.tag in highlight else "") + str(c.rank), _cell(c.points), _cell(c.member_count), c.name]
        for c in clans
    ]
    body = phone_table(rows, ["#", "POINTS", "MEM", "CLAN"], empty=NO_RANKING)
    e = discord.Embed(title=title, color=color, description=body)
    star = "★ = linked to this server"
    e.set_footer(text=_page_and_star(page, pages, star, [row[0] for row in rows]))
    return e


# ------------------------------------------------------------------ /legends logs: the day at a glance

LOGS_DESC_LIMIT = 3800  # keep the description well under Discord's 4,096
NAME_COLUMNS = 20  # display columns for an opponent's name in a battle line


def battle_lines(hits: Sequence[Hit], *, estimate: bool = False) -> list[str]:
    """One monospace line per battle: ``+28  ★★☆   86%  name``, columns aligned. Battles inferred
    from trophy changes say so; with ``estimate`` (Legend I, where the trophies fix the stars)
    they show the likely stars and ``~90%``. An Auto Defense says so instead of stars and %."""
    width = max([3, *(len(_change(h)) for h in hits)])
    rows: list[tuple[str, str, str | None, str]] = []
    for h in hits:
        t = _change(h).rjust(width)
        if h.autofill:
            rows.append((t, "···", None, "Auto Defense"))
        elif not h.detailed:
            guess = estimate_legend_result(h.trophies) if estimate else None
            if guess:
                rows.append((t, _stars(guess[0]), f"~{guess[1]}%", "inferred from trophies"))
            else:
                rows.append((t, "···", None, "inferred from trophies"))
        else:
            name = cell_text(h.opponent_name or h.opponent_tag or NO_OPPONENT, NAME_COLUMNS)
            rows.append((t, _stars(h.stars or 0), f"{h.destruction or 0}%", name))
    pw = max([4, *(len(pct) for _, _, pct, _ in rows if pct)])
    return [f"{t}  {st}  {pct.rjust(pw) if pct else '—'.center(pw)}  {text}" for t, st, pct, text in rows]


def summary_block(
    attacks: Sequence[Hit],
    defenses: Sequence[Hit],
    cap: int | None,
    start: int | None,
    end: int | None,
    weekly: bool = False,
    missing: int = 0,
    end_estimated: bool = False,
) -> str:
    """The ATTACK / DEFENSE / NET / TROPHIES block, in aligned columns (``weekly``: below Legend
    League I, where defenses earn trophies; ``missing`` as in :func:`week_embed`). The ``end`` has a dash
    when nobody knows it, a ``~`` in front when it's ``end_estimated``."""
    a = [h.trophies for h in attacks]
    d = [h.trophies for h in defenses]
    rows = [
        ("ATTACK", signed(sum(a)), count(a, cap)),
        ("DEFENSE", defense_change(sum(d), gains=weekly), count(d, cap)),
        ("NET", net_change(sum(a) + sum(d) + missing), ""),
    ]
    if start is not None:
        about = "~" if end is not None and end_estimated else ""
        rows.append(("TROPHIES", str(start), f"→ {about}{_cell(end)}"))
    width = max(5, *(display_width(v) + 1 for _, v, _ in rows))
    out = []
    for label, value, extra in rows:
        line = pad(label, 10) + pad(value, width, right=True)
        if extra:
            line += (" " if label == "TROPHIES" else "   ") + extra
        out.append(line)
    return "\n".join(out)


def _block(lines: Sequence[str], dropped: int, empty: str) -> str:
    body = list(lines) or [empty]
    if dropped:
        body.insert(0, f"… {dropped} earlier")
    return "```\n" + "\n".join(body) + "\n```"


def legends_today_embed(
    *,
    author: str,
    name: str,
    tag: str,
    town_hall: int | None,
    trophies: int | None,
    attacks: Sequence[Hit],
    defenses: Sequence[Hit],
    cap: int | None,
    start: int | None,
    end: int | None,
    footer: str,
    now: datetime | None = None,
    color: discord.Color | None = None,
    limit: int = LOGS_DESC_LIMIT,
    estimate: bool = False,
    league: str | None = None,
    weekly: bool = False,
    missing: int = 0,
    trophies_day: str | None = None,
    tracked: bool = True,
    note: str | None = None,
    end_estimated: bool = False,
    over: bool = False,
) -> discord.Embed:
    """The /legends logs "today" view: the player's line (below ``note``), a summary block, then
    each attack and defense as a line (the newest kept when it's too long, with "… N earlier").
    Each list's heading has its total with a green up / red down arrow. When nobody recorded the day,
    it isn't ``tracked``: only its trophies, as far as they're known. ``weekly``: a weekly tournament,
    below Legend League I; ``missing`` as in :func:`week_embed`; ``trophies_day`` as in
    :func:`season_logs_embed`; ``end_estimated``: the ``end`` (and ``trophies``, the same) isn't
    certain; ``over``: the day or week is, so that nothing more comes."""
    e = _player_embed(name, tag, color)
    e.set_author(name=author.upper())
    e.timestamp = now or datetime.now().astimezone()
    profile = _profile_line(town_hall, league, trophies, trophies_day, end_estimated)
    head = [line for line in (note, profile) if line]
    if not tracked:
        change = [f"```\nTROPHIES  {start} → {_cell(end)}\n```"] if start is not None else []
        e.description = "\n".join(head + change)
        e.set_footer(text=footer)
        return e
    a_values = [h.trophies for h in attacks]
    d_values = [h.trophies for h in defenses]
    a_head = f"{kind_icon('attack')} **Attacks {count(a_values, cap)}** · {_trophies(sum(a_values))}"
    d_head = f"{kind_icon('defense')} **Defenses {count(d_values, cap)}** · {_trophies(sum(d_values))}"
    block = summary_block(attacks, defenses, cap, start, end, weekly, missing, end_estimated)
    summary = f"```\n{block}\n```"
    a_lines = battle_lines(attacks, estimate=estimate)
    d_lines = battle_lines(defenses, estimate=estimate)
    dropped, yet = [0, 0], "" if over else " yet"

    def build() -> str:
        parts = [
            *([BATTLES_MISSING] if missing else []),
            *head,
            summary,
            a_head,
            _block(a_lines[dropped[0] :], dropped[0], f"No attacks{yet}"),
            d_head,
            _block(d_lines[dropped[1] :], dropped[1], f"No defenses{yet}"),
        ]
        return "\n".join(parts)

    text = build()
    while len(text) > limit:
        side = 0 if len(a_lines) - dropped[0] >= len(d_lines) - dropped[1] else 1
        if len((a_lines, d_lines)[side]) - dropped[side] <= 1:
            break
        dropped[side] += 1
        text = build()
    e.description = text
    hits = [*attacks, *defenses]
    source = f" · {source_note(hits)}" if hits and not all(h.detailed or h.autofill for h in hits) else ""
    e.set_footer(text=f"{footer} · Net {net_change(sum(a_values) + sum(d_values) + missing)}{source}")
    return e


# ------------------------------------------------------------------ /legends logs: the season's history

SUPERSCRIPT = str.maketrans("0123456789", "⁰¹²³⁴⁵⁶⁷⁸⁹")


def season_span(window: Window) -> str:
    """``2 Nov – 30 Nov 2026`` (the last day shown is the day the season resets)."""
    s, e = window.start, window.end
    first = f"{s.day} {s:%b}" + ("" if s.year == e.year else f" {s.year}")
    return _range(first, f"{e.day} {e:%b %Y}")


def _table_date(day: str) -> str:
    """``2026-12-06`` -> ``12/06``."""
    d = date.fromisoformat(day)
    return f"{d.month:02d}/{d.day:02d}"


NBSP = "\xa0"  # pads a table box: a plain space can be collapsed or broken at
RESET_MARK = "↺"  # a day the weekly reset began at 5000
RESET_KEY = f"{RESET_MARK} beginning of day trophies reset to {LEGEND_RESET_TROPHIES}"
PART_MARK = "*"  # a day recorded only in part: its battles don't lead to its end
PART_KEY = f"{PART_MARK} only part of this day was recorded"


def weekly_resets(summary: SeasonSummary, ends: Mapping[str, int] | None = None) -> set[str]:
    """The Mondays the weekly reset set to 5000: those after a week that ended under it (a week
    that ended at 5000 or more carries on). The season's reset isn't one: a page is one season,
    which everyone starts at 5000, so it comes before the first row, never between two.
    ``ends``: as for :func:`season_table`."""
    known = {**(ends or {}), **{d.day: d.end for d in summary.days if d.end is not None}}
    return {
        d.day
        for d in summary.days
        if date.fromisoformat(d.day).weekday() == 0
        and d.start == LEGEND_RESET_TROPHIES
        and (before := max((day for day in known if day < d.day), default=None))
        and known[before] < LEGEND_RESET_TROPHIES
    }


def season_table(
    summary: SeasonSummary,
    window: Window,
    ranks: Mapping[str, int] | None = None,
    ends: Mapping[str, int] | None = None,
    *,
    today: str | None = None,
    rank_now: int | None = None,
    cut_short: Collection[str] = (),
) -> list[str]:
    """``DATE ATK DEF +/- FINAL RANK`` rows, each value in its own inline-code box so the table
    reads in rows and columns: one per tracked day, the attack and defense totals with their
    battle count as superscript digits (``+268⁸``, ``-0⁰``; below Legend League I ``+0⁰``, as
    defenses gain there), the net (``0`` when none), the trophies at the end of the day (``~484``
    when that's only ClashHero's last count) and its end-of-day global rank (``ranks`` by legend
    day; ``today``'s row, ``rank_now``). A day only in ``ends`` (the trophies in the nightly
    rankings) has no battles: nobody knows them. A column's boxes are padded to one width and the
    values right-aligned; a day the weekly reset set to 5000 (:func:`weekly_resets`) has ↺ just
    before its FINAL value and one recorded only in part (``cut_short``) has *, in the padding, so
    the column stays as wide."""
    ranks, ends = ranks or {}, ends or {}
    resets = weekly_resets(summary, ends)
    tracked = {d.day: d for d in summary.days}
    days = sorted(tracked.keys() | ends.keys())
    rows = [["DATE", "ATK", "DEF", "+/-", "FINAL", "RANK"]]
    for day in days:
        rank = rank_now if day == today and rank_now is not None else ranks.get(day)
        battles, end = [MISSING] * 3, _cell(ends.get(day))
        if d := tracked.get(day):
            s = d.stats
            if d.end is not None:
                end = str(d.end)
            elif day not in ends and d.about is not None:
                end = f"~{d.about}"
            if s.tracked:
                battles = [
                    signed(s.offense) + str(len(s.attacks)).translate(SUPERSCRIPT),
                    defense_change(s.defense, gains=s.weekly) + str(len(s.defenses)).translate(SUPERSCRIPT),
                    net_change(s.net),
                ]
        rows.append([_table_date(day), *battles, end, f"#{rank}" if rank else MISSING])
    widths = [max(display_width(r[i]) for r in rows) for i in range(len(rows[0]))]
    marks = [PART_MARK * (day in cut_short) + RESET_MARK * (day in resets) for day in days]
    out = []
    for row, mark in zip(rows, ["", *marks], strict=True):
        boxes = []
        for i, c in enumerate(row):
            fill = NBSP * (1 + widths[i] - display_width(c))
            if i == 4:
                fill = fill[len(mark) :] + mark
            boxes.append(f"`{fill}{c}{NBSP}`")
        out.append(" ".join(boxes))
    return out


def season_logs_embed(
    *,
    name: str,
    tag: str,
    town_hall: int | None,
    league: str | None,
    trophies: int | None,
    window: Window,
    summary: SeasonSummary,
    today: int | None,
    now: datetime | None = None,
    color: discord.Color | None = None,
    limit: int = LOGS_DESC_LIMIT,
    ranks: Mapping[str, int] | None = None,
    ends: Mapping[str, int] | None = None,
    rank_now: int | None = None,
    trophies_day: str | None = None,
    trophies_estimated: bool = False,
    cut_short: Collection[str] = (),
) -> discord.Embed:
    """The /legends logs history view: the player's line, the attacks and defenses won, and a
    day-by-day table (the newest days kept when it's too long). The footer has the day of a running
    season and the keys to the marks shown. ``today``: the day's index in the season while it runs, None
    once it's over; ``ranks``: end-of-day global ranks by legend day; ``ends``: the trophies in the same
    rankings, for the days that aren't recorded; ``rank_now``: today's live rank; ``trophies_day``: the
    day ``trophies`` are from, when they couldn't be read today; ``trophies_estimated``: they aren't the
    game's official final, and get the mark of :func:`history_embed`; ``cut_short``: days recorded only
    in part."""
    e = _player_embed(name, tag, color)
    line = _profile_line(town_hall, league, trophies, trophies_day, trophies_estimated)
    span = season_span(window)
    attacks_won = sum(1 for h in summary.attack_hits if h.stars is not None and h.stars >= 1)
    defenses_won = sum(1 for h in summary.defense_hits if h.stars == 0 and not h.autofill)
    won = SEP.join(
        (
            f"{kind_icon('attack')} **{attacks_won}** attack{'s' if attacks_won != 1 else ''} won",
            f"{kind_icon('defense')} **{defenses_won}** defense{'s' if defenses_won != 1 else ''} won",
        )
    )
    head = [line] if line else []
    head += [f"**Legend Season Logs ({span})**", won]
    today_day = (window.start.date() + timedelta(days=today)).isoformat() if today is not None else None
    rows = season_table(summary, window, ranks, ends, today=today_day, rank_now=rank_now, cut_short=cut_short)
    shown: list[str] = []
    if len(rows) == 1:
        e.description = "\n".join([*head, "No legend days recorded for this season."])
    else:
        body, dropped = rows[1:], 0
        while True:
            text = "\n".join([*head, rows[0], *body[dropped:]])
            if len(text) <= limit or len(body) - dropped <= 1:
                break
            dropped += 1
        e.description = text
        shown = body[dropped:]
    footer = []
    if today is not None:
        footer.append(f"Day {today + 1}/{(window.end.date() - window.start.date()).days}")
    if trophies_estimated:
        footer.append(FINAL_KEY)
    for mark, key in ((RESET_MARK, RESET_KEY), (PART_MARK, PART_KEY)):
        if any(mark in row for row in shown):
            footer.append(key)
    if footer:
        e.set_footer(text=SEP.join(footer))
    e.timestamp = now or datetime.now().astimezone()
    return e
