"""Tenant-scoped member reads must not touch auth_portal.

The `authenticated` role (tenant sessions, RLS) has no USAGE on ficium-auth's schema,
so a join to it fails the whole query: on 8 Dec 2026 the Members list returned 500
and the portal showed "No team members yet"."""
import inspect

from app.api import members


def test_member_list_and_detail_do_not_read_auth_portal() -> None:
    for fn in (members.list_members, members.get_member):
        assert "auth_portal" not in inspect.getsource(fn), fn.__name__
