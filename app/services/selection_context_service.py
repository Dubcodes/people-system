"""Canonical, internal-only Director selection context.

The Viewer state owns only IDs.  This service resolves those IDs through the
existing race/horse/person relationships so future consumers never infer truth
from page markup or a transient local highlight.
"""
from __future__ import annotations

import json
from datetime import date
from typing import Any

from sqlalchemy.orm import Session

from models import Horse, Person, Race, RaceEntry
from services.time_service import is_active_on_date, local_today


def _ids(value: str | None) -> list[int]:
    try:
        return [int(item) for item in json.loads(value or "[]") if int(item) > 0]
    except (TypeError, ValueError, json.JSONDecodeError):
        return []


def _person(person: Person | None) -> dict[str, Any] | None:
    return {"id": person.id, "name": person.name} if person and not person.deleted_at else None


def _entries_for_person(entries: list[RaceEntry], person_id: int, on_date: date) -> list[RaceEntry]:
    matches = []
    for entry in entries:
        linked = {entry.jockey_id, entry.trainer_id, *_ids(entry.additional_trainer_ids)}
        linked.update(link.person_id for link in (entry.horse.people if entry.horse else []) if is_active_on_date(link.start_date, link.end_date, on_date))
        if person_id in linked:
            matches.append(entry)
    return matches


def build_selection_context(db: Session, state: dict[str, Any]) -> dict[str, Any] | None:
    """Return None for a cleared primary selection; never guess ambiguous horses."""
    selected_person_id = state.get("selected_person_id")
    selected_horse_id = state.get("selected_horse_id")
    if not selected_person_id and not selected_horse_id:
        return None
    race = db.query(Race).filter(Race.id == state.get("selected_race_id")).first() if state.get("selected_race_id") else None
    try:
        on_date = race.date if race else date.fromisoformat(str(state.get("race_date")))
    except (TypeError, ValueError):
        on_date = local_today()
    person = db.query(Person).filter(Person.id == selected_person_id).first() if selected_person_id else None
    entries = list(race.entries) if race else []
    entry = next((item for item in entries if item.horse_id == selected_horse_id), None) if selected_horse_id else None
    candidates = [] if entry else _entries_for_person(entries, selected_person_id, on_date) if selected_person_id else []
    if not entry and len({item.horse_id for item in candidates}) == 1:
        entry = candidates[0]

    horse_payload = None
    if entry and entry.horse:
        horse = entry.horse
        trainers = [item for item in [_person(entry.trainer)] if item]
        trainers.extend(item for item in (_person(db.query(Person).filter(Person.id == person_id).first()) for person_id in _ids(entry.additional_trainer_ids)) if item and item not in trainers)
        associates = [_person(link.person) for link in horse.people if is_active_on_date(link.start_date, link.end_date, on_date) and link.person_id not in {entry.jockey_id, *(item["id"] for item in trainers)}]
        horse_payload = {
            "id": horse.id, "number": entry.horse_number, "name": horse.name,
            "silk_image": entry.silk_image_url, "silk_description": entry.silk_description,
            "stable": horse.stable.name if horse.stable else None,
        }
    else:
        trainers, associates = [], []

    return {
        "revision": state.get("revision"), "region": state.get("region"),
        "race": {"id": race.id, "number": race.race_number, "track": race.track, "date": race.date.isoformat(), "scheduled_time": race.start_time} if race else None,
        "horse": horse_payload,
        "jockey": _person(entry.jockey) if entry else None,
        "trainers": trainers,
        "associates": [item for item in associates if item],
        "candidate_horse_ids": sorted({item.horse_id for item in candidates}) if not entry else [],
        "selected_entity": {"type": state.get("selected_entity_type") or "person", **(_person(person) or {"id": selected_horse_id, "name": horse_payload["name"] if horse_payload else None})},
    }
