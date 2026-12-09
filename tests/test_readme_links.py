"""Every link in the README works on GitHub and on the package website.

The README's guides used to be bare ``vignette("x")`` code spans, which are not links on GitHub, so only the one
plain file link worked there. Now each guide links to its rendered article on the pkgdown site. This test keeps it so:

* every relative link (and image) in README.Rmd and README.md points at a file or folder in the repository;
* every link to the package website's ``articles/<name>.html`` has a ``vignettes/<name>.Rmd`` source;
* no ``vignette("x")`` is left unlinked, and each one links to its own article;
* README.Rmd and README.md carry the same links (README.md is rendered from README.Rmd).
"""

import re
from pathlib import Path
from urllib.parse import unquote

import pytest

ROOT = Path(__file__).resolve().parents[1]
READMES = ["README.Rmd", "README.md"]
SITE = "https://jkylearmstrong.github.io/omop-duck-db/"
ARTICLE = re.compile(re.escape(SITE) + r"articles/([A-Za-z0-9_.-]+)\.html")

# [text](target) with one level of nested brackets in the text, plus <img src="..."> and <a href="...">.
MD_LINK = re.compile(r"\[(?:[^\[\]]|\[[^\[\]]*\])*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
HTML_LINK = re.compile(r"""(?:src|href)\s*=\s*["']([^"']+)["']""")
VIGNETTE_SPAN = re.compile(r'`vignette\("([^"]+)"\)`')
LINKED_VIGNETTE = re.compile(r'\[`vignette\("([^"]+)"\)`\]\(([^)]+)\)')


def _text(name):
    text = (ROOT / name).read_text(encoding="utf-8")
    # Ignore fenced code blocks: links there are code, not links.
    return re.sub(r"^```.*?^```", "", text, flags=re.S | re.M)


def _links(name):
    text = _text(name)
    return MD_LINK.findall(text) + HTML_LINK.findall(text)


@pytest.mark.parametrize("name", READMES)
def test_relative_links_resolve(name):
    missing = []
    for target in _links(name):
        if re.match(r"^[a-z][a-z0-9+.-]*:", target, re.I) or target.startswith("#"):
            continue
        path = unquote(target.split("#", 1)[0].split("?", 1)[0])
        if path and not (ROOT / path).exists():
            missing.append(target)
    assert not missing, f"{name} links to files that do not exist: {missing}"


@pytest.mark.parametrize("name", READMES)
def test_article_links_have_vignettes(name):
    articles = [m.group(1) for t in _links(name) if (m := ARTICLE.fullmatch(t.split("#", 1)[0]))]
    assert articles, f"{name} has no links to the website's articles"
    missing = [a for a in articles if not (ROOT / "vignettes" / f"{a}.Rmd").exists()]
    assert not missing, f"{name} links to articles with no vignettes/<name>.Rmd: {missing}"


@pytest.mark.parametrize("name", READMES)
def test_every_vignette_mention_is_a_working_link(name):
    text = _text(name)
    spans = VIGNETTE_SPAN.findall(text)
    linked = LINKED_VIGNETTE.findall(text)
    assert len(spans) == len(linked), (
        f"{name}: {len(spans) - len(linked)} vignette(...) mention(s) are not links; write "
        f'[`vignette("x")`]({SITE}articles/x.html)'
    )
    wrong = [(v, url) for v, url in linked if url != f"{SITE}articles/{v}.html"]
    assert not wrong, f"{name}: vignette links that point at the wrong article: {wrong}"


def test_readme_md_matches_rmd_links():
    rmd, md = sorted(set(_links("README.Rmd"))), sorted(set(_links("README.md")))
    assert rmd == md, (
        "README.md and README.Rmd link to different targets; edit README.Rmd and re-render README.md. "
        f"Only in README.Rmd: {sorted(set(rmd) - set(md))}; only in README.md: {sorted(set(md) - set(rmd))}"
    )


def test_every_vignette_is_listed_in_guides():
    guides = re.search(r"^## Guides$(.*?)^## ", _text("README.Rmd"), flags=re.S | re.M).group(1)
    listed = set(VIGNETTE_SPAN.findall(guides))
    on_disk = {p.stem for p in (ROOT / "vignettes").glob("*.Rmd")}
    assert on_disk <= listed, f"vignettes missing from the README's Guides table: {sorted(on_disk - listed)}"
