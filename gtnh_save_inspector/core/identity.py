"""Validate machine identities against the registration that supplied them."""

from __future__ import annotations


def registered_identity_ok(label, fields, ids, mid, records):
    """A single registration must account for every supplied identity field.

    A short row may only have a label and mID. In auto mode, never mix a
    category from one profile with the ID list of a different profile.
    """
    for machine in records:
        if label not in (machine.label, machine.class_name):
            continue
        if machine.ids and mid not in machine.ids:
            continue
        if any(key in fields and fields[key] != expected for key, expected in (
                ("machineName", machine.label), ("machineCategory", machine.category),
                ("machineClass", machine.class_name), ("machineDisplay", machine.display),
                ("machineDisplayZh", machine.display_zh))):
            continue
        expected_ids = (mid,) if machine.category == "pipe" else machine.ids
        if ids is not None and (not ids or mid not in ids or any(n not in expected_ids for n in ids)):
            continue
        return True
    return False
