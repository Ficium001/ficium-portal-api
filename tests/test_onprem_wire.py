"""What Ficium and a bank's connector say to each other: one file on both sides, and its locks."""
# ruff: noqa: E501
from __future__ import annotations

from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from app.core.onprem import connectors, filling, refs, wire

ROOT = Path(__file__).resolve().parents[1]


def test_both_sides_have_the_same_file() -> None:
    mine, theirs = (ROOT / p for p in ("app/core/onprem/wire.py", "connector/ficium_connector/wire.py"))
    assert mine.read_bytes() == theirs.read_bytes(), "copy app/core/onprem/wire.py over the connector's"


def test_the_portal_names_the_version_that_is_here() -> None:
    assert f'__version__ = "{connectors.LATEST}"' in (ROOT / "connector/ficium_connector/__init__.py").read_text()
    for guide in ("compose.yaml", "README.md"):
        assert f"ficium-connector:{connectors.LATEST}" in (ROOT / "connector" / guide).read_text()


def test_a_box_opens_for_one_key_and_one_message() -> None:
    key, other = X25519PrivateKey.generate(), X25519PrivateKey.generate()
    box = wire.seal("ask", "c-1", "m-1", key.public_key().public_bytes_raw(), {"name": "Zoé"}, b"file")
    assert wire.unseal("ask", "c-1", "m-1", key, box) == ({"name": "Zoé"}, b"file")
    assert "Zoé".encode() not in box
    for kind, connector, message, k, b in (
        ("answer", "c-1", "m-1", key, box), ("ask", "c-2", "m-1", key, box), ("ask", "c-1", "m-2", key, box),
        ("ask", "c-1", "m-1", other, box), ("ask", "c-1", "m-1", key, box[:-1] + bytes([box[-1] ^ 1])),
        ("ask", "c-1", "m-1", key, b"")):
        with pytest.raises(wire.WireError):
            wire.unseal(kind, connector, message, k, b)


def test_a_signature_is_for_exactly_these_words() -> None:
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes_raw()
    signed = wire.sign(key, *wire.message_parts("c-1", "m-1", None, b"box"))
    assert wire.signed_by(public, signed, *wire.message_parts("c-1", "m-1", None, b"box"))
    for parts in (("c-2", "m-1", None, b"box"), ("c-1", "m-2", None, b"box"),
                  ("c-1", "m-1", "a-reply-key", b"box"), ("c-1", "m-1", None, b"another")):
        assert not wire.signed_by(public, signed, *wire.message_parts(*parts))
    assert not wire.signed_by(public, "not base64", "x") and not wire.signed_by(b"short", signed, "x")
    with pytest.raises(wire.WireError):
        wire.sign(key, "two\nlines")        # a line break is what separates the parts


ROW = "0a" * 16


def test_references_are_found_and_replaced_wherever_they_stand() -> None:
    name, note = refs.ref("client", ROW, "full_name"), refs.ref("text", ROW, "body")
    answer = {"client": name, "words": f"Reason: {note}.", "list": [name, 1, None, {"deep": note}], "n": 2.5}
    assert refs.found_in(answer) == [("client", ROW, "full_name"), ("text", ROW, "body")]
    values = {("client", ROW, "full_name"): "Ann Li", ("text", ROW, "body"): None}
    assert refs.replaced(answer, values) == {
        "client": "Ann Li", "words": "Reason: .", "list": ["Ann Li", 1, None, {"deep": None}], "n": 2.5}
    assert refs.is_ref(name) and not refs.is_ref(f"{name} ") and not refs.is_ref("Ann") and not refs.is_ref(None)
    assert len(refs.ref("client", ROW, "document_number")) <= 64, "fits where a core banking reference does"


@pytest.mark.parametrize("path", [
    "onprem/../x", "onprem/3f8a1b2c-5d4e-4f60-9a71-0b2c3d4e5f60/../other/x.pdf", "deals/x.pdf", "onprem/abc/x.pdf",
    "onprem/3F8A1B2C-5D4E-4F60-9A71-0B2C3D4E5F60/x.pdf", "onprem/3f8a1b2c-5d4e-4f60-9a71-0b2c3d4e5f60/a b.pdf"])
def test_only_paths_made_here_are_files_at_a_bank(path: str) -> None:
    with pytest.raises(ValueError):
        refs.bank_of(path)


def test_what_a_screen_shows_instead_is_never_taken_for_a_reference() -> None:
    assert not refs.found_in([filling.UNREACHABLE, filling.MISSING])
