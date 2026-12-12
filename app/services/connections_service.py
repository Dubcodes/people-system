"""Evidence-led relationship intelligence and audited correction helpers."""
from __future__ import annotations

from collections import Counter
from datetime import date, timedelta
import json
from typing import Any

from sqlalchemy.orm import Session

from models import Alias, FramePullImport, Horse, HorsePerson, Image, Person, PersonRole, PersonStable, Race, RaceEntry, RaceMeeting, Role, Stable
from services.audit_service import record_audit_event
from services.time_service import is_active_on_date, local_today, periods_overlap


KNOWN_HORSE_RELATIONSHIPS = {
    "assistant trainer", "associate", "co-trainer", "foreperson", "jockey", "owner",
    "racing manager", "stable manager", "stable representative", "staff", "trackwork rider", "trainer",
}


def _person_payload(person: Person) -> dict[str, Any]:
    return {"id": person.id, "name": person.name}


def _stable_payload(stable: Stable) -> dict[str, Any]:
    return {"id": stable.id, "name": stable.name}


def _horse_payload(horse: Horse) -> dict[str, Any]:
    return {"id": horse.id, "name": horse.name}


def _active(items):
    today = local_today()
    return [item for item in items if is_active_on_date(item.start_date, item.end_date, today)]


def _frame_pull_status(item: FramePullImport) -> str:
    return "acknowledged" if item.acknowledged_at else ("failed" if item.acknowledgement_error else "pending")


def _role_names(person: Person) -> list[str]:
    return sorted({item.role.name for item in _active(person.role_assignments) if item.role})


def _person_images(person: Person) -> list[Image]:
    return [item for item in person.images if item.deleted_at is None]


def _person_stables(person: Person) -> list[Stable]:
    return [item.stable for item in _active(person.stable_assignments) if item.stable]


def _person_horse_links(person: Person) -> list[HorsePerson]:
    return [item for item in _active(person.horse_links) if item.horse]


def _is_stable_rep(person: Person) -> bool:
    return any("stable rep" in name.casefold() or "stable representative" in name.casefold() for name in _role_names(person))


def _is_trainer(person: Person) -> bool:
    return any("trainer" in name.casefold() for name in _role_names(person))


def _entry_trainer_ids(entry: RaceEntry) -> set[int]:
    """Read the primary and legacy text-encoded additional trainer IDs safely."""
    ids = {entry.trainer_id} if entry.trainer_id else set()
    raw = (entry.additional_trainer_ids or "").strip()
    if not raw:
        return ids
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        value = [part.strip() for part in raw.split(",")]
    if isinstance(value, dict):
        value = value.get("ids", [])
    if not isinstance(value, list):
        value = [value]
    for item in value:
        try:
            ids.add(int(item))
        except (TypeError, ValueError):
            continue
    return ids


def observed_trainers(db: Session, horse_id: int) -> list[dict[str, Any]]:
    entries = db.query(RaceEntry).filter(RaceEntry.horse_id == horse_id).all()
    latest_race_date = max((entry.race.date for entry in entries if entry.race and entry.race.date), default=None)
    grouped: dict[int, list[RaceEntry]] = {}
    for entry in entries:
        for person_id in _entry_trainer_ids(entry):
            grouped.setdefault(person_id, []).append(entry)
    output = []
    for person_id, rows in grouped.items():
        person = db.get(Person, person_id)
        if not person or person.deleted_at:
            continue
        dated = [row.race.date for row in rows if row.race and row.race.date]
        tracks = sorted({row.race.track for row in rows if row.race and row.race.track})
        observed_date = max(dated) if dated else None
        output.append({**_person_payload(person), "appearances": len(rows), "latest_date": observed_date.isoformat() if observed_date else None, "latest_cohort": bool(latest_race_date and observed_date == latest_race_date), "tracks": tracks[:6]})
    return sorted(output, key=lambda item: (not item["latest_cohort"], -item["appearances"], item["name"].casefold()))


def _current_stable_ids(person: Person) -> set[int]:
    return {item.stable_id for item in _active(person.stable_assignments)}


def horse_stable_suggestion(db: Session, horse: Horse) -> dict[str, Any] | None:
    trainers = [item for item in observed_trainers(db, horse.id) if item["latest_cohort"]]
    stable_ids = set()
    for trainer in trainers:
        person = db.get(Person, trainer["id"])
        stable_ids.update(_current_stable_ids(person) if person else set())
    if len(stable_ids) != 1:
        return None
    stable = db.get(Stable, stable_ids.pop())
    if not stable:
        return None
    return {
        "stable": _stable_payload(stable),
        "evidence": "Observed trainer evidence agrees on one confirmed current stable.",
        "observed_trainers": trainers,
    }


