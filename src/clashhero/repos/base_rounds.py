"""CWL base drafting rules: which library base each lineup player gets for a round. Pure, no I/O."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass

UNKNOWN = None  # a player's current base is unknown (clan turned on mid-season)


@dataclass(frozen=True)
class LineupPlayer:
    tag: str
    name: str
    town_hall: int


@dataclass(frozen=True)
class LibraryBase:
    id: int
    town_hall: int
    name: str
    added_at: str  # ISO-8601, sorts chronologically as a string


@dataclass(frozen=True)
class Pick:
    player_tag: str
    base_id: int | None
    reason: str  # initial | schedule | three_star | kept | unknown | paused (a swap with nothing fresh)
    reused: bool = False


@dataclass(frozen=True)
class Draft:
    picks: tuple[Pick, ...]
    out_of_fresh: frozenset[int]  # Town Halls that ran out of fresh bases


def is_swap_round(round_no: int, swap_every: int) -> bool:
    if round_no <= 1 or swap_every <= 0:
        return False
    return (round_no - 1) % swap_every == 0


def pick_fresh(
    town_hall: int,
    library: Sequence[LibraryBase],
    *,
    taken: set[int],
    used: set[int],
    past_uses: Mapping[int, int],
    last_used: Mapping[int, str],
    reuse_when_out: bool,
    avoid: Collection[int] = (),
) -> tuple[int | None, bool]:
    """Best base for a Town Hall as (base id, reused); (None, False) when nothing is left. ``avoid``:
    bases picked only when there's no other."""
    same_th = [b for b in library if b.town_hall == town_hall and b.id not in taken]
    fresh = [b for b in same_th if b.id not in used]
    if fresh:
        best = min(
            fresh,
            key=lambda b: (
                b.id in avoid,
                past_uses.get(b.id, 0) != 0,
                past_uses.get(b.id, 0),
                b.added_at,
                b.id,
            ),
        )
        return best.id, False
    if reuse_when_out:
        reusable = [b for b in same_th if b.id in used]
        if reusable:
            return min(reusable, key=lambda b: (b.id in avoid, last_used.get(b.id, ""), b.id)).id, True
    return None, False


def turn(
    player: LineupPlayer,
    previous: Mapping[str, int | None],
    previous_th: Mapping[int, int],
    given: Collection[int],
    held_since: Mapping[str, int],
    given_away: Collection[str] = (),
) -> tuple[int, int]:
    """Who picks first, lowest number first, as there may not be a base for everybody: whoever has none,
    then whoever can't keep theirs (it's for another Town Hall, or a clanmate was ``given`` it, or has it
    since an earlier round: ``given_away``), then the swaps, and among them whoever has had their base the
    longest (``held_since``: the round they got it)."""
    if player.tag not in previous:
        return 0, 0
    base_id, th = previous[player.tag], player.town_hall
    can_keep = base_id is None or (
        previous_th.get(base_id, th) == th and base_id not in given and player.tag not in given_away
    )
    return (2 if can_keep else 1), held_since.get(player.tag, 0)


def draft_round(
    lineup: Sequence[LineupPlayer],
    *,
    round_no: int,
    previous: Mapping[str, int | None],
    previous_th: Mapping[int, int],
    library: Sequence[LibraryBase],
    used: set[int],
    past_uses: Mapping[int, int],
    last_used: Mapping[int, str],
    swap_every: int,
    only_three_starred: bool,
    three_starred: set[str],
    reuse_when_out: bool,
    mid_season_start: bool = False,
    others: Collection[int] = (),
    given: Collection[int] = (),
    given_away: Collection[str] = (),
    avoid: Collection[int] = (),
    held_since: Mapping[str, int] | None = None,
) -> Draft:
    """The players pick in the order of ``turn``; the draft lists them as ``lineup`` does. ``others``: the
    bases of clanmates who are in the round already, when ``lineup`` is only who came in later. ``given``:
    those they got in this round. ``given_away``: the players of ``lineup`` whose base a clanmate has by
    now. ``avoid``: as ``pick_fresh``. ``held_since``: as ``turn``."""
    # Every base a lineup player holds now is off limits: their own (no no-op swaps) and clanmates'.
    taken: set[int] = {previous[p.tag] for p in lineup if previous.get(p.tag) is not None} | set(others)
    picks: dict[str, Pick] = {}
    out_of_fresh: set[int] = set()
    swap_due = is_swap_round(round_no, swap_every)

    def picks_at(player: LineupPlayer) -> tuple[int, int]:
        return turn(player, previous, previous_th, given, held_since or {}, given_away)

    for player in sorted(lineup, key=picks_at):
        is_new = player.tag not in previous
        prev_id = None if is_new else previous[player.tag]

        reason: str | None
        if mid_season_start:
            reason = None  # first round the feature runs mid-season: nobody is swapped
        elif is_new:
            reason = "initial"
        elif prev_id is not None and previous_th.get(prev_id, player.town_hall) != player.town_hall:
            reason = "schedule"
        elif swap_due and (not only_three_starred or player.tag in three_starred):
            reason = "three_star" if only_three_starred else "schedule"
        elif prev_id is not None and (prev_id in given or player.tag in given_away):
            reason = "schedule"  # it was free while they were out: now a clanmate has it
        else:
            reason = None

        if reason is not None:
            base_id, reused = pick_fresh(
                player.town_hall,
                library,
                taken=taken,
                used=used,
                past_uses=past_uses,
                last_used=last_used,
                reuse_when_out=reuse_when_out,
                avoid=avoid,
            )
            if base_id is not None:
                taken.add(base_id)
                picks[player.tag] = Pick(player.tag, base_id, reason, reused)
                continue
            out_of_fresh.add(player.town_hall)
            # A new player gets no base; a swap is paused: they keep their base until one is fresh.
            picks[player.tag] = Pick(player.tag, prev_id, "initial" if is_new else "paused")
            continue

        picks[player.tag] = Pick(player.tag, prev_id, "kept" if prev_id is not None else "unknown")

    return Draft(tuple(picks[p.tag] for p in lineup), frozenset(out_of_fresh))
