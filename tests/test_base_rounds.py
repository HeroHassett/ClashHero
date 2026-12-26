from clashhero.repos.base_rounds import (
    UNKNOWN,
    LibraryBase,
    LineupPlayer,
    draft_round,
    is_swap_round,
    pick_fresh,
)


def _lib(*specs):
    return [LibraryBase(i, th, f"Base {i}", added) for i, th, added in specs]


def _draft(lineup, library, **kw):
    args = dict(
        round_no=1,
        previous={},
        previous_th={},
        used=set(),
        past_uses={},
        last_used={},
        swap_every=1,
        only_three_starred=False,
        three_starred=set(),
        reuse_when_out=False,
    )
    args.update(kw)
    return draft_round(lineup, library=library, **args)


def _players(*tags, th=16):
    return [LineupPlayer(t, f"Name {t}", th) for t in tags]


def test_day_one_everyone_fresh_matched_and_unique():
    library = _lib((1, 16, "2026-01-01"), (2, 16, "2026-01-02"), (3, 16, "2026-01-03"), (4, 16, "2026-01-04"))
    draft = _draft(_players("#P1", "#P2", "#P3"), library)
    ids = [p.base_id for p in draft.picks]
    assert len(set(ids)) == 3 and None not in ids
    assert all(p.reason == "initial" for p in draft.picks)
    assert draft.out_of_fresh == frozenset()


def test_swap_rounds():
    def rounds(k):
        return [r for r in range(1, 8) if is_swap_round(r, k)]

    assert rounds(1) == [2, 3, 4, 5, 6, 7]
    assert rounds(2) == [3, 5, 7]
    assert rounds(3) == [4, 7]
    assert rounds(0) == []


def test_kept_between_swaps():
    library = _lib((1, 16, "a"), (2, 16, "b"), (3, 16, "c"), (4, 16, "d"))
    prev = {"#P1": 1, "#P2": 2}
    draft = _draft(
        _players("#P1", "#P2"),
        library,
        round_no=2,
        swap_every=2,
        previous=prev,
        previous_th={1: 16, 2: 16},
        used={1, 2},
    )
    assert [(p.player_tag, p.base_id, p.reason) for p in draft.picks] == [
        ("#P1", 1, "kept"),
        ("#P2", 2, "kept"),
    ]


def test_only_three_starred_swaps_only_them():
    library = _lib((1, 16, "a"), (2, 16, "b"), (3, 16, "c"), (4, 16, "d"))
    draft = _draft(
        _players("#P1", "#P2"),
        library,
        round_no=3,
        swap_every=1,
        only_three_starred=True,
        three_starred={"#P2"},
        previous={"#P1": 1, "#P2": 2},
        previous_th={1: 16, 2: 16},
        used={1, 2},
    )
    by_tag = {p.player_tag: p for p in draft.picks}
    assert (by_tag["#P1"].base_id, by_tag["#P1"].reason) == (1, "kept")
    assert by_tag["#P2"].reason == "three_star"
    assert by_tag["#P2"].base_id in {3, 4}


def test_freshness_excludes_used_and_taken():
    library = _lib((1, 16, "a"), (2, 16, "b"), (3, 16, "c"))
    draft = _draft(_players("#P1", "#P2"), library, used={1})
    ids = [p.base_id for p in draft.picks]
    assert sorted(ids) == [2, 3]
    assert pick_fresh(16, library, taken={2}, used={1}, past_uses={}, last_used={}, reuse_when_out=False) == (
        3,
        False,
    )


def test_order_prefers_never_used_then_fewest_then_oldest():
    library = _lib(
        (1, 16, "2026-01-01"),
        (2, 16, "2026-01-02"),
        (3, 16, "2026-01-03"),
        (4, 16, "2026-01-03"),
        (5, 16, "2026-01-04"),
    )
    past = {1: 3, 2: 1, 3: 1, 4: 1}  # 5 never used by this clan

    def pick(taken):
        return pick_fresh(
            16, library, taken=taken, used=set(), past_uses=past, last_used={}, reuse_when_out=False
        )[0]

    assert pick(set()) == 5  # never used first
    assert pick({5}) == 2  # fewest uses, oldest added
    assert pick({5, 2}) == 3  # tie on added_at broken by id
    assert pick({5, 2, 3}) == 4
    assert pick({5, 2, 3, 4}) == 1