def person_stable_suggestion(person: Person) -> dict[str, Any] | None:
    """Suggest only when every current trainer relationship with a known stable agrees.

    This is deliberately stricter than a best-match score: unknown or conflicting
    horse stables mean an operator must review the relationship manually.
    """
    trainer_links = [
        link for link in _person_horse_links(person)
        if "trainer" in link.role.casefold()
    ]
    if len(trainer_links) < 2 or any(not link.horse or not link.horse.stable_id for link in trainer_links):
        return None
    stable_ids = {link.horse.stable_id for link in trainer_links}
    if len(stable_ids) != 1:
        return None
    stable = next((link.horse.stable for link in trainer_links if link.horse and link.horse.stable), None)
    if not stable:
        return None
    return {
        "stable": _stable_payload(stable),
        "evidence": f"{len(trainer_links)} current trainer-linked horses all have this canonical stable.",
        "horse_count": len(trainer_links),
    }


def set_person_stable(db: Session, person_id: int, stable_id: int | None, *, end_current: bool = False) -> dict[str, Any]:
    person = db.get(Person, person_id)
    if not person or person.deleted_at:
        raise ValueError("Person not found.")
    today = local_today()
    yesterday = today - timedelta(days=1)
    current = _active(person.stable_assignments)
    before = {"stable_ids": [item.stable_id for item in current]}
    if end_current:
        to_close = current
    else:
        stable = db.get(Stable, stable_id or 0)
        if not stable:
            raise ValueError("Stable not found.")
        target_current = any(item.stable_id == stable.id for item in current)
        to_close = [item for item in current if item.stable_id != stable.id]
        scheduled_target = None
        if not target_current:
            future_targets = [item for item in person.stable_assignments if item.stable_id == stable.id and item.start_date and item.start_date > today]
            if len(future_targets) > 1:
                raise ValueError("Multiple future assignments to this stable exist. Edit the timeline explicitly.")
            scheduled_target = future_targets[0] if future_targets else None
    if any(item.start_date and item.start_date > yesterday for item in to_close):
        raise ValueError("A stable assignment beginning today cannot be ended now without an invalid date range. Edit its timeline explicitly.")
    for item in to_close:
        item.end_date = yesterday
    if not end_current and not target_current:
        if scheduled_target is not None:
            scheduled_target.start_date = today
        else:
            db.add(PersonStable(person_id=person.id, stable_id=stable.id, start_date=today))
    db.flush()
    after = {"stable_ids": [item.stable_id for item in _active(db.query(PersonStable).filter(PersonStable.person_id == person.id).all())]}
    record_audit_event(db, "connections_set_person_stable", "person", person.id, before={**before, "effective_date": today.isoformat()}, after={**after, "effective_date": today.isoformat()}, actor="edit")
    db.commit()
    return after


def set_horse_stable(db: Session, horse_id: int, stable_id: int | None) -> dict[str, Any]:
    horse = db.get(Horse, horse_id)
    if not horse:
        raise ValueError("Horse not found.")
    if stable_id is not None and not db.get(Stable, stable_id):
        raise ValueError("Stable not found.")
    before = {"stable_id": horse.stable_id}
    horse.stable_id = stable_id
    record_audit_event(db, "connections_set_horse_stable", "horse", horse.id, before=before, after={"stable_id": stable_id}, actor="edit")
    db.commit()
    return {"stable_id": stable_id}


