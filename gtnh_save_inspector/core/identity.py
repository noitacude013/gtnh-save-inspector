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


def offline_registration(label, fields, packs):
    """Resolve one saved built-in row without borrowing names from a different pack.

    A pack can supply an ID, a signature-only class or a legacy ID name.
    A direct hit in one pack does not rule out a signature in another. The
    original tile is unavailable on replay, so check the identity the schema
    actually saved, including its display name, category and ID list.
    """
    from ..machines import _legacy_machine, registry

    mid = fields.get("mID")
    if type(mid) is not int:
        return None
    ids = fields.get("machineIds")
    if ids is not None and not isinstance(ids, list):
        return None
    short_match = None
    exact_match = None
    for pack in packs:
        direct = pack.machine_for_id(mid)
        machine = direct or _legacy_machine(mid, pack, strict=True)
        if machine is not None and label in (machine.label, machine.class_name):
            if not registered_identity_ok(label, fields, ids, mid, (machine,)):
                continue
        elif direct is None:
            # Signature recognition can identify an unregistered tier
            # of a factory. Its registered tiers do not belong to this ID.
            machine = pack.machine_for_class(label)
            if not (machine is not None and machine.signature and fields.get("machineCategory")
                    and (ids is None or (machine.category == "pipe" and ids == [mid]))
                    and matches_registration(label, fields, machine)):
                continue
        else:
            continue
        # Auto scans may share an English name across packs with different
        # translations. The writer omits Chinese when identical to English.
        translated = bool(machine.display_zh and machine.display_zh != machine.display)
        if (bool(machine.display) == ("machineDisplay" in fields)
                and translated == ("machineDisplayZh" in fields)):
            if "machineClass" in fields or label not in registry().ambiguous_classes:
                return machine
            if exact_match and exact_match.class_name != machine.class_name:
                return None  # Older auto snapshot with indistinguishable registrations.
            exact_match = machine
        short_match = short_match or machine
    return exact_match or short_match
