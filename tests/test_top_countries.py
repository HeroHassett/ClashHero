"""The option location of /top players and /top clans: a country is found the way people type it."""

from types import SimpleNamespace as NS

import coc
import pytest

from clashhero.cogs import legends as cog
from clashhero.utils.resolve import ResolveError

NAMES = {  # as in the game's list
    "AL": "Albania",
    "AP": "Asia",
    "AR": "Argentina",
    "AS": "American Samoa",
    "AT": "Austria",
    "AU": "Australia",
    "CG": "Congo (DRC)",
    "CD": "Congo (Republic)",
    "CI": "Côte d’Ivoire",
    "CZ": "Czech Republic",
    "DE": "Germany",
    "EC": "Ecuador",
    "GB": "United Kingdom",
    "GN": "Guinea",
    "GW": "Guinea-Bissau",
    "KP": "North Korea",
    "KR": "South Korea",
    "LC": "Saint Lucia",
    "LK": "Sri Lanka",
    "MO": "Macau",
    "NE": "Niger",
    "NG": "Nigeria",
    "NL": "Netherlands",
    "RE": "Réunion",
    "RU": "Russia",
    "SA": "Saudi Arabia",
    "ST": "São Tomé and Príncipe",
    "SZ": "Swaziland",
    "TM": "Turkmenistan",
    "TR": "Türkiye",
    "TT": "Trinidad and Tobago",
    "UA": "Ukraine",
    "AE": "United Arab Emirates",
    "US": "United States",
    "VC": "St. Vincent & Grenadines",
}
IDS = {name: 32000007 + i for i, name in enumerate(NAMES.values())}


class Game:
    """The game's list of places. ``down``: how many times it can't be read before that."""

    def __init__(self, down=0):
        self.down = down

    async def search_locations(self, *, limit=None):
        if self.down:
            self.down -= 1
            raise coc.Maintenance(NS(status=503, reason="", headers={}), {"reason": "inMaintenance"})
        countries = [
            {"id": IDS[name], "name": name, "isCountry": True, "countryCode": code}
            for code, name in NAMES.items()
        ]
        return [
            coc.Location(data=d) for d in ({"id": 32000000, "name": "Europe", "isCountry": False}, *countries)
        ]


@pytest.fixture
def top():
    return cog.Legends(NS(db=None, coc=Game()))


async def offered(top, typed):
    return [c.name for c in await top._location_autocomplete(None, typed)]


@pytest.mark.parametrize(
    ("typed", "country"),
    [
        ("us", "United States"),
        ("USA", "United States"),
        ("america", "United States"),
        ("uk", "United Kingdom"),
        ("engl", "United Kingdom"),
        ("great britain", "United Kingdom"),
        ("britain", "United Kingdom"),
        ("scotland", "United Kingdom"),
        ("wales", "United Kingdom"),
        ("united states of america", "United States"),
        ("turk", "Türkiye"),
        ("reunion", "Réunion"),
        ("ivory", "Côte d’Ivoire"),
        ("cote d'i", "Côte d’Ivoire"),
        ("cote divoire", "Côte d’Ivoire"),
        ("srilanka", "Sri Lanka"),
        ("sao", "São Tomé and Príncipe"),
        ("st vincent", "St. Vincent & Grenadines"),
        ("saint vincent", "St. Vincent & Grenadines"),
        ("st. lucia", "Saint Lucia"),
        ("st", "Saint Lucia"),
        ("trinidad & tobago", "Trinidad and Tobago"),
        ("holland", "Netherlands"),
        ("the netherlands", "Netherlands"),
        ("emirates", "United Arab Emirates"),
        ("ksa", "Saudi Arabia"),
        ("czechia", "Czech Republic"),
        ("eswatini", "Swaziland"),
        ("macao", "Macau"),
        ("korea", "South Korea"),
        ("s. korea", "South Korea"),
        ("n korea", "North Korea"),
        ("germany ", "Germany"),
        ("niger", "Niger"),
        ("bissau", "Guinea-Bissau"),
    ],
)
async def test_the_country_somebody_means_is_offered_first(top, typed, country):
    assert (await offered(top, typed))[0] == country


async def test_what_starts_like_that_is_offered_before_what_has_it_in_the_middle(top):
    assert await offered(top, "al") == ["Albania", "Australia"]
    assert await offered(top, "united") == ["United States", "United Arab Emirates", "United Kingdom"]
    assert (await offered(top, "e"))[0] == "Ecuador"  # one letter doesn't mean England or the Emirates
    assert await offered(top, "narnia") == [] and await offered(top, "europe") == []


async def test_global_is_only_offered_when_it_fits(top):
    assert (await offered(top, ""))[:2] == ["Global", "Albania"] and len(await offered(top, "")) == 25
    assert await offered(top, "glo") == ["Global"] and "Global" not in await offered(top, "al")


@pytest.mark.parametrize(
    ("typed", "country"),
    [
        ("germany", "Germany"),
        ("GERM", "Germany"),
        ("usa", "United States"),
        ("us", "United States"),
        ("Türkiye", "Türkiye"),
        ("turkey", "Türkiye"),
        ("Guinea", "Guinea"),
    ],
)
async def test_a_country_that_was_typed_and_not_picked(top, typed, country):
    location, _ = await top._location(typed)
    assert location == IDS[country]


async def test_a_picked_country_comes_with_its_flag(top):
    """As in /player info. A picked one is sent as its id; nobody has typed since the last restart."""
    picked = str(IDS["Germany"])
    assert await top._location(picked) == (IDS["Germany"], "🇩🇪 Germany")


async def test_what_the_game_calls_asia_has_no_flag(top):
    """It's among the countries, with a code of its own: that showed as the letters A and P."""
    assert await top._location("asia") == (IDS["Asia"], "Asia")


@pytest.mark.parametrize("country", ["Congo (DRC)", "Congo (Republic)"])
async def test_the_two_congos_have_no_flag(top, country):
    """In the game's list each has the other's code, so it stood next to the other's flag."""
    assert await top._location(country) == (IDS[country], country)


@pytest.mark.parametrize("typed", [None, "global", "Global "])
async def test_no_country_is_the_whole_world(top, typed):
    assert await top._location(typed) == ("global", "Global")


@pytest.mark.parametrize(
    ("typed", "answer"),
    [
        ("congo", "Several countries fit `congo`: pick one from the list."),
        ("United", "Several countries fit `United`: pick one from the list."),
        (
            "Narnia",
            "There's no country `Narnia` in the game's list. Type its first letters and pick it.",
        ),
    ],
)
async def test_a_text_that_isnt_one_country(top, typed, answer):
    with pytest.raises(ResolveError) as e:
        await top._location(typed)
    assert str(e.value) == answer


async def test_a_list_that_couldnt_be_read_is_asked_for_again(top):
    """It was empty until the next restart."""
    top.coc.down = 2
    assert await offered(top, "ger") == [] and await offered(top, "") == ["Global"]
    assert await offered(top, "ger") == ["Germany", "Niger", "Nigeria"]