def set_horse_associate(
    db: Session, horse_id: int, person_id: int, role: str, *, end: bool = False,
    start_date: date | None = None, end_date: date | None = None,
) -> dict[str, Any]:
    horse, person = db.get(Horse, horse_id), db.get(Person, person_id)
    if not horse or not person or person.deleted_at or not role.strip():
        raise ValueError("Horse, active person, and role are required.")
    if start_date and end_date and start_date > end_date:
        raise ValueError("Start date must not be after the final active date.")
    normalized_role = " ".join(role.casefold().split())
    same_role = [link for link in horse.people if link.person_id == person_id and " ".join(link.role.casefold().split()) == normalized_role]
    links = [link for link in same_role if _active([link])]
    before = {"links": [{"id": link.id, "role": link.role, "start_date": link.start_date, "end_date": link.end_date} for link in links]}
    created = None
    if end and not links:
        raise ValueError("Current relationship with that role was not found.")
    if len(links) > 1:
        raise ValueError(f"Multiple current {role.strip()} periods exist. Edit the timeline explicitly.")
    final_date = end_date or (local_today() if end else None)
    edited = links[0] if links else None
    resulting_start = start_date if start_date is not None else (edited.start_date if edited else None)
    resulting_end = final_date if final_date is not None else (edited.end_date if edited else None)
    if resulting_start and resulting_end and resulting_start > resulting_end:
        raise ValueError("Start date must not be after the final active date.")
    if any(periods_overlap(resulting_start, resulting_end, other.start_date, other.end_date) for other in same_role if other is not edited):
        raise ValueError(f"This {role.strip()} relationship would overlap an existing {role.strip()} period. Edit the existing timeline instead.")
    if final_date is not None and links:
        for link in links:
            if start_date is not None:
                link.start_date = start_date
            link.end_date = final_date
    elif links:
        if start_date is not None:
            links[0].start_date = start_date
    else:
        created = HorsePerson(horse_id=horse.id, person_id=person.id, role=role.strip(), start_date=start_date, end_date=end_date)
        db.add(created)
    db.flush()
    targeted = [link for link in horse.people if link.person_id == person_id and " ".join(link.role.casefold().split()) == normalized_role]
    if created is not None and created not in targeted:
        targeted.append(created)
    after = {"links": [{"id": link.id, "role": link.role, "start_date": link.start_date, "end_date": link.end_date} for link in targeted], "person_id": person_id, "target_role": role.strip(), "ended": bool(end or end_date)}
    record_audit_event(db, "connections_set_horse_associate", "horse", horse.id, before=before, after=after, actor="edit")
    db.commit()
    return {"status": "ok"}


