import logging

from clashhero.services import army as army_mod
from clashhero.services.army import parse_army

# Real battle-log codes (Nov 2026): a Legend I attack and a defense.
ATTACK = (
    "h1p9e17_48-2m1p16e34_4-6p17e49_43-7p4e52_60i1x188-1x63-1x76d1x2-1x70"
    "u6x57-1x63-5x65-8x8-2x10s3x109-2x98-1x9-2x120-1x5"
)
DEFENSE = (
    "h0p10e32_14-1p16e16_48-2p7e4_19-7p4e57_53i1x64-1x147d1x53-1x98"
    "u2x1-2x58-5x7-3x28-1x23-4x5-5x80-1x97-2x12-1x135-1x82-1x6s1x10-3x35-1x120-2x2-1x5-1x9"
)


def test_heroes_with_pets_and_equipment():
    a = parse_army(ATTACK)
    got = [(h.hero.name, h.pet and h.pet.name, [e.name for e in h.equipment]) for h in a.heroes]
    assert got == [
        ("Archer Queen", "Frosty", ["Giant Arrow", "Action Figure"]),
        ("Grand Warden", "Sneezy", ["Healing Tome", "Eternal Tome"]),
        ("Minion Prince", "Greedy Raven", ["Meteor Staff", "Dark Orb"]),
        ("Dragon Duke", "Phoenix", ["Fire Heart", "Revenge Deck"]),
    ]


def test_troops_spells_and_clan_castle():
    a = parse_army(ATTACK)
    assert [(u.name, u.count) for u in a.troops] == [
        ("Rocket Balloon", 6),
        ("Inferno Dragon", 1),
        ("Dragon Rider", 5),
        ("Dragon", 8),
        ("Minion", 2),
    ]
    assert [(u.name, u.count) for u in a.spells][:2] == [("Ice Block Spell", 3), ("Revive Spell", 2)]
    assert [u.name for u in a.cc_troops] == [
        "Inferno Dragon",
        "Ice Hound",
        "Sky Wagon",
    ]  # the siege machine last
    assert [u.name for u in a.cc_spells] == ["Rage Spell", "Overgrowth Spell"]


def test_newer_equipment_and_super_troops():
    d = parse_army(DEFENSE)
    assert [e.name for e in d.heroes[1].equipment] == ["Monolith Arrow", "Action Figure"]
    assert [e.name for e in d.heroes[3].equipment] == ["Flame Blower", "Rocket Backpack"]
    assert [u.name for u in d.cc_troops] == ["Super Valkyrie", "Super Yeti"]
    assert "Troop Launcher" in d.names() and "Dragon Duke" in d.names()


def test_blizzard_axe():
    # Real TH19 attacks (Dec 10 2026, the day the Craft Event brought the Barbarian King's
    # Legendary Blizzard Axe): equipment 63, only ever on the King, in either slot.
    first = parse_army(
        "h0p9e32_63-1p11e16_48-2p8e4_19-7p4e59_56i1x135-1x57-2x109d1x53-2x120"
        "u2x58-1x203-1x12-3x5-3x28-2x6-4x204-3x1-1x82-1x23-1x10s1x9-3x2-3x35-1x5"
    )
    king = first.heroes[0]
    assert king.hero.name == "Barbarian King" and king.equipment[1].name == "Blizzard Axe"
    assert not first.unknown()
    second = parse_army(
        "h0p8e63_8-1p16e48_16-2p7e19_4-7p4e59_60i4x58d2x98u8x7-5x80-1x135-1x97-1x28-2x109s2x98-3x2-1x5"
    )
    assert second.heroes[0].equipment[0].name == "Blizzard Axe"


def test_ruin_witch():
    from clashhero.services.army import housing_space

    a = parse_army("u4x109-1x0")
    assert [(u.name, u.count) for u in a.troops] == [("Ruin Witch", 4), ("Barbarian", 1)]
    assert housing_space("troop", 109) == 26


def test_angry_and_heroic_spells():
    # Real TH19 attacks (Dec 2026): a Heroic Spell in the army, Angry Spells from the clan castle.
    own = parse_army("h1p8e48_20-2p16e4_24-4p10e12_40-7p4e52_56u5x147-3x7-1x58-1x97-2x150s1x153-4x35")
    assert [(u.name, u.count) for u in own.spells] == [("Heroic Spell", 1), ("Invisibility Spell", 4)]
    cc = parse_army(
        "h1p9e39_48-2p16e19_24-4p4e13_40-7p11e60_52i1x26-1x64-1x147d2x123-1x98"
        "u2x197-7x147-3x5-3x10-5x7-1x135s3x109-4x98"
    )
    assert [(u.name, u.count) for u in cc.cc_spells] == [("Angry Spell", 2), ("Revive Spell", 1)]


