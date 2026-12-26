"""What may leave the machine with a result: the shape of an answer, never a person's data."""

from __future__ import annotations

import pytest

from workflows.testing.masking import MASK, mask, mask_text, personal_path


def test_a_profile_response_keeps_its_shape_and_loses_the_person():
    body = {"data": {"widgets": [
        {"type": "user_details", "data": {"name": "Asha Rao", "phone_number": {"icon": "i", "text": "+91-9876543210"},
                                          "profile_image": {"url": "https://x/p.png"}, "edit_cta": {"text": "Edit"}}},
        {"type": "menu_list", "data": {"header": "Orders", "list_items": [{"title": "My orders", "name": "orders"}]}}]}}
    out = mask(body)
    user, menu = out["data"]["widgets"]
    assert user["data"]["name"] == MASK and user["data"]["phone_number"]["text"] == MASK
    assert user["data"]["profile_image"] == {"url": MASK} and user["data"]["edit_cta"] == {"text": "Edit"}
    assert menu == body["data"]["widgets"][1]                                 # a component's name is not a person's
    assert body["data"]["widgets"][0]["data"]["name"] == "Asha Rao"            # a copy: the verdict used the original


def test_an_empty_field_stays_empty_because_that_is_the_finding():
    assert mask({"patient": {"name": None, "email": "", "is_patient_locked": False, "gender": "f"}}) == \
        {"patient": {"name": None, "email": "", "is_patient_locked": False, "gender": "f"}}
    assert mask({"patient": None, "candidate": None}) == {"patient": None, "candidate": None}


@pytest.mark.parametrize("key", ["phoneNumber", "phone_number", "Email", "date_of_birth", "authToken", "profile_photo"])
def test_a_personal_field_is_known_however_it_is_spelled(key):
    assert mask({key: "x"}) == {key: MASK}


def test_numbers_and_emails_inside_text_go_too_but_ids_stay():
    assert mask_text("sent to 9876543210 and a.b@x.co.in") == f"sent to {MASK} and {MASK}"
    assert mask_text("order PO12345678901, at 1766685600, id 66fb7a6dfc64dbae7b3eea9b") == \
        "order PO12345678901, at 1766685600, id 66fb7a6dfc64dbae7b3eea9b"


@pytest.mark.parametrize("path, personal", [
    ("patient.date_of_birth", True), ("data.patient.name", True), ("data.widgets[type=user_details].data.name", True),
    ("data.widgets.0.data.phone_number.text", True), ("data.widgets.0.type", False), ("patient.gender", False)])
def test_which_paths_lead_to_personal_data(path, personal):
    assert personal_path(path) is personal
