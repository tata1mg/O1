"""A case for one client must not be answered as another."""

from __future__ import annotations

import json

import pytest

from workflows.testing.header_map import apply_header_map, client_conflict, client_of, load_map

MAP = {"x-client": {"android": {"x-platform": "android-99.0.0"}}}
ENV = {"headers": {"x-platform": "mobileweb-0.0.1"}}


def case(**headers):
    return {"extid": "TC-1", "path": "/v5/profile", "headers": headers}


def test_the_mapped_header_is_added_and_the_cases_own_stays():
    c = case(**{"X-CLIENT": "Android"})
    c["setup"] = {"path": "/s", "headers": {"X-CLIENT": "android"}}
    assert apply_header_map([c], MAP) == [("TC-1", "x-client: Android", "x-platform: android-99.0.0"),
                                          ("TC-1", "x-client: android", "x-platform: android-99.0.0")]
    assert c["headers"] == {"X-CLIENT": "Android", "x-platform": "android-99.0.0"}
    assert client_conflict(c, ENV) == ""


def test_a_header_the_case_states_itself_wins():
    c = case(**{"X-CLIENT": "android", "X-Platform": "android-17.0.0"})
    assert apply_header_map([c], MAP) == [] and c["headers"]["X-Platform"] == "android-17.0.0"


def test_another_client_than_the_captured_one_is_a_conflict():
    """mars, 2026-12-25: `X-CLIENT: android` next to the curl's `x-platform: mobileweb` got the mobile web page."""
    assert "asks for android" in client_conflict(case(**{"X-CLIENT": "android"}), ENV)
    assert client_conflict(case(**{"X-CLIENT": "mobileweb"}), ENV) == ""
    assert client_conflict(case(), ENV) == ""
    assert client_conflict(case(**{"X-CLIENT": "android"}), {"headers": {"x-client": "web"}}) == ""


@pytest.mark.parametrize("value, client", [("mWeb", "mobileweb"), ("ios-17.0", "ios"), ("Healthkart", ""), (None, "")])
def test_a_client_is_known_by_any_of_its_spellings(value, client):
    assert client_of(value) == client


def test_a_map_file_is_read_without_its_notes_and_a_broken_one_is_refused(tmp_path):
    f = tmp_path / "h.json"
    f.write_text(json.dumps({"_why": "note", "X-CLIENT": {"Android": {"X-Platform": "a-1"}}}))
    assert load_map(f) == {"x-client": {"android": {"x-platform": "a-1"}}}
    assert load_map("") == {}
    f.write_text(json.dumps({"x-client": "android"}))
    with pytest.raises(ValueError, match="expected"):
        load_map(f)
    with pytest.raises(FileNotFoundError, match="no such file"):
        load_map(tmp_path / "none.json")
