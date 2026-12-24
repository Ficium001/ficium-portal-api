"""The site at /v1/docs: the guide, every call, every event. Made once from what the code itself says:

  the guide     docs/API-INTEGRATION-GUIDE.md, a page for each "## " section
  the calls     the OpenAPI document (docs.bank_openapi), from the routes and schemas.py
  the events    core/webhook_events.py

So a new route or event has its page the day it exists, and tests/test_reference.py fails when a
field has no description or example. Our own pages and nothing else: a bank types its key here to try
a call, so no script, style or font comes from another server, and docs.POLICY forbids it.
"""
from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from hashlib import sha256
from html import unescape
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from jinja2 import Environment, FileSystemLoader, StrictUndefined
from markdown_it import MarkdownIt
from markupsafe import Markup
from pygments import highlight
from pygments.formatters import HtmlFormatter
from pygments.lexers import get_lexer_by_name

from ...core.problems import BANK_CODES
from ...core.scopes import SCOPES
from ...core.webhook_events import CATALOG, WebhookEvent
from .samples import LANGUAGES
from .spec import GROUPS

HERE = Path(__file__).with_name("site")
REPO = Path(__file__).resolve().parents[3]          # in the image too: Dockerfile copies what is read from here
GUIDE = REPO / "docs/API-INTEGRATION-GUIDE.md"
CONNECTOR = (REPO / "connector/README.md", REPO / "connector/compose.yaml")
ROOT = "/v1/docs"
# Any call can give these; a call's own page lists only what is particular to it.
ALWAYS = ("missing_api_key", "invalid_api_key", "api_key_not_approved", "api_key_rejected",
          "api_key_expired", "api_key_revoked", "missing_scope", "rate_limited", "internal_error",
          "unavailable")

Json = dict[str, Any]


# ── Text and code ────────────────────────────────────────────────────────────

def code(text: str, language: str) -> Markup:
    """Coloured with classes, which style.css defines: the policy allows no inline style."""
    inside = highlight(text, get_lexer_by_name(language, stripnl=False), HtmlFormatter(nowrap=True))
    return Markup('<pre tabindex="0"><code>{}</code></pre>').format(Markup(inside.rstrip("\n")))  # noqa: S704 - escaped by Pygments


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _markdown() -> MarkdownIt:
    md = MarkdownIt("js-default", {"linkify": False, "highlight": None})     # raw HTML is shown, not run

    def fence(self: Any, tokens: Any, i: int, *_: Any) -> str:
        language = tokens[i].info.strip() or "text"
        return f'<div class="code">{code(tokens[i].content, language)}</div>'

    def heading(self: Any, tokens: Any, i: int, options: Any, env: Any) -> str:
        return f'<{tokens[i].tag} id="{slug(tokens[i + 1].content)}">'

    def table(self: Any, *_: Any) -> str:
        return '<div class="scroll"><table>'

    def table_end(self: Any, *_: Any) -> str:
        return "</table></div>"

    def link(self: Any, tokens: Any, i: int, options: Any, env: Any) -> str:
        href = str(tokens[i].attrs["href"])
        if href.startswith("#"):                    # another section of the guide: a page of its own here
            tokens[i].attrs["href"] = f"{ROOT}/{href[1:]}"
        return self.renderToken(tokens, i, options, env)

    for name, rule in (("fence", fence), ("heading_open", heading), ("table_open", table),
                       ("table_close", table_end), ("link_open", link)):
        md.add_render_rule(name, rule)
    return md


_MD = _markdown()


def markdown(text: str) -> Markup:
    return Markup(_MD.render(text))  # noqa: S704 - our own text, and raw HTML in it is escaped


def inline(text: str) -> Markup:
    return Markup(_MD.renderInline(text))  # noqa: S704 - as above


# ── Fields and examples, from the OpenAPI schemas ────────────────────────────

@dataclass(frozen=True)
class Row:
    name: str
    depth: int
    type: str
    needed: bool
    about: Markup
    limits: str
    values: list[str]


