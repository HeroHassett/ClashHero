"""Shared text helpers: widths of real player names, safe clipping, table cells, long lists and
the account switcher."""

from types import SimpleNamespace as NS

import discord
import pytest

from clashhero.cogs import _accounts_ui as ui
from clashhero.cogs._base import send_embeds
from clashhero.services.emojis import EMOJIS
from clashhero.utils import fmt
from clashhero.utils.resolve import clans_autocomplete
from clashhero.utils.style import list_embeds

FAMILY = "👨‍👩‍👧‍👦"


@pytest.mark.parametrize(
    ("name", "width"),
    [
        ("HeroHassett", 11),
        ("江上叶落", 8),  # wide
        ("Bo✨Butter", 10),  # ✨ is a wide emoji
        ("☝POINTER☝", 11),  # drawn as colour emoji on phones
        ("❤️Love", 6),  # heart + emoji variation selector
        ("👍🏽ok", 4),  # skin tone joins the emoji
        (FAMILY, 2),  # one emoji made of four
        ("🇺🇸", 2),  # a flag is two letters drawn as one
        ("สวัสดี", 4),  # Thai vowel and tone marks take no room
        ("Zoé", 3),  # combining accent
        ("‮evil", 4),  # right-to-left override draws nothing
        ("soft­hyphen", 10),
        ("★★☆", 3),  # star text, not emoji
    ],
)
def test_display_width(name, width):
    assert fmt.display_width(name) == width


def test_clip_never_splits_a_character():
    assert fmt.clip("HeroHassett", 6) == "HeroH…"
    assert fmt.clip("江上叶落江上", 7) == "江上叶…"  # 6 columns + the ellipsis
    assert fmt.clip(f"ab{FAMILY}cd", 4) == "ab…"  # the family stays whole or goes whole
    assert fmt.clip("🇺🇸🇩🇪🇫🇷", 5) == "🇺🇸🇩🇪…"
    assert fmt.clip("Zoééé", 4) == "Zoé…"  # accents stay on their letter
    assert fmt.clip("short", 10) == "short"


def test_cell_text():
    assert fmt.cell_text("Ｈ Ｉ Ｍ Ａ Ｗ Ａ Ｒ Ｉ") == "H I M A W A R I"
    assert fmt.cell_text("𝓕𝓪𝓷𝓬𝔂 𝐁𝐨𝐥𝐝") == "Fancy Bold"
    assert fmt.cell_text("‮evil`name") == "evil'name"
    assert fmt.cell_text("江上✨叶落", 7) == "江上✨…"
    assert fmt.cell_text(None) == fmt.cell_text("  ") == fmt.MISSING
    assert fmt.cell_text("Old Jack™") == "Old Jack™"  # only letter styles are folded


@pytest.mark.parametrize(
    ("typed", "shown"),
    [
        ("5 ★ *clan* __join__", r"5 ★ \*clan\* \_\_join\_\_"),
        ("[Free gems](https://a.example)", r"[Free gems]\(https://a.example)"),
        # every link, not only the first one on the line
        (
            "[x](https://a.example) [Appeal](https://b.example)",
            r"[x]\(https://a.example) [Appeal]\(https://b.example)",
        ),
        ("[x](https://a.example) **b** (c)", r"[x]\(https://a.example) \*\*b\*\* (c)"),
        ("[**x**](https://a.example)", r"[\*\*x\*\*]\(https://a.example)"),
        ("https://a.example/a_b", "https://a.example/a_b"),  # still opens, and shows where it leads
        (None, ""),
    ],
)
def test_plain_text_is_shown_as_typed(typed, shown):
    assert fmt.plain_text(typed) == shown


def test_a_table_without_rows_is_a_sentence_not_bare_column_heads():
    assert fmt.table([], ["#", "NAME"]) == "Nothing recorded yet."