def test_town_hall_change_gets_fresh():
    library = _lib((1, 15, "a"), (2, 16, "b"))
    draft = _draft(
        _players("#P1", th=16),
        library,
        round_no=2,
        swap_every=0,
        previous={"#P1": 1},
        previous_th={1: 15},
        used={1},
    )
    assert [(p.base_id, p.reason) for p in draft.picks] == [(2, "schedule")]


def test_last_fresh_base_goes_to_one_player_and_notice_once():
    library = _lib((1, 16, "a"), (2, 16, "b"), (3, 16, "c"))
    draft = _draft(
        _players("#P1", "#P2"),
        library,
        round_no=2,
        swap_every=1,
        previous={"#P1": 1, "#P2": 2},
        previous_th={1: 16, 2: 16},
        used={1, 2},
    )
    assert [(p.player_tag, p.base_id, p.reason) for p in draft.picks] == [
        ("#P1", 3, "schedule"),
        ("#P2", 2, "paused"),  # their swap waits for a fresh base; they keep theirs meanwhile
    ]
    assert draft.out_of_fresh == frozenset({16})


def test_swap_with_nothing_fresh_is_paused_not_kept():
    """A swap that was due but found no fresh base is "paused" (kept with the previous base, or
    none known), so a re-pick can retry it; a player with no swap due is "kept" as before."""
    library = _lib((1, 16, "a"), (2, 16, "b"), (3, 15, "c"))
    kw = dict(previous_th={1: 16, 2: 16, 3: 15}, used={1, 2, 3})
    scheduled = _draft(
        _players("#P1", "#P2"), library, round_no=2, swap_every=1, previous={"#P1": 1, "#P2": UNKNOWN}, **kw
    )
    assert [(p.base_id, p.reason) for p in scheduled.picks] == [(1, "paused"), (None, "paused")]
    gated = _draft(
        _players("#P1", "#P2"),
        library,
        round_no=2,
        swap_every=1,
        only_three_starred=True,
        three_starred={"#P2"},
        previous={"#P1": 1, "#P2": 2},
        **kw,
    )
    assert [(p.base_id, p.reason) for p in gated.picks] == [(1, "kept"), (2, "paused")]
    new_th = _draft(_players("#P1"), library, round_no=2, swap_every=0, previous={"#P1": 3}, **kw)
    assert [(p.base_id, p.reason) for p in new_th.picks] == [(3, "paused")]  # a TH change waits too
    no_swap = _draft(_players("#P1"), library, round_no=2, swap_every=2, previous={"#P1": 1}, **kw)
    assert [(p.base_id, p.reason) for p in no_swap.picks] == [(1, "kept")]
    assert no_swap.out_of_fresh == frozenset()


def test_reuse_when_out_takes_least_recently_used():
    library = _lib((1, 16, "a"), (2, 16, "b"), (3, 16, "c"))
    last = {1: "2026-03-02", 2: "2026-03-01", 3: "2026-03-03"}
    got = pick_fresh(
        16, library, taken={3}, used={1, 2, 3}, past_uses={}, last_used=last, reuse_when_out=True
    )
    assert got == (2, True)
    none = pick_fresh(
        16, library, taken=set(), used={1, 2, 3}, past_uses={}, last_used=last, reuse_when_out=False
    )
    assert none == (None, False)


def test_mid_season_start_keeps_unknown_bases():
    library = _lib((1, 16, "a"), (2, 16, "b"), (3, 16, "c"))
    lineup = _players("#P1", "#P2")
    previous = {"#P1": UNKNOWN, "#P2": UNKNOWN}
    first = _draft(lineup, library, round_no=3, swap_every=1, previous=previous, mid_season_start=True)
    assert [(p.base_id, p.reason) for p in first.picks] == [(None, "unknown"), (None, "unknown")]
    assert first.out_of_fresh == frozenset()
    kept = _draft(lineup, library, round_no=4, swap_every=2, previous=previous)
    assert [(p.base_id, p.reason) for p in kept.picks] == [(None, "unknown"), (None, "unknown")]
    swapped = _draft(lineup, library, round_no=5, swap_every=2, previous=previous)
    assert all(p.base_id is not None and p.reason == "schedule" for p in swapped.picks)
    assert len({p.base_id for p in swapped.picks}) == 2