def resolve(schema: Json, spec: Json) -> Json:
    """Follow the reference and leave out "or null"."""
    if "$ref" in schema:
        schema = {**spec["components"]["schemas"][schema["$ref"].rsplit("/", 1)[-1]],
                  **{k: v for k, v in schema.items() if k != "$ref"}}
    options = [s for s in schema.get("anyOf", []) if s.get("type") != "null"]
    if options:
        rest = {k: v for k, v in schema.items() if k != "anyOf"}
        # Decimal is offered as number or text; the number is what everybody sends.
        return {**resolve(options[0], spec), **rest}
    return schema


def nullable(schema: Json) -> bool:
    return any(s.get("type") == "null" for s in schema.get("anyOf", []))


def _type(schema: Json, spec: Json) -> str:
    inner = resolve(schema, spec)
    if inner.get("type") == "array":
        name = f"list of {_type(inner.get('items', {}), spec)}s"
    else:
        name = inner.get("format") or inner.get("type", "any")
    return f"{name} or null" if nullable(schema) else name


def _limits(s: Json) -> str:
    low, high = s.get("minimum"), s.get("maximum")
    more, less = s.get("exclusiveMinimum"), s.get("maxLength")
    said = []
    if more is not None:
        said.append(f"more than {more:g}")
    if low is not None and high is not None and more is None:
        said.append(f"{low:g} to {high:g}")
    elif low is not None or high is not None:
        said.append(f"at least {low:g}" if high is None else f"at most {high:g}")
    if less is not None:
        shortest = s.get("minLength", 0)
        said.append(f"{shortest} to {less} characters" if shortest > 1 else f"up to {less} characters")
    if s.get("maxItems"):
        said.append(f"up to {s['maxItems']} of them")
    return ", ".join(said)


def _about(s: Json) -> Markup:
    """What a field you send means, and what we take when it is not there."""
    said = inline(s.get("description", ""))
    if s.get("default") not in (None, [], {}):
        said += Markup(" If you leave it out: <code>{}</code>.").format(json.dumps(s["default"]).strip('"'))
    return said


def rows(schema: Json, spec: Json, sending: bool = False, depth: int = 0) -> Iterator[Row]:
    """Every field of an object, the ones inside it right after it and one step in."""
    outer = resolve(schema, spec)
    for name, raw in outer.get("properties", {}).items():
        s = resolve(raw, spec)
        said = _about(s) if sending else inline(s.get("description", ""))
        kind = _type(s if sending else raw, spec)       # what may be null may as well be left out
        yield Row(name, depth, kind, name in outer.get("required", []), said, _limits(s),
                  [str(v) for v in s.get("enum", [])])
        item = resolve(s.get("items", {}), spec) if s.get("type") == "array" else s
        if item.get("properties"):
            yield from rows(item, spec, sending, depth + 1)


def example(schema: Json, spec: Json) -> Any:
    """The field examples put together."""
    s = resolve(schema, spec)
    if s.get("examples") and s["examples"][0] is not None:
        return s["examples"][0]
    if s.get("properties"):
        if s.get("examples"):       # said to be empty in the story the examples tell
            return None
        return {name: example(sub, spec) for name, sub in s["properties"].items()}
    if s.get("type") == "array":
        one = example(s.get("items", {}), spec)
        return [] if one is None else [one]
    return None


def without_null(value: Any) -> Any:
    """What to send: a field with nothing in it is left out."""
    if isinstance(value, dict):
        return {k: without_null(v) for k, v in value.items() if v is not None}
    return [without_null(v) for v in value] if isinstance(value, list) else value


# ── Pages ────────────────────────────────────────────────────────────────────

@dataclass
class Page:
    slug: str
    title: str
    group: str
    kind: str                                       # guide | call | events
    method: str = ""
    path: str = ""
    words: str = ""                                 # what the search looks through, besides the title
    data: Json = field(default_factory=dict)

    @property
    def url(self) -> str:
        return f"{ROOT}/{self.slug}" if self.slug else ROOT


def _plain(text: str) -> str:
    return " ".join(re.sub(r"[`*|#>\[\]{}\"]", " ", text).split())


