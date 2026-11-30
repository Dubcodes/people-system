"""Read-only relationship intelligence built from the existing People data model."""
from __future__ import annotations

from collections import Counter
from typing import Any

from sqlalchemy.orm import Session

from models import Alias, FramePullImport, Horse, HorsePerson, Image, Person, PersonRole, PersonStable, Race, RaceEntry, RaceMeeting, Role, Stable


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
    return [item for item in items if item.end_date is None]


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


def connections_summary(db: Session) -> dict[str, Any]:
    """Return deterministic, read-only counts and bounded relationship gaps."""
    people = db.query(Person).filter(Person.deleted_at.is_(None)).all()
    stables = db.query(Stable).all()
    horses = db.query(Horse).all()
    imports = db.query(FramePullImport).all()
    current_stable_people = {item.person_id for item in db.query(PersonStable).filter(PersonStable.end_date.is_(None)).all()}
    current_stable_ids = {item.stable_id for item in db.query(PersonStable).filter(PersonStable.end_date.is_(None)).all()}
    active_horse_links = db.query(HorsePerson).filter(HorsePerson.end_date.is_(None)).all()
    active_images = db.query(Image).filter(Image.deleted_at.is_(None)).all()
    aliases = db.query(Alias).all()

    stable_reps_without_stable = [person for person in people if _is_stable_rep(person) and person.id not in current_stable_people]
    trainers_without_stable = [person for person in people if _is_trainer(person) and person.id not in current_stable_people]
    people_without_images = [person for person in people if not _person_images(person)]
    people_without_aliases = [person for person in people if not person.aliases]
    sparse_people = [person for person in people if not _person_images(person) and not person.aliases and not _person_stables(person) and not _person_horse_links(person)]
    unusual_links = [link for link in active_horse_links if link.role.casefold().strip() not in KNOWN_HORSE_RELATIONSHIPS]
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
            {"key": "unusual_horse_roles", "label": "Unusual horse-person roles", "count": len(unusual_links), "reason": "Active HorsePerson relationship role is outside the known relationship vocabulary.", "items": [{"id": link.id, "name": f"{link.person.name if link.person else 'Unknown person'} → {link.horse.name if link.horse else 'Unknown horse'}", "role": link.role, "record_url": f"/records?person={link.person_id}"} for link in unusual_links[:50]]},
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
        }
    return None