def connections_summary(db: Session) -> dict[str, Any]:
    """Return deterministic, read-only counts and bounded relationship gaps."""
    people = db.query(Person).filter(Person.deleted_at.is_(None)).all()
    stables = db.query(Stable).all()
    horses = db.query(Horse).all()
    imports = db.query(FramePullImport).all()
    current_stables = _active(db.query(PersonStable).all())
    current_stable_people = {item.person_id for item in current_stables}
    current_stable_ids = {item.stable_id for item in current_stables}
    active_horse_links = _active(db.query(HorsePerson).all())
    active_images = db.query(Image).filter(Image.deleted_at.is_(None)).all()
    aliases = db.query(Alias).all()

    stable_reps_without_stable = [person for person in people if _is_stable_rep(person) and person.id not in current_stable_people]
    trainers_without_stable = [person for person in people if _is_trainer(person) and person.id not in current_stable_people]
    people_without_images = [person for person in people if not _person_images(person)]
    people_without_aliases = [person for person in people if not person.aliases]
    sparse_people = [person for person in people if not _person_images(person) and not person.aliases and not _person_stables(person) and not _person_horse_links(person)]
    unusual_links = [link for link in active_horse_links if link.role.casefold().strip() not in KNOWN_HORSE_RELATIONSHIPS]
    horses_without_stable = [horse for horse in horses if not horse.stable_id]
    observed_without_confirmed = []
    trainer_conflicts = []
    horse_stable_conflicts = []
    for horse in horses:
        confirmed_trainers = {link.person_id for link in _active(horse.people) if "trainer" in link.role.casefold()}
        observed = observed_trainers(db, horse.id)
        latest = [trainer for trainer in observed if trainer["latest_cohort"]]
        observed_ids = {trainer["id"] for trainer in latest}
        for trainer in latest:
            if trainer["id"] not in confirmed_trainers:
                observed_without_confirmed.append({"id": horse.id, "name": f"{horse.name} → {trainer['name']}", "appearances": trainer["appearances"], "latest_date": trainer["latest_date"], "record_url": "/connections"})
        if confirmed_trainers and observed_ids and not confirmed_trainers.intersection(observed_ids):
            trainer_conflicts.append({"id": horse.id, "name": horse.name, "confirmed": ", ".join(link.person.name for link in _active(horse.people) if link.person_id in confirmed_trainers and link.person), "observed": ", ".join(item["name"] for item in latest), "latest_date": max((item["latest_date"] or "" for item in latest), default=None), "record_url": "/connections"})
        suggested = horse_stable_suggestion(db, horse)
        if horse.stable_id and suggested and suggested["stable"]["id"] != horse.stable_id:
            horse_stable_conflicts.append({"id": horse.id, "name": horse.name, "stable": horse.stable.name if horse.stable else None, "suggested_stable": suggested["stable"]["name"], "record_url": "/connections"})
    multi_current_stables = [person for person in people if len(_active(person.stable_assignments)) > 1]
    inactive_people_links = [link for link in active_horse_links if link.person and link.person.deleted_at]
    frame_statuses = Counter(_frame_pull_status(item) for item in imports)

    def people_gap(label: str, rows: list[Person], reason: str) -> dict[str, Any]:
        return {
            "key": label.casefold().replace(" ", "_"), "label": label, "count": len(rows), "reason": reason,
            "items": [{**_person_payload(item), "record_url": f"/records?person={item.id}"} for item in sorted(rows, key=lambda item: item.name.casefold())[:50]],
        }

    return {
        "summary": {
            "people": len(people), "people_with_images": len({item.person_id for item in active_images}),
            "people_without_images": len(people_without_images), "stables": len(stables),
            "people_with_stable": len(current_stable_people), "people_without_stable": len(people) - len(current_stable_people),
            "stable_reps": sum(_is_stable_rep(person) for person in people),
            "horses": len(horses), "horse_person_relationships": len(active_horse_links),
            "race_entries": db.query(RaceEntry).count(), "race_meetings": db.query(RaceMeeting).count(),
            "frame_pull_imports": len(imports), "frame_pull_acknowledged": frame_statuses["acknowledged"],
            "frame_pull_pending": frame_statuses["pending"], "frame_pull_failed": frame_statuses["failed"],
            "aliases": len(aliases), "people_without_aliases": len(people_without_aliases),
        },
        "quality": [
            people_gap("Stable reps without stable", stable_reps_without_stable, "Role indicates a Stable Representative, but no current stable relationship exists."),
            people_gap("Trainers without stable", trainers_without_stable, "Trainer role has no current stable relationship."),
            {"key": "stables_without_people", "label": "Stables without current people", "count": len([stable for stable in stables if stable.id not in current_stable_ids]), "reason": "Stable has no current PersonStable relationship.", "items": [{**_stable_payload(stable), "record_url": "/records"} for stable in sorted((stable for stable in stables if stable.id not in current_stable_ids), key=lambda item: item.name.casefold())[:50]]},
            people_gap("People without images", people_without_images, "No active image is linked to this person."),
            people_gap("People without aliases", people_without_aliases, "No alternate name is recorded."),
            people_gap("Sparse relationship records", sparse_people, "No active image, alias, stable, or horse relationship is recorded."),
            {"key": "horses_without_stable", "label": "Horses without current stable", "count": len(horses_without_stable), "reason": "Horse has no canonical stable assignment.", "items": [{**_horse_payload(horse), "record_url": "/connections"} for horse in horses_without_stable[:50]]},
            {"key": "observed_trainers_without_confirmed_link", "label": "Observed trainers without confirmed link", "count": len(observed_without_confirmed), "reason": "Recent imported race evidence is not a canonical HorsePerson relationship.", "items": observed_without_confirmed[:50]},
            {"key": "confirmed_trainer_conflicts", "label": "Confirmed trainer links conflicting with observed evidence", "count": len(trainer_conflicts), "reason": "A horse has observed trainer evidence but none of its confirmed current trainer links match. Review dates before changing history.", "items": trainer_conflicts[:50]},
            {"key": "horse_stable_conflicts", "label": "Horse stable conflicts", "count": len(horse_stable_conflicts), "reason": "The horse's canonical stable differs from the single stable supported by current observed trainer evidence.", "items": horse_stable_conflicts[:50]},
            people_gap("Multiple current stable assignments", multi_current_stables, "More than one current PersonStable assignment is present; confirm the active relationship."),
            {"key": "unusual_horse_roles", "label": "Unusual horse-person roles", "count": len(unusual_links), "reason": "Active HorsePerson relationship role is outside the known relationship vocabulary.", "items": [{"id": link.id, "name": f"{link.person.name if link.person else 'Unknown person'} → {link.horse.name if link.horse else 'Unknown horse'}", "role": link.role, "record_url": f"/records?person={link.person_id}"} for link in unusual_links[:50]]},
            {"key": "inactive_people_horse_links", "label": "Horse links to inactive people", "count": len(inactive_people_links), "reason": "The current relationship points to an inactive person and should be reviewed rather than silently deleted.", "items": [{"id": link.id, "name": f"{link.person.name} → {link.horse.name if link.horse else 'Unknown horse'}", "role": link.role, "record_url": "/connections"} for link in inactive_people_links[:50]]},
            {"key": "frame_pull_attention", "label": "Frame Pull acknowledgement attention", "count": frame_statuses["pending"] + frame_statuses["failed"], "reason": "Imported Frame Pull results are pending acknowledgement or need acknowledgement retry.", "items": [{"id": item.id, "name": item.person.name if item.person else item.original_name or "Unknown person", "status": _frame_pull_status(item), "track": item.track, "race_day": item.race_day, "record_url": f"/records?person={item.person_id}"} for item in imports if _frame_pull_status(item) in {"pending", "failed"}][:50]},
        ],
    }