def _guide(base: str) -> list[Page]:
    text = GUIDE.read_text().replace("<base URL>", base).replace("- [ ] ", "- ")
    intro, *sections = re.split(r"^## ", text, flags=re.M)
    home = intro.split("<!--")[0].split("\n", 1)[1]
    pages = [Page("", "Start", "Guide", "guide", words=_plain(home), data={"html": markdown(home)})]
    for section in sections:
        title, body = section.split("\n", 1)
        body = re.sub(r"\n---\s*$", "", body.rstrip())
        pages.append(Page(slug(title), title, "Guide", "guide", words=_plain(body), data={"html": markdown(body)}))
    # One row for each code, so the portal and the call pages can point at it.
    errors = next(p for p in pages if p.slug == "errors")
    errors.data["html"] = Markup(re.sub(  # noqa: S704 - only ids are added
        r"<tr>(\s*<td><code>)(\w+)(</code>)", r'<tr id="\2">\1\2\3', errors.data["html"]))
    return pages


def _call(path: str, method: str, op: Json, spec: Json, base: str) -> Page:
    takes = [{**p, "schema": resolve(p["schema"], spec),
              "about": _about({**resolve(p["schema"], spec), "description": p.get("description", "")}),
              "type": _type(resolve(p["schema"], spec), spec), "limits": _limits(resolve(p["schema"], spec)),
              "example": next(iter(p.get("examples") or p["schema"].get("examples") or [None]))}
             for p in op.get("parameters", [])]
    sends = op.get("requestBody", {}).get("content", {}).get("application/json", {}).get("schema")
    body = without_null(example(sends, spec)) if sends else None

    at = path
    for p in takes:
        if p["in"] == "path":
            at = at.replace(f"{{{p['name']}}}", str(p["example"]))
    query = {p["name"]: p["example"] for p in takes if p["in"] == "query" and p["name"] in ("limit", "days")}
    url = base + at + (f"?{urlencode(query)}" if query else "")
    headers = {p["name"]: str(p["example"]) for p in takes if p["in"] == "header"}

    answers = []
    for status, answer in op["responses"].items():
        if not status.startswith("2"):
            continue
        schema = answer["content"]["application/json"]["schema"]
        sample = example(schema, spec)
        if status == "202":
            sample = {**sample, "id": None, "status": "pending_approval"}
        means = answer["description"]
        answers.append({"status": status, "means": "" if means == "Successful Response" else inline(means),
                        "rows": list(rows(schema, spec)), "sample": code(json.dumps(sample, indent=2, ensure_ascii=False), "json")})
    refused = [(c, BANK_CODES[c].status, inline(why)) for c, why in op["x-refused"].items()]
    if body is not None and "invalid_input" not in op["x-refused"]:
        refused.append(("invalid_input", 422, inline(BANK_CODES["invalid_input"].means)))
    scope = next(s for s in SCOPES if s.key == op["x-permission"])
    names = " ".join([p["name"] for p in takes] + [r.name for a in answers for r in a["rows"]])
    return Page(
        op["operationId"].replace("_", "-"), op["summary"], op["tags"][0], "call", method.upper(), path,
        words=f"{method} {path} {_plain(op['description'])} {names}", data={
            "about": markdown(op["description"].split("\n\nPermission: ")[0]), "scope": scope, "takes": takes,
            "body": list(rows(sends, spec, sending=True)) if sends else [], "answers": answers, "refused": refused,
            "changes": method != "get",
            "samples": [(name, code(make(method.upper(), url, headers, body), lexer))
                        for name, (lexer, make) in LANGUAGES.items()],
            "send": json.dumps(body, indent=2, ensure_ascii=False) if body is not None else None})


def event_body(event: WebhookEvent) -> Json:
    return {"event_id": "0b0e9f1c-6a51-4c8e-9a57-0a4bd5c1e6f2", "event_type": event.key,
            "occurred_at": "2027-01-12T15:20:00+00:00", **event.sample()}


