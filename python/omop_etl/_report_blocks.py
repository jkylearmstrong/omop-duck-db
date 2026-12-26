"""Content blocks of the deep-model report, written once and rendered to Markdown and to self-contained HTML.

A block is a tuple whose first item is its kind: ``("h1" | "h2" | "h3", text)``, ``("p", text)``, ``("answer", text)`` (the one-sentence
answer under a question), ``("lead", text)``, ``("note", text)`` (scope note), ``("code", text)``, ``("ul", [text, ...])``,
``("table", DataFrame)``, ``("figure", caption, path)`` and ``("fold", summary, [block, ...])`` (closed by default in HTML)."""
from __future__ import annotations

import base64
import html
from pathlib import Path
from typing import Any, Sequence

import pandas as pd

from omop_etl.manuscript_report import _md_table

Block = tuple[Any, ...]

STYLE = """
body{font-family:Arial,Helvetica,sans-serif;max-width:900px;margin:2em auto;padding:0 1em;color:#191919;font-size:15px;line-height:1.55}
body.wide{max-width:1240px;font-size:14px}
h1{font-size:1.6em;line-height:1.25}h2{font-size:1.25em;margin-top:1.8em}h3{font-size:1.05em}
table.t{border-collapse:collapse;font-size:12.5px;margin:.6em 0 1.2em;width:100%}
table.t td,table.t th{border-bottom:1px solid #e6e6e6;padding:5px 8px;text-align:left;vertical-align:top}
table.t th{background:#f8f9fa;font-weight:600}
.scope-note{background:#f6f8fa;border-left:3px solid #8c959f;color:#57606a;padding:.6em .95em;font-size:12.5px;margin:.75em 0 1.25em}
.answer{font-weight:600}
.lead{color:#343a40;font-style:italic;margin:.1em 0 .6em}
.formula{background:#f1f3f5;border:1px solid #e2e6ea;padding:.5em .8em;font-family:Consolas,'Courier New',monospace;font-size:12.5px;white-space:pre-wrap}
figure{margin:1em 0}figure img{max-width:100%}figcaption{color:#666;font-size:12px}
summary{cursor:pointer;color:#57606a}
@page{margin:16mm}
@media print{body,body.wide{max-width:none;margin:0;font-size:10.5pt}table.t{font-size:8pt}
h2,h3{break-after:avoid}figure,tr{break-inside:avoid}thead{display:table-header-group}}
"""


def to_markdown(blocks: Sequence[Block]) -> str:
    """The blocks as Markdown. Figures are linked from the ``figures`` folder beside the file."""
    out: list[str] = []
    for kind, *rest in blocks:
        x = rest[0]
        if kind in ("h1", "h2", "h3"):
            out.append("#" * int(kind[1]) + f" {x}")
        elif kind == "answer":
            out.append(f"**{x}**")
        elif kind == "note":
            out.append(f"> *{x}*")
        elif kind == "code":
            out.append(f"```text\n{x}\n```")
        elif kind == "ul":
            out.append("\n".join(f"- {i}" for i in x))
        elif kind == "table":
            out.append(_md_table(x))
        elif kind == "figure":
            out.append(f"![{x}](figures/{Path(rest[1]).name})\n\n*{x}*")
        elif kind == "fold":
            out.append(f"<details><summary>{html.escape(x)}</summary>\n\n{to_markdown(rest[1])}\n</details>")
        else:
            out.append(str(x))
    return "\n\n".join(out) + "\n"


def _html_block(block: Block) -> str:
    kind, x, *more = block
    esc = html.escape
    if kind in ("h1", "h2", "h3"):
        return f"<{kind}>{esc(str(x))}</{kind}>"
    if kind == "note":
        return f"<div class='scope-note'>{esc(x)}</div>"
    if kind == "code":
        return f"<div class='formula'>{esc(x)}</div>"
    if kind == "ul":
        return "<ul>" + "".join(f"<li>{esc(str(i))}</li>" for i in x) + "</ul>"
    if kind == "table":
        t: pd.DataFrame = x
        return t.astype(object).where(t.notna(), "").to_html(index=False, border=0, classes="t", escape=True)
    if kind == "figure":
        src = "data:image/png;base64," + base64.b64encode(Path(more[0]).read_bytes()).decode()
        return f'<figure><img src="{src}" alt="{esc(x)}"><figcaption>{esc(x)}</figcaption></figure>'
    if kind == "fold":
        return f"<details><summary>{esc(x)}</summary>{''.join(_html_block(b) for b in more[0])}</details>"
    cls = f" class='{kind}'" if kind in ("answer", "lead") else ""
    return f"<p{cls}>{esc(str(x))}</p>"


def to_html(blocks: Sequence[Block], title: str, *, wide: bool = False) -> str:
    """The blocks as one self-contained HTML page (figures embedded)."""
    return (f"<!doctype html><html lang='en'><head><meta charset='utf-8'><title>{html.escape(title)}</title><style>{STYLE}</style></head>"
            f"<body{' class=wide' if wide else ''}>\n" + "\n".join(_html_block(b) for b in blocks) + "\n</body></html>")