def search_connections(db: Session, query: str, limit: int = 20) -> list[dict[str, Any]]:
    key = " ".join((query or "").casefold().split())
    if not key:
        return []
    matches: list[dict[str, Any]] = []
    for person in db.query(Person).filter(Person.deleted_at.is_(None)).all():
        aliases = [item.alias for item in person.aliases]
        if key in person.name.casefold() or any(key in alias.casefold() for alias in aliases):
            matches.append({"entity_type": "person", **_person_payload(person), "detail": ", ".join(_role_names(person)) or "Person"})
    for stable in db.query(Stable).all():
        if key in stable.name.casefold():
            matches.append({"entity_type": "stable", **_stable_payload(stable), "detail": "Stable"})
    for horse in db.query(Horse).all():
        if key in horse.name.casefold():
            matches.append({"entity_type": "horse", **_horse_payload(horse), "detail": horse.stable.name if horse.stable else "Horse"})
    return sorted(matches, key=lambda item: (item["name"].casefold(), item["entity_type"]))[:limit]


def explore_connections(db: Session, entity_type: str, entity_id: int) -> dict[str, Any] | None:
    if entity_type == "person":
        person = db.get(Person, entity_id)
        if not person or person.deleted_at:
            return None
        stables = _person_stables(person)
        horse_links = _person_horse_links(person)
        frame_imports = db.query(FramePullImport).filter(FramePullImport.person_id == person.id).order_by(FramePullImport.imported_at.desc()).limit(8).all()
        return {
            "entity": {"type": "person", **_person_payload(person)},
            "roles": _role_names(person), "aliases": sorted(item.alias for item in person.aliases), "image_count": len(_person_images(person)),
            "stable_suggestion": person_stable_suggestion(person),
            "stables": [{**_stable_payload(stable), "people": [_person_payload(item.person) for item in _active(stable.people) if item.person and not item.person.deleted_at][:12], "horses": [_horse_payload(horse) for horse in stable.horses][:12]} for stable in stables],
            "horses": [{**_horse_payload(link.horse), "role": link.role, "stable": link.horse.stable.name if link.horse.stable else None} for link in horse_links],
            "frame_pull": [{"id": item.id, "source_kind": item.source_kind, "track": item.track, "race_day": item.race_day, "role_context": item.role_context, "status": _frame_pull_status(item), "imported_at": item.imported_at.isoformat() if item.imported_at else None} for item in frame_imports],
        }
    if entity_type == "stable":
        stable = db.get(Stable, entity_id)
        if not stable:
            return None
        return {
            "entity": {"type": "stable", **_stable_payload(stable)},
            "people": [{**_person_payload(item.person), "roles": _role_names(item.person)} for item in _active(stable.people) if item.person and not item.person.deleted_at],
            "horses": [{**_horse_payload(horse), "people": [{**_person_payload(link.person), "role": link.role} for link in _active(horse.people) if link.person and not link.person.deleted_at]} for horse in stable.horses],
        }
    if entity_type == "horse":
        horse = db.get(Horse, entity_id)
        if not horse:
            return None
        entries = db.query(RaceEntry).filter(RaceEntry.horse_id == horse.id).order_by(RaceEntry.id.desc()).limit(8).all()
        return {
            "entity": {"type": "horse", **_horse_payload(horse)},
            "stable": _stable_payload(horse.stable) if horse.stable else None,
            "people": [{**_person_payload(link.person), "role": link.role} for link in _active(horse.people) if link.person and not link.person.deleted_at],
            "race_entries": [{"race_id": entry.race_id, "track": entry.race.track if entry.race else None, "date": entry.race.date.isoformat() if entry.race and entry.race.date else None, "race_number": entry.race.race_number if entry.race else None, "horse_number": entry.horse_number} for entry in entries],
            "observed_trainers": observed_trainers(db, horse.id),
            "stable_suggestion": horse_stable_suggestion(db, horse),
        }
    return None
