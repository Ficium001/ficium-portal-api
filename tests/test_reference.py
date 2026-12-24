# ruff: noqa: E501  (what is compared reads better on one line)
"""The reference at /v1/docs says what the code does, all of it, and nothing about our insides."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
from collections.abc import Iterator
from html import unescape
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app.api.v1 import marketplace, reference
from app.api.v1.docs import POLICY, bank_openapi, site
from app.api.v1.samples import LANGUAGES
from app.core.webhook_events import CATALOG, FIELDS
from app.main import app

SPEC = bank_openapi()
CALLS = {f"{m.upper()} {p}": op for p, ops in SPEC["paths"].items() for m, op in ops.items()}
ROUTES = {r.name: r for r in marketplace.router.routes if isinstance(r, APIRoute)}
PAGES = {slug: page.decode() for slug, page in site().pages.items()}
http = TestClient(app)


# ── Complete ─────────────────────────────────────────────────────────────────

def _fields(schema: dict[str, Any], at: str) -> Iterator[tuple[str, dict[str, Any]]]:
    outer = reference.resolve(schema, SPEC)
    for name, raw in outer.get("properties", {}).items():
        s = reference.resolve(raw, SPEC)
        yield f"{at}.{name}", s
        inside = s.get("items", {}) if s.get("type") == "array" else s
        yield from _fields(inside, f"{at}.{name}")


def test_every_field_is_explained_and_has_an_example() -> None:
    bare = []
    for name, op in CALLS.items():
        assert op["summary"] and op["description"], name
        for p in op["parameters"]:
            if not p.get("description") or not (p.get("examples") or p["schema"].get("examples")):
                bare.append(f"{name} ? {p['name']}")
        shapes = [a["content"]["application/json"]["schema"] for s, a in op["responses"].items() if s < "3"]
        assert shapes, f"{name} does not say what it answers"
        if "requestBody" in op:
            shapes.append(op["requestBody"]["content"]["application/json"]["schema"])
        for shape in shapes:
            for at, s in _fields(shape, name):
                inner = reference.resolve(s.get("items", {}), SPEC) if s.get("type") == "array" else s
                if not inner.get("properties") and not (s.get("description") and "examples" in s):
                    bare.append(at)
    assert bare == []


def test_the_sample_bodies_and_answers_are_what_the_code_takes_and_gives() -> None:
    for name, op in CALLS.items():
        route = ROUTES[op["operationId"]]
        if "requestBody" in op:
            schema = op["requestBody"]["content"]["application/json"]["schema"]
            body = reference.without_null(reference.example(schema, SPEC))
            _, wrong = route.body_field.validate(body, {}, loc=("body",))       # type: ignore[union-attr]
            assert not wrong, f"{name}: {wrong}"
        for status, answer in op["responses"].items():
            if status >= "3":
                continue
            sample = reference.example(answer["content"]["application/json"]["schema"], SPEC)
            declared = route.responses.get(int(status))
            model = declared["model"] if declared else route.response_model
            told = model.model_validate(sample).model_dump(mode="json", exclude_unset=True)
            assert told == sample, name


def test_the_numbers_in_the_example_add_up() -> None:
    from app.api.v1.schemas import FEES, QUOTE
    amount, months, rate = 250000, 60, 0.0875 / 12
    instalment = round(amount * rate / (1 - (1 + rate) ** -months), 2)
    fee = amount * FEES["fees"][0]["value"] / 100
    assert (QUOTE["monthly_repayment"], QUOTE["upfront_fees"]) == (instalment, fee)
    assert QUOTE["total_repaid"] == pytest.approx(instalment * months + fee)
    assert QUOTE["cost_of_credit"] == pytest.approx(QUOTE["total_repaid"] - amount)
    low, high = 0.0, 1.0            # the yearly rate at which what the client gets equals what they pay
    for _ in range(60):
        mid = (low + high) / 2
        paid = sum(instalment / (1 + mid / 12) ** n for n in range(1, months + 1))
        low, high = (mid, high) if paid > amount - fee else (low, mid)
    assert QUOTE["apr"] == pytest.approx(low, abs=5e-5)


def test_each_event_is_described_field_by_field() -> None:
    assert set(SPEC["webhooks"]) == {e.key for e in CATALOG}
    used = {f for e in CATALOG for f in e.fields}
    assert used == set(FIELDS), "a field nobody sends, or one without a description"
    assert all(set(e.here) <= set(e.fields) for e in CATALOG)
    guide = reference.GUIDE.read_text().split("### Events")[1].split("\nFicium never")[0]
    for row in guide.splitlines():
        if row.startswith("| `"):
            names, _, fields = (c for c in row.strip("| ").split(" | "))
            for key in re.findall(r"`([^`]+)`", names):
                event = next(e for e in CATALOG if e.key == key)
                told = [f for f in re.findall(r"`([a-z_]+)`", fields) if f in FIELDS]
                assert set(told) - set(event.fields) <= {"reason"} and set(event.fields) <= set(told), key


# ── Nothing about our insides ────────────────────────────────────────────────

def test_it_is_written_for_banks() -> None:
    """Two calls used to tell the public that they had never worked."""
    ours = re.compile(r"\.py\b|\bdb/\d|\b20(?:25|26)-\d\d-\d\d|never (?:worked|have answered)|_enum\b|\bTODO\b"
                      r"|\bborrower_|approval engine|\bsyncs?\b", re.I)
    for name, op in CALLS.items():
        assert not ours.search(op["description"] + op["summary"]), name
    for slug, page in PAGES.items():
        found = ours.search(re.sub(r"<[^>]+>", " ", page))
        assert found is None, f"{slug}: {found and found.group()}"


# ── A bank types its key here ────────────────────────────────────────────────

class _Page(HTMLParser):
    def __init__(self, text: str) -> None:
        super().__init__()
        self.links: list[str] = []
        self.loads: list[str] = []
        self.ids: list[str] = []
        self.inline: list[str] = []
        self.in_link = False
        self.feed(text)

    def handle_endtag(self, tag: str) -> None:
        self.in_link = self.in_link and tag != "a"

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: v or "" for k, v in attrs}
        if tag == "a":
            assert not self.in_link, f"a link inside a link: {a}"
            self.in_link = True
            self.links.append(a["href"])
        elif "src" in a or tag == "link":
            self.loads.append(a.get("src") or a["href"])
        if "id" in a:
            self.ids.append(a["id"])
        if "style" in a or tag == "style" or (tag == "script" and "src" not in a) or any(k.startswith("on") for k in a):
            self.inline.append(f"<{tag} {a}>")


def test_nothing_on_the_pages_comes_from_another_server() -> None:
    read = {slug: _Page(page) for slug, page in PAGES.items()}
    for slug, page in read.items():
        assert page.inline == [], f"{slug}: the policy would block this"
        assert len(page.ids) == len(set(page.ids)), slug
        for url in page.loads:
            assert url.startswith("/v1/docs/assets/") and http.get(url).status_code == 200, url
        for url in page.links:
            if url.startswith("/v1/docs"):
                to, _, anchor = url.removeprefix("/v1/docs").strip("/").partition("#")
                target = read[to.rstrip("/")]
                assert not anchor or anchor in target.ids, f"{slug} -> {url}"
            else:
                assert url in ("#main", "#try", "/v1/openapi.json", "https://www.standardwebhooks.com"), url
    # What the text names, it opens.
    assert "/v1/docs/read-client" in read["work-a-deal"].links and "/v1/docs/events#bid.accepted" in read["bid"].links + read["work-a-deal"].links
    assert "/v1/docs/errors#missing_scope" in read["list-bids"].links
    css = site().assets["style.css"][0].decode()
    assert not re.search(r"@import|url\(\"?https?:", css)


def test_a_banks_it_team_finds_the_connector_with_this_address_in_it() -> None:
    here = "https://portal-api.example.test"
    page = unescape(re.sub(r"<[^>]+>", "", reference.build(SPEC, here).pages["on-premise"].decode()))
    assert "docker compose run --rm connector enrol FIC-" in page and "service_name=CORE" in page
    assert re.findall(r"FICIUM_URL: (\S+)", page) == [here] and "ficium.net" not in page


def test_the_image_has_every_file_the_pages_are_made_from() -> None:
    copied = (reference.REPO / "Dockerfile").read_text()
    for f in (reference.GUIDE, *reference.CONNECTOR):
        assert str(f.relative_to(reference.REPO)) in copied, f


def test_the_policy_allows_only_our_own_files() -> None:
    r = http.get("/v1/docs/submit-bid")
    assert r.status_code == 200 and r.headers["content-security-policy"] == POLICY
    assert "http" not in POLICY and "unsafe" not in POLICY and "default-src 'none'" in POLICY
    assert http.get("/v1/docs/").status_code == http.get("/v1/docs").status_code == 200
    assert http.get("/v1/docs/nothing", follow_redirects=False).headers["location"] == "/v1/docs"
    assert http.get("/v1/docs/assets/..%2Fpage.html").status_code in (401, 404)
    assert http.get("/v1/docs/assets/page.html").status_code == 404


def test_search_finds_calls_errors_events_and_fields() -> None:
    index = json.loads(site().assets["search.json"][0])
    def finds(word: str) -> set[str]:
        return {p["u"] for p in index if word in f"{p['t']} {p['g']} {p['w']}".lower()}
    assert "/v1/docs/submit-bid" in finds("idempotency")
    assert "/v1/docs/errors#missing_scope" in finds("missing_scope")
    assert "/v1/docs/events#bid.accepted" in finds("bid.accepted")
    assert "/v1/docs/read-client" in finds("date_of_birth")


# ── The samples run ──────────────────────────────────────────────────────────

RUN = {"curl": (["bash"], "sample.sh"), "Python": (["python3"], "sample.py"), "Node.js": (["node"], "sample.mjs"),
       "Java": (["java"], "Sample.java")}


@pytest.fixture
def echo() -> Iterator[tuple[str, list[Any]]]:
    got: list[Any] = []

    class H(BaseHTTPRequestHandler):
        def _any(self) -> None:
            body = self.rfile.read(int(self.headers.get("content-length") or 0))
            got.append((self.command, self.path, {k.lower(): v for k, v in self.headers.items()}, body))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")
        do_GET = do_POST = do_PUT = _any

        def log_message(self, *a: Any) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", got
    server.shutdown()


@pytest.mark.parametrize("language", LANGUAGES)
def test_the_samples_send_what_they_show(language: str, echo: Any, tmp_path: Path) -> None:
    if language not in RUN or shutil.which(RUN[language][0][0]) is None:
        pytest.skip(f"cannot run {language} here")
    if language == "Python":
        pytest.importorskip("requests")
    base, got = echo
    body = {"note": "It's \"checked\" in Curépipe", "amount": 250000, "none": None, "yes": True}
    command, name = RUN[language]
    for method, sent in (("POST", body), ("GET", None)):
        file = tmp_path / name
        file.write_text(LANGUAGES[language][1](method, f"{base}/v1/bids?limit=20", {"Idempotency-Key": "los-1"}, sent))
        env = {k: v for k, v in os.environ.items() if "proxy" not in k.lower() and k != "JAVA_TOOL_OPTIONS"}
        ran = subprocess.run([*command, str(file)], capture_output=True, text=True, timeout=60, check=False,
                             env={**env, "FICIUM_KEY": "fic_live_test"})
        assert ran.returncode == 0, ran.stderr
        verb, path, headers, raw = got.pop()
        assert (verb, path) == (method, "/v1/bids?limit=20")
        assert headers["authorization"] == "Bearer fic_live_test" and headers["idempotency-key"] == "los-1"
        assert (json.loads(raw) if raw else None) == sent
