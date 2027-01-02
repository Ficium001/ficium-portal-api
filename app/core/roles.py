# =============================================================
# ficium-portal-api — Institution role constants
#
# `user_role` comes from the bank database at each request (core/member_context.py):
# "institution_admin" for a bank's admins, else "member". "admin" and "super_admin"
# are legacy values kept so an old row can never widen or narrow access by surprise.
#
# This tuple is the
# single source of truth for "counts as an institution admin" across the
# API. Do not redefine this check locally in individual routers — every
# admin-gated endpoint must import and use this constant, or a role can
# silently be excluded from every admin check at once, as happened previously.
# =============================================================

INSTITUTION_ADMIN_ROLES: tuple[str, ...] = ("admin", "institution_admin", "super_admin")

# The names people see for the access keys below, as on the portal's own pages
# (ficium-portal src/shared/lib/modules.ts), so that a refusal says what to ask for.
MODULE_LABELS: dict[str, str] = {
    "inst:marketplace": "Requests and messages",
    "inst:pipeline": "Deals",
    "inst:booking": "Booking",
    "inst:doctemplates": "Document templates",
    "inst:approvals": "Credit decisions",
    "inst:bids": "Bids",
    "inst:team": "People and departments",
}
