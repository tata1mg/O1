"""A case with no persona that says nobody is signed in is marked, so it never borrows somebody's login."""

from __future__ import annotations

import pytest

from workflows.testing import be_spec
from workflows.testing.store import Case


class Store:
    def __init__(self, *cases):
        self.cases = cases

    def list_cases(self, feature, status=None, tags=()):
        return list(self.cases)


def entry(pre, step="Send GET /v5/me", tags=("exec:http",)):
    text = f"**Precondition**\n\n{pre}\n\n**Test Steps**\n\n1. {step}\n2. Assert status == 401\n"
    return be_spec.derive(Store(Case(extid="TC-1", text=text, tags=tags)), "F")[0][0]


@pytest.mark.parametrize("pre, guest", [
    ("Guest or visitor shared context.", True), ("No auth token is sent.", True), ("Request without a login", True),
    ("User is not logged in", True), ("Logged-in user with a Self patient", False), ("n/a", False),
    ("Logged-in user whose request has no session token", False)])
def test_who_a_case_without_a_persona_is_for(pre, guest):
    assert entry(pre).get("guest", False) is guest


def test_a_persona_or_without_auth_already_says_who():
    assert "guest" not in entry("Guest session", tags=("exec:http", "persona:P1"))
    assert "guest" not in entry("Guest session", step="Send GET /v5/me without auth")
