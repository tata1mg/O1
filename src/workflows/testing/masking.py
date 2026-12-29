"""Personal data out of what a run shows or uploads.

A response kept as evidence goes to a store other people read. Values are replaced, never keys, so a reader still
sees the shape of the answer and which fields were filled; `null`, `""` and booleans stay, because whether a field
was empty is often the finding. What is masked: phone numbers, emails, dates of birth, addresses, photos and
credentials wherever they are, a `name` only when it is a person's (a component has a name too), and any phone number
or email inside other text.
"""

from __future__ import annotations

import re

MASK = "[masked]"
#: field names as `_norm` writes them: `phone_number`, `phoneNumber` and `Phone-Number` are one name
_PERSONAL = frozenset(
    "phone phonenumber phoneno mobile mobilenumber mobileno contactnumber alternatenumber email emailid emailaddress "
    "corporateemail workemail dateofbirth dob birthdate address addressline1 addressline2 fulladdress firstname "
    "lastname fullname username patientname candidatename profilephoto profileimage abhaid abhanumber abhaaddress "
    "healthid otp password secret token authtoken accesstoken refreshtoken authorization cookie".split())
#: an object under one of these names (or whose `type` is one) describes a person
_PERSON = frozenset("patient patients selfpatient candidate user users userdetails customer member".split())
#: an object that has one of these describes a person as well
_IDENTIFYING = frozenset("phonenumber mobile mobilenumber email dateofbirth dob firstname lastname".split())
_RE_PHONE = re.compile(r"(?<!\w)(?:\+?91[-\s]?)?[6-9]\d{9}(?!\w)")
_RE_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def _norm(key) -> str:
    return re.sub(r"[^a-z0-9]", "", str(key).lower())


def mask_text(text: str) -> str:
    """`text` with the phone numbers and emails in it replaced."""
    return _RE_EMAIL.sub(MASK, _RE_PHONE.sub(MASK, text or ""))


def _hide(value):
    """Every filled value under a personal field, whatever its shape."""
    if isinstance(value, dict):
        return {k: _hide(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_hide(v) for v in value]
    return value if value is None or value == "" or isinstance(value, bool) else MASK


def mask(payload, person: bool = False):
    """A copy of a JSON value with the personal data replaced. `person`: the value describes a person."""
    if isinstance(payload, list):
        return [mask(v, person) for v in payload]
    if isinstance(payload, str):
        return mask_text(payload)
    if not isinstance(payload, dict):
        return payload
    keys = {_norm(k) for k in payload}
    person = person or bool(keys & _IDENTIFYING)
    typed = _norm(payload.get("type")) in _PERSON
    out = {}
    for key, value in payload.items():
        name = _norm(key)
        if name in _PERSONAL or (name == "name" and person):
            out[key] = _hide(value)
        else:
            out[key] = mask(value, name in _PERSON or (typed and name == "data"))
    return out


def personal_path(path: str) -> bool:
    """Whether a case's body path (`patient.date_of_birth`) leads to personal data."""
    parts = [_norm(p) for p in re.split(r"[.\[\]=\"]+", path or "") if p]
    return bool(parts) and (any(p in _PERSONAL for p in parts)
                            or (parts[-1] == "name" and any(p in _PERSON for p in parts)))