def test_table_escapes_backticks():
    text = fmt.table([["a```b", 1]], ["NAME", "N"])
    assert text.count("```") == 2 and "a'''b" in text


def test_list_embeds_page_whole_lines():
    lines = [f"line {i} " + "x" * 90 for i in range(100)]
    embeds = list_embeds("Reminders", lines, limit=1000)
    assert len(embeds) > 1 and embeds[0].title == f"Reminders (1/{len(embeds)})"
    joined = "\n".join(e.description for e in embeds).split("\n")
    assert joined == lines  # nothing cut, nothing dropped
    assert all(len(e.description) <= 1000 for e in embeds)
    assert list_embeds("Empty", [], empty="None set up.")[0].description == "None set up."
    assert list_embeds("One", ["a"])[0].title == "One"


def test_list_embeds_set_notes_apart_from_the_list():
    assert list_embeds("Boards", ["a", "b"], notes=["Up to date"])[0].description == "Up to date\n\na\nb"
    assert list_embeds("Boards", ["a", "b"], notes=[])[0].description == "a\nb"
    assert list_embeds("Boards", [], empty="None yet.", notes=["Up to date"])[0].description == "None yet."


async def test_send_embeds_splits_messages():
    sent = []

    class Response:
        done = False

        def is_done(self):
            return self.done

        async def send_message(self, **kw):
            self.done = True
            sent.append(("reply", kw))

    async def follow(**kw):
        sent.append(("followup", kw))

    inter = NS(response=Response(), followup=NS(send=follow))
    embeds = [discord.Embed(description="x" * 1500) for _ in range(12)]
    await send_embeds(inter, embeds, ephemeral=True)
    assert sent[0][0] == "reply" and all(kind == "followup" for kind, _ in sent[1:])
    assert sum(len(kw["embeds"]) for _, kw in sent) == 12
    assert all(sum(len(e) for e in kw["embeds"]) <= 6000 and kw["ephemeral"] for _, kw in sent)


def test_account_options(monkeypatch):
    monkeypatch.setitem(EMOJIS._by_name, "th19", "<:th19:1234567890123456789>")
    rows = [{"player_tag": f"#P{i}", "name": f"Acc {i}", "town_hall": 19 if i % 2 else 18} for i in range(30)]
    opts = ui.account_options(rows, "#P29")
    assert len(opts) == 25 and opts[-1].value == "#P29" and opts[-1].default  # the shown one stays
    assert sum(o.default for o in opts) == 1
    assert (opts[0].label, opts[0].description, opts[0].emoji) == ("Acc 0", "#P0 · TH18", None)
    assert (
        opts[1].emoji.id == 1234567890123456789 and opts[1].description == "#P1"
    )  # the icon replaces "TH19"
    unnamed = ui.account_options([{"player_tag": "#X", "name": None, "town_hall": None}], None)[0]
    assert (unnamed.label, unnamed.description, unnamed.default) == ("#X", "#X", False)


async def test_clans_autocomplete_completes_the_last_word():
    rows = [
        {"clan_tag": "#AAA", "name": "Alpha", "alias": "AH1"},
        {"clan_tag": "#BBB", "name": "Bravo", "alias": "AH2"},
        {"clan_tag": "#CCC", "name": None, "alias": None},
    ]

    async def clan_rows(guild_id):
        return rows

    inter = NS(client=NS(db=NS(get_guild_clan_rows=clan_rows)), guild_id=1)
    first = await clans_autocomplete(inter, "Al")
    assert [c.value for c in first] == ["AH1"]
    more = await clans_autocomplete(inter, "AH1 br")
    assert [c.value for c in more] == ["AH1 AH2"]
    rest = await clans_autocomplete(inter, "AH1 ")
    assert [c.value for c in rest] == ["AH1 AH2", "AH1 #CCC"]  # AH1 isn't offered twice
    assert "None" not in " ".join(c.name for c in rest) and "?" not in rest[1].name
