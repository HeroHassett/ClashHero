"""The website (docs/, published by GitHub Pages): its links, pictures, descriptions and first steps."""

import re
from pathlib import Path

from clashhero.commands_doc import GET_STARTED

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
LAYOUT = (DOCS / "_layouts" / "default.html").read_text()
STYLE = (DOCS / "assets" / "css" / "style.css").read_text()
HOME = (DOCS / "index.html").read_text()
PAGES = sorted(p for p in DOCS.iterdir() if p.suffix in (".html", ".md"))
LEGAL = {DOCS / "privacy-policy.md", DOCS / "terms-of-service.md"}
GUIDES = [ROOT / "README.md", ROOT / "CONTRIBUTING.md", *(p for p in PAGES if p not in LEGAL)]


def links(text):
    """The addresses on this website that a page or the layout links to, such as /commands or /#features."""
    return re.findall(r"""<a [^>]*href="\{\{ '(/[^']*)' \| relative_url \}\}\"""", text)


def page_at(address):
    """The file behind an address: / is index.html, /commands is commands.md."""
    name = address.strip("/") or "index"
    return next((p for p in PAGES if p.stem == name), None)


def test_every_page_can_be_reached_from_every_other():
    linked = {page_at(address.partition("#")[0]) for address in links(LAYOUT)}
    assert linked == set(PAGES)


def test_links_between_the_pages_lead_somewhere():
    for source in (LAYOUT, *(p.read_text() for p in PAGES if p.suffix == ".html")):
        for address in links(source):
            path, _, anchor = address.partition("#")
            page = page_at(path)
            assert page, address
            assert not anchor or f'id="{anchor}"' in page.read_text(), address
    for page in (*GUIDES, *LEGAL):
        for path in re.findall(r"\]\(([\w./-]+)(?:#[\w-]+)?\)", page.read_text()):
            assert (page.parent / path).is_file(), (page.name, path)


def test_the_menu_is_there_on_a_phone_too():
    rules = re.findall(r"^\s*\.nav-links \{([^}]*)\}", STYLE, re.MULTILINE)
    assert rules and not any("display: none" in rule for rule in rules)


def test_the_first_steps_are_the_same_as_in_help():
    steps = HOME.split('<div class="steps">')[1].split("</section>")[0]
    named = [name for name in re.findall(r"<code>/([a-z ]+)</code>", steps) if name in dict(GET_STARTED)]
    assert named == [name for name, _ in GET_STARTED]