def _events() -> Page:
    groups: dict[str, list[Json]] = {}
    for e in CATALOG:
        groups.setdefault(e.group, []).append({
            "key": e.key, "about": e.description,
            "fields": [(name, inline(e.field_of(name)[1])) for name in e.fields],
            "sample": code(json.dumps(event_body(e), indent=2, ensure_ascii=False), "json")})
    return Page("events", "All events", "Webhook events", "events", data={"groups": groups},
                words=" ".join(f"{e.key} {e.description} {' '.join(e.fields)}" for e in CATALOG))


def _on_premise(base: str) -> Page:
    """The connector's own README, for the IT team of a bank that keeps its clients itself, and the file it tells
    them to copy, with the address of this environment."""
    readme, compose = (re.sub(r"https://portal-api[-a-z]*\.ficium\.net", base, f.read_text()) for f in CONNECTOR)
    text = (readme.split("\n", 1)[1].replace("](compose.yaml)", f"]({ROOT}/on-premise#compose-yaml)")
            + f"\n## compose.yaml\n\n```yaml\n{compose}```\n")
    return Page("on-premise", "On-premise connector", "On-premise", "guide", words=_plain(text), data={"html": markdown(text)})


def _linked(html: str, links: dict[str, str], here: str) -> str:
    """A call, an event or an error code named anywhere in the text opens its own page."""
    def link(m: re.Match[str]) -> str:
        to = links.get(unescape(m[2]).split("?")[0], "")
        return m[0] if m[1] or not to or to.split("#")[0] == here else f'<a href="{to}">{m[0]}</a>'
    return re.sub(r"(<a [^>]*>|<pre[^>]*>)?<code>([^<]+)</code>", link, html)


@dataclass(frozen=True)
class Site:
    pages: dict[str, bytes]
    assets: dict[str, tuple[bytes, str]]            # name -> (content, media type)


_TYPES = {".css": "text/css", ".js": "text/javascript", ".svg": "image/svg+xml", ".woff2": "font/woff2"}


def build(spec: Json, base: str) -> Site:
    calls = [_call(path, method, op, spec, base) for path, ops in spec["paths"].items() for method, op in ops.items()]
    calls.sort(key=lambda p: GROUPS.index(p.group))
    pages = [*_guide(base), *calls, _events(), _on_premise(base)]

    assets = {f.name: (f.read_bytes(), _TYPES[f.suffix]) for f in sorted(HERE.iterdir()) if f.suffix in _TYPES}
    index = [{"t": p.title, "g": p.group, "u": p.url, "m": p.method, "w": p.words.lower()} for p in pages]
    index += [{"t": e.key, "g": "Webhook events", "u": f"{ROOT}/events#{e.key}", "m": "", "w": e.description.lower()} for e in CATALOG]
    index += [{"t": c, "g": "Errors", "u": f"{ROOT}/errors#{c}", "m": "", "w": f"{x.status} {x.means} {x.fix}".lower()} for c, x in BANK_CODES.items()]
    assets["search.json"] = (json.dumps(index, ensure_ascii=False).encode(), "application/json")
    version = sha256(b"".join(content for content, _ in assets.values())).hexdigest()[:12]

    env = Environment(loader=FileSystemLoader(HERE), autoescape=True, undefined=StrictUndefined,
                      trim_blocks=True, lstrip_blocks=True)
    env.globals.update(
        root=ROOT, always=ALWAYS, groups=dict.fromkeys(p.group for p in pages),
        pages=pages, base=base, stage="UAT" if "-uat." in base else "",
        asset=lambda name: f"{ROOT}/assets/{name}?v={version}")
    page = env.get_template("page.html")
    links = {f"{p.method} {p.path}": p.url for p in calls}
    links |= {e.key: f"{ROOT}/events#{e.key}" for e in CATALOG}
    links |= {c: f"{ROOT}/errors#{c}" for c in BANK_CODES}
    made = {p.slug: _linked(page.render(page=p, before=pages[i - 1] if i else None,
                                        after=pages[i + 1] if i + 1 < len(pages) else None), links, p.url).encode()
            for i, p in enumerate(pages)}
    return Site(made, assets)
