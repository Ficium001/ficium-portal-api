"""What an API key can be allowed to do: the one list.

POST /api-keys accepts only these, GET /api-keys/scopes serves them to the portal, and every
bank API route names one of them (tests/test_api_keys.py checks that each is really used: three
others used to be on offer and did nothing).
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Scope:
    key: str
    label: str
    description: str
    writes: bool = False


SCOPES: tuple[Scope, ...] = (
    Scope("marketplace:read", "Read requests", "See open client requests you can bid on."),
    Scope("bids:read", "Read bids", "See your own bids and what became of them."),
    Scope("bids:write", "Place bids", "Send and improve bids, under your four-eyes setting.", True),
    Scope("pipeline:read", "Read deals",
          "See your deals: terms, stages, documents asked for, credit decisions and bookings."),
    Scope("clients:read", "Read client details",
          "See the name, contact details, ID number and income of clients who accepted your bid. "
          "Every read is in your audit log."),
    Scope("pipeline:write", "Update deals",
          "Complete stages, record credit decisions and bookings.", True),
    Scope("tests:write", "Run tests",
          "Create test requests and answer as their client. Only in the test environment.", True),
    Scope("analytics:read", "Read figures", "Read your bid and deal totals."),
)
SCOPE_KEYS = frozenset(s.key for s in SCOPES)