def test_new_player_in_later_round_gets_fresh():
    library = _lib((1, 16, "a"), (2, 16, "b"), (3, 16, "c"))
    draft = _draft(
        _players("#P1", "#P2"),
        library,
        round_no=3,
        swap_every=2,
        previous={"#P1": 1},
        previous_th={1: 16},
        used={1},
    )
    by_tag = {p.player_tag: p for p in draft.picks}
    assert by_tag["#P2"].reason == "initial" and by_tag["#P2"].base_id in {2, 3}


def test_reuse_never_hands_out_a_base_someone_currently_holds():
    library = _lib((1, 16, "a"), (2, 16, "b"))
    kw = dict(
        round_no=2,
        swap_every=1,
        reuse_when_out=True,
        used={1, 2},
        previous_th={1: 16, 2: 16},
    )
    # A holds 2, B holds 1; 1 is the least recently used, so it used to go to A while B still held it.
    both = _draft(
        _players("#P1", "#P2"),
        library,
        previous={"#P1": 2, "#P2": 1},
        last_used={1: "2026-01-01", 2: "2026-02-01"},
        **kw,
    )
    ids = [p.base_id for p in both.picks]
    assert ids == [2, 1] and len(set(ids)) == 2
    assert all(p.reason == "paused" and not p.reused for p in both.picks)
    assert both.out_of_fresh == frozenset({16})

    # A lone swapper whose own base is the only one of their Town Hall keeps it, not a "reused" no-op.
    alone = _draft(
        _players("#P1"),
        _lib((1, 16, "a")),
        previous={"#P1": 1},
        last_used={1: "2026-01-01"},
        **kw,
    )
    assert [(p.base_id, p.reason, p.reused) for p in alone.picks] == [(1, "paused", False)]
    assert alone.out_of_fresh == frozenset({16})


def test_a_later_draft_leaves_the_bases_of_the_others_in_the_round_alone():
    """A player who comes into the lineup is drafted alone: what the others have isn't free."""
    library = _lib((1, 16, "a"), (2, 16, "b"), (3, 16, "c"))
    draft = _draft(_players("#P3"), library, others={1, 2})
    assert [p.base_id for p in draft.picks] == [3]
    draft = _draft(_players("#P3"), library, others={1, 2, 3})
    assert [p.base_id for p in draft.picks] == [None] and draft.out_of_fresh == {16}


def test_a_base_a_clanmate_was_given_in_this_round_is_swapped():
    """#P1 kept base 1 until they were taken out; a clanmate got it, and #P1 is back."""
    library = _lib((1, 16, "a"), (2, 16, "b"))
    kw = dict(round_no=2, swap_every=2, previous={"#P1": 1}, previous_th={1: 16}, others={1})
    draft = _draft(_players("#P1"), library, given={1}, **kw)
    assert [(p.base_id, p.reason) for p in draft.picks] == [(2, "schedule")]
    draft = _draft(_players("#P1"), library[:1], given={1}, **kw)  # no other one is left
    assert [(p.base_id, p.reason) for p in draft.picks] == [(1, "paused")]
    draft = _draft(_players("#P1"), library, **kw)  # the clanmate has had it since an earlier round
    assert [(p.base_id, p.reason) for p in draft.picks] == [(1, "kept")]


def test_a_base_to_avoid_is_picked_only_when_there_is_no_other():
    library = _lib((1, 16, "a"), (2, 16, "b"))
    draft = _draft(_players("#P3", "#P4"), library, avoid={1})
    assert [p.base_id for p in draft.picks] == [2, 1]


def test_a_base_to_avoid_is_reused_last():
    library = _lib((1, 16, "a"), (2, 16, "b"))
    draft = _draft(
        _players("#P3", "#P4"),
        library,
        used={1, 2},
        last_used={1: "2026-01-01", 2: "2026-02-01"},
        reuse_when_out=True,
        avoid={1},
    )
    assert [p.base_id for p in draft.picks] == [2, 1]


# ------------------------------------------------------------------ who comes first


def _picks(draft):
    return [(p.player_tag, p.base_id, p.reason) for p in draft.picks]


def test_the_last_fresh_base_goes_to_the_player_who_has_none():
    """A swap can wait, a player new in the lineup can't; the picks stay in the lineup's order."""
    library = _lib((1, 16, "a"), (2, 16, "b"), (3, 16, "c"))
    draft = _draft(
        _players("#P1", "#P2", "#P3"),
        library,
        round_no=2,
        previous={"#P1": 1, "#P2": 2},
        previous_th={1: 16, 2: 16},
        used={1, 2},
    )
    assert _picks(draft) == [("#P1", 1, "paused"), ("#P2", 2, "paused"), ("#P3", 3, "initial")]


