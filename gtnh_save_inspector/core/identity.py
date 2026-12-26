"""Validate machine identities against the registration that supplied them."""

from __future__ import annotations


def matches_registration(label, fields, machine):
    """Check the available names against one registration, including signature-only IDs."""
    return label in (machine.label, machine.class_name) and all(
        key not in fields or fields[key] == expected for key, expected in (
            ("machineName", machine.label), ("machineCategory", machine.category),
            ("machineClass", machine.class_name), ("machineDisplay", machine.display),
            ("machineDisplayZh", machine.display_zh)))


def registered_identity_ok(label, fields, ids, mid, records):
    """A single registration must account for every supplied identity field.

    A short row may only have a label and mID. In auto mode, never mix a
    category from one profile with the ID list of a different profile.
    """
    for machine in records:
        if not matches_registration(label, fields, machine):
            continue
        if machine.ids and mid not in machine.ids:
            continue
        expected_ids = (mid,) if machine.category == "pipe" else machine.ids
        if ids is not None and (not ids or mid not in ids or any(n not in expected_ids for n in ids)):
            continue
        return True
    return False