def test_frost_yeti_and_the_newer_units_housing():
    from clashhero.services.army import housing_space

    # Real TH19 attack (Dec 2026): the event's 30 Frost Yetis and the Sky Wagon take no army camp
    # space; the rest fills the 352.
    a = parse_army(
        "h1p9e48_17-2m1p16e5_4-6p17e49_43-7p4e53_59u30x208-16x199-1x76-3x63-1x188-3x1-4x10s3x10-1x120-1x5"
    )
    assert (a.troops[0].name, a.troops[0].count) == ("Frost Yeti", 30)
    assert not a.unknown()
    assert sum(u.count * housing_space("troop", u.id) for u in a.troops) == 352
    assert housing_space("spell", 123) == 1  # Angry Spell
    assert housing_space("spell", 153) == 2  # Heroic Spell


def test_momma_from_the_mass_troop_event():
    from clashhero.services.army import housing_space

    # Real TH16 attack from the M.O.M.M.A Mass Troop Event (Nov 9 2026): the 25 free M.O.M.M.As
    # sit beside 12 Dragons and 16 Balloons, which fill the 320 on their own.
    a = parse_army("h1p3e48_20i1x62u25x90-12x8-16x5s4x2-1x5")
    assert (a.troops[0].name, a.troops[0].count) == ("M.O.M.M.A", 25)
    assert not a.unknown()
    assert sum(u.count * housing_space("troop", u.id) for u in a.troops) == 320


def test_siege_machines_take_no_army_space():
    from types import SimpleNamespace

    from clashhero.cogs._info_embeds import summarize_army
    from clashhero.services.army import housing_space

    # Real Legend League attack (Dec 2026): a full TH19 army with a Siege Barracks.
    code = (
        "h0p8e14_8-1p9e48_39-2p7e24_19-7p4e60_59i2x26-1x64d2x5-2x109"
        "u1x75-1x58-7x147-1x97-3x123-1x82-2x28-2x1s5x98-1x9"
    )
    s = summarize_army(SimpleNamespace(link=code))
    assert (s.troop_space, s.spell_space) == (352, 11)
    assert housing_space("troop", 75) == housing_space("troop", 51) == 0


def test_siege_machines_come_after_the_other_troops():
    """The game's codes have them anywhere; everybody writes down the troops first."""
    a = parse_army("u1x75-7x147-1x999-1x188-3x123i1x62-2x26-1x208")
    assert [u.name for u in a.troops] == ["Super Yeti", None, "Druid", "Siege Barracks", "Sky Wagon"]
    assert [u.name for u in a.cc_troops] == ["Super Barbarian", "Frost Yeti", "Stone Slammer"]


def test_full_link_and_bad_input():
    link = "https://link.clashofclans.com/en?action=CopyArmy&army=u10x0-2x3s1x9-3x2"
    a = parse_army(link)
    assert [(u.name, u.count) for u in a.troops] == [("Barbarian", 10), ("Giant", 2)]
    assert [(u.name, u.count) for u in a.spells] == [("Poison Spell", 1), ("Rage Spell", 3)]
    assert not parse_army(None) and not parse_army("") and not parse_army("garbage")


def test_unknown_ids_are_kept_and_logged_once(caplog):
    army_mod._reported.discard(("troop", 999))
    with caplog.at_level(logging.WARNING, logger="clashhero.services.army"):
        a = parse_army("u3x999-1x0")
        parse_army("u1x999")
    assert (a.troops[0].name, a.troops[0].label, a.troops[0].count) == (None, "New troop", 3)
    assert sum("troop id 999" in r.getMessage() for r in caplog.records) == 1


async def test_summary_names_units_newer_than_coc_py():
    import coc

    from clashhero.cogs._info_embeds import summarize_army

    client = coc.Client()
    client._load_static()
    s = summarize_army(client.parse_army_link("h7p17e52_60u1x0-2x10i1x188s2x2"))
    assert s.heroes == [("Dragon Duke", "Greedy Raven", ["Fire Heart", "Revenge Deck"])]
    assert s.troops == [("Barbarian", 1, 1), ("Minion", 2, 2)]
    assert s.cc_troops == [("Sky Wagon", 1)]
    assert (s.troop_space, s.spell_space) == (5, 4)
