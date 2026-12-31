"""The website (docs/, published by GitHub Pages): its links, pictures, descriptions and first steps."""

import importlib.util
import io
import re
import sys
from pathlib import Path

import pytest
from PIL import Image

from clashhero.commands_doc import GET_STARTED, build
from clashhero.commands_doc import GUIDES as TOPICS

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
CONFIG = (DOCS / "_config.yml").read_text()
LAYOUT = (DOCS / "_layouts" / "default.html").read_text()
STYLE = (DOCS / "assets" / "css" / "style.css").read_text()
SEARCH = (DOCS / "_includes" / "command-search.html").read_text()
HOME = (DOCS / "index.html").read_text()
README = (ROOT / "README.md").read_text()
PAGES = sorted(p for p in DOCS.iterdir() if p.suffix in (".html", ".md"))
NOT_FOUND = DOCS / "404.html"  # what GitHub Pages shows for a wrong address
LEGAL = {DOCS / "privacy-policy.md", DOCS / "terms-of-service.md"}
GUIDES = [ROOT / "README.md", ROOT / "CONTRIBUTING.md", *(p for p in PAGES if p not in LEGAL)]
BRITISH = re.compile(r"\w*(?:anonymis|behaviour|colour|defence|organis|recognis|summaris)\w*", re.IGNORECASE)


def links(text):
    """The addresses on this website that a page or the layout links to, such as /commands or /#features."""
    return re.findall(r"""<a [^>]*href="\{\{ '(/[^']*)' \| relative_url \}\}\"""", text)


def page_at(address):
    """The file behind an address: / is index.html, /commands is commands.md."""
    name = address.strip("/") or "index"
    return next((p for p in PAGES if p.stem == name), None)


def pictures():
    """(where it's named, the <img> tag, the files in it) for the website and the README."""
    website = [(page, DOCS) for page in (*PAGES, DOCS / "_layouts" / "default.html")]
    for page, folder in [(ROOT / "README.md", ROOT), *website]:
        for tag in re.findall(r"<img [^>]+>", page.read_text()):
            names = re.findall(r"[\w/-]+\.(?:webp|jpg|png)", tag)
            yield page.name, tag, [folder / name.lstrip("/") for name in names]


@pytest.fixture
def card_script(monkeypatch):
    """scripts/draw_website_cards.py, loaded as a module."""
    path = ROOT / "scripts" / "draw_website_cards.py"
    spec = importlib.util.spec_from_file_location("draw_website_cards", path)
    script = importlib.util.module_from_spec(spec)
    monkeypatch.setattr(sys, "path", list(sys.path))  # it adds src/ to the path
    spec.loader.exec_module(script)
    return script


