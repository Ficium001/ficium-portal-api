"""The way to Ficium: HTTPS, always from here to there. Nothing listens on the bank's side."""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from typing import Any

import httpx

from . import __version__
from .keys import Keys
from .wire import (
    CLOCK_S,
    WireError,
    b64,
    enrol_parts,
    fingerprint,
    message_parts,
    request_parts,
    sign,
    signed_by,
    trust_parts,
    unb64,
)

log = logging.getLogger("ficium")

BASE = "/connector/v1"
WAIT_S = 25


class LinkError(Exception):
    """Ficium could not be reached or refused. `final`: trying again will not help."""

    def __init__(self, message: str, *, final: bool = False) -> None:
        super().__init__(message)
        self.final = final


@dataclass(frozen=True)
class Message:
    """One thing Ficium asks. Not checked and not opened yet: Link.sealed() does the first."""

    id: str
    reply_key: str | None
    signatures: tuple[str, ...]
    box: bytes | None                   # None: large, so it is fetched when its turn comes


def client(base_url: str, ca_file: str | None = None) -> httpx.Client:
    """Uses HTTPS_PROXY and NO_PROXY when the bank sets them. ca_file: a bank that inspects its own traffic."""
    return httpx.Client(base_url=base_url, verify=ca_file or True, follow_redirects=False,
                        timeout=httpx.Timeout(30, read=WAIT_S + 20), headers={"User-Agent": f"Ficium-Connector/{__version__}"},
                        limits=httpx.Limits(max_connections=40))


def _said(r: httpx.Response) -> str:
    try:
        return str(r.json().get("detail") or r.json().get("title") or r.json().get("error"))
    except (ValueError, AttributeError):
        return r.text[:200]


class Link:
    def __init__(self, http: httpx.Client, keys: Keys) -> None:
        self.http, self.keys = http, keys

    def _call(self, method: str, path: str, body: bytes = b"", kind: str = "application/json") -> httpx.Response:
        at, path = int(time.time()), BASE + path
        head = {"Content-Type": kind, "Ficium-Connector": self.keys.connector_id,
                "Ficium-Connector-Signature": f"t={at},v1=" + sign(
                    self.keys.sign, *request_parts(self.keys.connector_id, at, method, path, body))}
        try:
            r = self.http.request(method, path, content=body, headers=head)
        except httpx.HTTPError as e:
            raise LinkError(f"Ficium cannot be reached: {type(e).__name__}") from e
        if r.status_code >= 400:
            raise LinkError(f"Ficium answered {r.status_code}: {_said(r)}", final=r.status_code in (401, 403))
        return r

    def poll(self, room: int, about: dict[str, Any], wait: int = WAIT_S, *, fresh: bool = False) -> list[Message]:
        """Wait for work. Returns as soon as there is some, or empty after `wait` seconds. `fresh`: this program
        has just started, so whatever Ficium handed out before is not being worked on any more."""
        got = self._call("POST", "/poll", json.dumps(
            {"wait": wait, "room": room, "about": about, "fresh": fresh}).encode()).json()
        if "trust" in got:
            self._trust(got["trust"]["keys"], got["trust"]["signatures"])
        return [Message(m["id"], m.get("reply_key"), tuple(m["signatures"]),
                        None if m.get("box") is None else unb64(m["box"])) for m in got["messages"]]

    def _trust(self, keys: list[str], signatures: list[str]) -> None:
        """Ficium changes its signing key. One that is trusted already has to say so."""
        parts = trust_parts(self.keys.connector_id, keys)
        if not any(signed_by(unb64(k), s, *parts) for k in self.keys.ficium for s in signatures):
            raise LinkError("Ficium's keys changed and none that this connector trusts says so. "
                            "Nothing was done. Call Ficium before you go on.", final=True)
        self.keys.ficium = tuple(keys)
        log.info("Ficium has a new signing key: %s", ", ".join(fingerprint(unb64(k)) for k in keys))
        if self.keys.path:
            try:
                self.keys.save(self.keys.path)
            except OSError as e:
                log.warning("%s cannot be written (%s): the new key is trusted until the next start", self.keys.path, e.strerror)

    def sealed(self, m: Message) -> bytes:
        """What the message holds, once it is certain that Ficium sent it."""
        box = self._call("GET", f"/messages/{m.id}").content if m.box is None else m.box
        parts = message_parts(self.keys.connector_id, m.id, m.reply_key, box)
        if not any(signed_by(unb64(k), s, *parts) for k in self.keys.ficium for s in m.signatures):
            raise LinkError("A message was not signed by the Ficium this connector was enrolled with. "
                            "Nothing was done with it. Call Ficium before you go on.", final=True)
        return box

    def answer(self, message: Message, box: bytes) -> None:
        self._call("PUT", f"/messages/{message.id}/answer", box, "application/octet-stream")

    def done(self, message: Message) -> None:
        self._call("POST", f"/messages/{message.id}/done", b"{}")

    def refuse(self, message: Message, code: str, *, final: bool) -> None:
        self._call("POST", f"/messages/{message.id}/refused", json.dumps({"code": code, "final": final}).encode())


def enrol(http: httpx.Client, code: str, keys: Keys, name: str, database: str) -> str:
    """Show Ficium this connector's public keys. Returns what happens next, for the person at the keyboard."""
    code = code.strip().upper()
    sign_key, seal_key = keys.public
    try:
        r = http.post(f"{BASE}/enrol", json={
            "code": code, "name": name, "sign_key": sign_key, "seal_key": seal_key, "version": __version__,
            "database": database, "signature": sign(keys.sign, *enrol_parts(code, sign_key, seal_key))})
    except httpx.HTTPError as e:
        raise LinkError(f"Ficium cannot be reached: {type(e).__name__}: {e}") from e
    if r.status_code >= 400:
        raise LinkError(f"Ficium refused the code: {_said(r)}", final=True)
    got = r.json()
    keys.connector_id, keys.bank, keys.ficium = got["connector_id"], got["bank"], tuple(got["ficium_keys"])
    if not code_names(code, keys.ficium):
        raise LinkError("The answer did not come from Ficium: its key is not the one your code names. Nothing was "
                        "saved. Something between this machine and Ficium may be answering in its place.", final=True)
    return str(got["next"])


def code_names(code: str, ficium_keys: tuple[str, ...]) -> bool:
    """The second half of an enrolment code is a check on Ficium's key. The code reached the bank through the
    portal, another way than this connection, so a stranger on this connection cannot pass for Ficium."""
    check = "".join(code.split("-")[-5:])
    return any(fingerprint(unb64(k)).replace(" ", "") == check for k in ficium_keys)


__all__ = ["CLOCK_S", "Link", "LinkError", "Message", "WireError", "b64", "client", "enrol"]