def test_a_new_town_hall_comes_before_the_swaps():
    library = _lib((1, 16, "a"), (2, 15, "b"), (3, 16, "c"))
    draft = _draft(
        _players("#P1", "#P2"),
        library,
        round_no=2,
        previous={"#P1": 1, "#P2": 2},
        previous_th={1: 16, 2: 15},
        used={1, 2},
    )
    assert _picks(draft) == [("#P1", 1, "paused"), ("#P2", 3, "schedule")]


def test_whoever_lost_their_base_to_a_clanmate_comes_before_the_swaps():
    library = _lib((1, 16, "a"), (2, 16, "b"), (3, 16, "c"))
    draft = _draft(
        _players("#P1", "#P2"),
        library,
        round_no=2,
        previous={"#P1": 1, "#P2": 2},
        previous_th={1: 16, 2: 16},
        used={1, 2},
        given={2},
    )
    assert _picks(draft) == [("#P1", 1, "paused"), ("#P2", 3, "schedule")]


def test_whoever_lost_their_base_while_they_sat_out_comes_before_the_swaps_too():
    """In an earlier round, that is: #P3 has it now."""
    library = _lib((1, 16, "a"), (2, 16, "b"), (3, 16, "c"))
    draft = _draft(
        _players("#P1", "#P2", "#P3"),
        library,
        round_no=3,
        previous={"#P1": 1, "#P2": 2, "#P3": 2},
        previous_th={1: 16, 2: 16},
        used={1, 2},
        given_away={"#P2"},
    )
    assert _picks(draft) == [("#P1", 1, "paused"), ("#P2", 3, "schedule"), ("#P3", 2, "paused")]


def test_whoever_has_had_their_base_the_longest_is_swapped_first():
    library = _lib((1, 16, "a"), (2, 16, "b"), (3, 16, "c"))
    draft = _draft(
        _players("#P1", "#P2"),
        library,
        round_no=3,
        previous={"#P1": 1, "#P2": 2},
        previous_th={1: 16, 2: 16},
        used={1, 2},
        held_since={"#P1": 2, "#P2": 1},
    )
    assert _picks(draft) == [("#P1", 1, "paused"), ("#P2", 3, "schedule")]


def test_everybody_gets_a_new_base_while_there_are_enough():
    library = _lib((1, 16, "a"), (2, 15, "b"), (3, 16, "c"), (4, 16, "d"), (5, 16, "e"))
    draft = _draft(
        _players("#P1", "#P2", "#P3"),
        library,
        round_no=2,
        previous={"#P1": 1, "#P2": 2},
        previous_th={1: 16, 2: 15},
        used={1, 2},
        held_since={"#P1": 1, "#P2": 1},
    )
    assert {p.base_id for p in draft.picks} == {3, 4, 5} and not draft.out_of_fresh


def _season(players, bases):
    """Seven rounds with Reuse on in which everybody plays: who has which base in each."""
    library = _lib(*((n, 16, f"{n:03d}") for n in range(1, bases + 1)))
    held, since, last_used, rounds = {}, {}, {}, []
    for number in range(1, 8):
        draft = _draft(
            _players(*(f"#P{n}" for n in range(players))),
            library,
            round_no=number,
            previous=held,
            previous_th={b.id: 16 for b in library},
            used=set(last_used),
            last_used=last_used,
            held_since=since,
            reuse_when_out=True,
        )
        since = since | {p.player_tag: number for p in draft.picks if p.reason != "paused"}
        held = {p.player_tag: p.base_id for p in draft.picks}
        last_used = last_used | dict.fromkeys(held.values(), f"round {number}")
        rounds.append(held)
    return rounds


def test_reused_bases_go_round_the_whole_clan():
    """14 players and 20 bases: the few that are free don't go to the same few players each time."""
    rounds = _season(14, 20)
    assert min(len({held[tag] for held in rounds}) for tag in rounds[0]) >= 3


def test_nobody_is_given_a_base_that_a_clanmate_has_or_just_had():
    rounds = _season(14, 20)
    for before, now in zip([{}, *rounds], rounds, strict=False):
        assert len(set(now.values())) == 14
        swapped = {tag: base for tag, base in now.items() if base != before.get(tag)}
        assert not set(swapped.values()) & set(before.values())