def luminance(color):
    parts = [int(color[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    r, g, b = (c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in parts)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def strings(module):
    """What a module can say: its strings, without docstrings and comments."""
    import ast

    tree = ast.parse(module.read_text())
    docstrings = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr)}
    constants = [node for node in ast.walk(tree) if isinstance(node, ast.Constant)]
    return [c.value for c in constants if isinstance(c.value, str) and id(c) not in docstrings]


def test_every_page_can_be_reached_from_every_other():
    linked = {page_at(address.partition("#")[0]) for address in links(LAYOUT)}
    assert linked == set(PAGES) - {NOT_FOUND}


def test_links_between_the_pages_lead_somewhere():
    for source in (LAYOUT, *(p.read_text() for p in PAGES if p.suffix == ".html")):
        for address in links(source):
            path, _, anchor = address.partition("#")
            if (DOCS / path.lstrip("/")).is_file():  # a picture in full size
                continue
            page = page_at(path)
            assert page, address
            assert not anchor or f'id="{anchor}"' in page.read_text(), address
    for page in (*GUIDES, *LEGAL):
        for path in re.findall(r"\]\(([\w./-]+)(?:#[\w-]+)?\)", page.read_text()):
            assert (page.parent / path).is_file(), (page.name, path)


def test_a_wrong_address_shows_a_page_with_ways_on():
    page = NOT_FOUND.read_text()
    assert "permalink: /404.html\n" in page and len(links(page)) >= 3


def test_every_picture_is_there_and_described():
    for where, tag, files in pictures():
        assert files and all(f.is_file() for f in files), (where, tag)
        [description] = re.findall(r'alt="([^"]*)"', tag)
        # The logo stands next to the name: read out as well, it would only say the same twice.
        assert description or files[0].stem == "logo-256", (where, tag)


def test_pictures_have_the_size_the_page_says():
    """A page keeps a picture's place free by its shape, and picks one of several files by their widths."""
    for where, tag, files in pictures():
        if size := re.search(r'width="(\d+)" height="(\d+)"', tag):
            width, height = Image.open(files[0]).size
            assert abs(width / height - int(size[1]) / int(size[2])) < 0.01, (where, tag)
        for name, width in re.findall(r"'/([^']+)' \| relative_url \}\} (\d+)w", tag):
            assert Image.open(DOCS / name).width == int(width), (where, name)


def test_a_link_preview_shows_the_whole_name():
    """In the shape most places use, so that nothing is cut off at the sides."""
    [name] = re.findall(r"""og:image" content="\{\{ '/([^']+)'""", LAYOUT)
    size = [int(n) for n in re.findall(r'og:image:(?:width|height)" content="(\d+)"', LAYOUT)]
    assert list(Image.open(DOCS / name).size) == size == [1200, 630]
    assert re.search(r'og:image:alt" content=".+"', LAYOUT)


def test_every_page_has_a_description_of_its_own():
    """What a search result or a link preview says below the page's name."""
    found = {}
    for page in PAGES:
        if page == NOT_FOUND:
            continue
        own = re.search(r"^description: (.+)$", page.read_text(), re.MULTILINE)
        given = re.search(rf'path: {re.escape(page.name)} \}}\n.*description: "([^"]+)"', CONFIG)
        assert own or given, page.name
        found[page.name] = (own or given)[1]
    assert len(set(found.values())) == len(found)


def test_the_menu_is_there_on_a_phone_too():
    rules = re.findall(r"^\s*\.nav-links \{([^}]*)\}", STYLE, re.MULTILINE)
    assert rules and not any("display: none" in rule for rule in rules)


def test_a_link_to_a_heading_stops_below_the_bar():
    """The bar stays at the top of the screen, over the page: 65 pixels high, and 104 with the second row
    on a phone. Measure it again in a browser when it changes."""
    assert "scroll-padding-top: calc(var(--bar) + 8px);" in STYLE
    assert re.findall(r"--bar: (\d+)px", STYLE) == ["65", "104"]


def test_the_small_print_is_light_enough_to_read():
    color = re.search(r"^\.disclaimer \{ color: (#\w{6});", STYLE, re.MULTILINE)[1]
    ground = re.search(r"--bg-2: (#\w{6});", STYLE)[1]
    assert (luminance(color) + 0.05) / (luminance(ground) + 0.05) >= 4.5


def test_the_first_steps_are_the_same_as_in_help():
    steps = HOME.split('<div class="steps">')[1].split("</section>")[0]
    named = [name for name in re.findall(r"<code>/([a-z ]+)</code>", steps) if name in dict(GET_STARTED)]
    assert named == [name for name, _ in GET_STARTED]


def test_the_home_page_and_the_readme_name_every_guide():
    """On the home page side by side, where the screen is wide enough."""
    named = {page for _, page in TOPICS.values()}
    cards = HOME.split('<div class="guides">')[1].split("</section>")[0]
    assert {address.strip("/") for address in links(cards)} == named
    assert {page for page in named if f"](docs/{page}.md)" in README} == named
    [columns] = re.findall(r"min-width: 900px\) \{[^{]*\.guides \{ grid-template-columns: ([^;]+);", STYLE)
    assert len(columns.split()) == len(named)


def test_the_note_on_private_channels_is_the_same_as_in_the_readme():
    [note] = re.findall(r'<p class="steps-note">(.+)</p>', HOME)
    assert re.sub("</?code>", "`", note) in " ".join(README.split())


def test_the_pages_are_spelled_the_american_way():
    """Like the game and the commands: "defense", "color"."""
    for page in GUIDES:
        british = BRITISH.findall(page.read_text())
        assert not british, (page.name, british)


def test_the_bots_texts_are_spelled_the_american_way():
    """All but the "(anonymised)" in the report of a deletion, which nobody sees."""
    found = {}
    for module in (ROOT / "src").rglob("*.py"):
        if british := BRITISH.findall(" ".join(strings(module)).replace("(anonymised)", "")):
            found[module.name] = british
    assert not found


def test_signup_is_written_as_in_the_command():
    """/roster signup, so no "sign-up" on the pages or in the bot."""
    for file in (*GUIDES, *(ROOT / "src").rglob("*.py")):
        assert "sign-up" not in file.read_text().lower(), file.name


def test_the_search_leaves_only_what_fits():
    """The commands with every word typed, and the topics that have one."""
    assert "row.hidden = !words.every(word => text.includes(word));" in SEARCH
    assert "for (const part of parts) part.hidden = !here;" in SEARCH


def test_the_search_finds_a_word_with_or_without_its_hyphen():
    """The page says "signup" and "autorole", and people also type "sign-up" and "auto-role"."""
    assert ".replaceAll('-', '')" in SEARCH


async def test_the_search_box_finds_what_it_needs_on_the_commands_page():
    """Its script goes by these pieces of the page; without them there's no box, or it hides too little."""
    page = await build()
    assert "'.topics'" in SEARCH and re.search(r'^\*\*.+\*\*\n\n<div class="topics">$', page, re.MULTILINE)
    assert all("\n| --- | --- |\n" in topic for topic in page.split("\n## ")[1:])
    assert re.search(r"path: commands\.md \}\n.*search: true", CONFIG)
    assert "{% if page.search %}{% include command-search.html %}{% endif %}" in LAYOUT


def test_the_home_page_and_the_readme_show_the_bots_cards(card_script):
    for name in card_script.CARDS:
        assert f"/assets/img/{name}.webp" in HOME and f"docs/assets/img/{name}.webp" in README, name


def test_the_cards_shown_have_the_shape_they_have_today(card_script):
    for name, draw in card_script.CARDS.items():
        with (
            Image.open(DOCS / "assets" / "img" / f"{name}.webp") as full,
            Image.open(DOCS / "assets" / "img" / f"{name}-1200.webp") as shown,
            Image.open(io.BytesIO(draw())) as today,
        ):
            assert full.size == today.size, f"{name} looks different now: run scripts/draw_website_cards.py"
            assert shown.size == (1200, round(today.height * 1200 / today.width)), name


def test_a_card_opens_in_full_size(card_script):
    """The pages show it 1200 pixels wide, which is sharp there and half as much to load."""
    for name in card_script.CARDS:
        for page, folder in ((HOME, "/assets/img"), (README, "docs/assets/img")):
            [line] = [line for line in page.splitlines() if f"{folder}/{name}.webp" in line]
            parts = ("<a href=", f"{folder}/{name}.webp", "<img src=", f"{folder}/{name}-1200.webp")
            places = [line.index(part) for part in parts]
            assert places == sorted(places), name


def test_the_made_up_cards_show_what_the_bot_could_show(card_script, monkeypatch):
    drawn = []
    for name in ("render_cwl_standings", "render_legend_season", "render_activity"):
        monkeypatch.setattr(card_script.cards, name, lambda *args, **kw: drawn.append(args or kw) or b"")
    for draw in card_script.CARDS.values():
        draw()
    standings, [season], [activity] = drawn

    assert [row.zone for row in standings["rows"]] == ["up", *[None] * 5, "down", "down"]
    assert standings["medals"] == "Medals projected: 364"

    assert season.season == "Nov 30 – Dec 28, 2026" and season.days[season.today].end == season.trophies
    assert all(day.attacks <= 8 and day.defenses <= 8 and day.end >= 5000 for day in season.shown)
    assert season.attack_stars.missing == season.defense_stars.missing == 0

    assert len(activity.buckets) == 24 and activity.tz == "UTC"
    assert activity.clans == ("#RAVENS",)  # a single clan's tag, as the bot gives it
