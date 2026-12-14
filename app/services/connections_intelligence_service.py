"""Deterministic, read-only relationship intelligence from source records.

Presence is positive evidence; missing Frame Pull observations are neutral, not
proof of absence. Tier 3 patterns may add context to an edge but never create
new attendance events or recursively increase another pattern's score.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from math import log2

from sqlalchemy.orm import Session

from models import FramePullImport, Horse, HorsePerson, ManualAttendee, Person, PersonStable, Race, RaceCourse, RaceEntry, Stable, TrackAlias
from services.region_service import normalize_region
from services.time_service import is_active_on_date, local_today


RECENT_DAYS = 365
SHIFT_RECENT_DAYS = RECENT_DAYS // 2  # Compare 0–182 with 183–365 days, not with unbounded history.
MIN_ASSOCIATION_DAYS = 3
MIN_ASSOCIATION_STRENGTH = 25
MIN_COVERAGE_DAYS = 4
MIN_PRIMARY_DAYS = 6
MIN_ALTERNATE_DAYS = 3
MIN_TRAINER_HORSES = 3
MAX_NODES = 60
MAX_EDGES = 120


def _ids(raw: str | None) -> set[int]:
    """Read the application's comma-separated trainer IDs (JSON array is legacy-compatible)."""
    cleaned = (raw or "").strip()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    result = set()
    for value in cleaned.split(","):
        try:
            numeric = int(value.strip())
        except (ValueError, TypeError):
            pass
        else:
            if numeric > 0:
                result.add(numeric)
    return result


def _track_map(courses: list[RaceCourse], aliases: list[TrackAlias]) -> tuple[dict[str, str], dict[str, set[str]]]:
    """Map only explicit course names/codes and configured aliases; conflicting keys stay unmapped."""
    candidates = defaultdict(set)
    course_regions = defaultdict(set)
    for course in courses:
        canonical = " ".join((course.name or "").split()).casefold()
        if not canonical:
            continue
        for value in (course.name, course.loveracing_name, course.short_code):
            key = " ".join((value or "").split()).casefold()
            if key:
                candidates[key].add(canonical)
        region = normalize_region(course.source_region)
        if region:
            course_regions[canonical].add(region)
    course_map = {key: next(iter(values)) for key, values in candidates.items() if len(values) == 1}
    for alias in aliases:
        key = " ".join((alias.alias or "").split()).casefold()
        target = " ".join((alias.canonical_track or "").split()).casefold()
        if key and target:
            candidates[key].add(course_map.get(target, target))
    return ({key: next(iter(values)) for key, values in candidates.items() if len(values) == 1}, course_regions)


def _strength(days: int, share: float, specificity: float = 1.0) -> int:
    """Sample-size weighted evidence strength, not a probability."""
    return round(min(95, 100 * (days / (days + 5)) * (0.35 + 0.65 * share) * specificity))


def _node(kind: str, row) -> dict:
    return {"id": f"{kind}:{row.id}", "type": kind, "entity_id": row.id, "label": row.name}


def build_intelligence_graph(db: Session, entity_type: str | None = None, entity_id: int | None = None,
                             minimum_strength: int = 0, as_of: date | None = None) -> dict:
    """Bulk-load source rows; never mutate the session or canonical records."""
    as_of = as_of or local_today()
    people = {row.id: row for row in db.query(Person).filter(Person.deleted_at.is_(None)).all()}
    horses = {row.id: row for row in db.query(Horse).all()}
    stables = {row.id: row for row in db.query(Stable).all()}
    races = {row.id: row for row in db.query(Race).filter(Race.date <= as_of).all()}
    entries = [row for row in db.query(RaceEntry).all() if row.race_id in races and row.horse_id in horses]
    imports = db.query(FramePullImport).all()
    attendance = db.query(ManualAttendee).all()
    horse_links = db.query(HorsePerson).all()
    person_stables = db.query(PersonStable).all()
    track_names, course_regions = _track_map(db.query(RaceCourse).all(), db.query(TrackAlias).all())

    def track_key(value: str | None) -> str:
        cleaned = " ".join((value or "").split()).casefold()
        return track_names.get(cleaned, cleaned)

    nodes = {node["id"]: node for kind, rows in (("person", people), ("horse", horses), ("stable", stables)) for row in rows.values() for node in [_node(kind, row)]}
    edges = []
    horse_days = defaultdict(set)  # horse -> {(track, date)}
    horse_event_sources = defaultdict(set)
    stable_days = defaultdict(lambda: defaultdict(set))  # stable -> event -> horse IDs
    event_regions = defaultdict(set)  # conflicting or unknown regions must not yield a specialisation
    trainer_horses = defaultdict(lambda: defaultdict(set))
    trainer_entries = defaultdict(lambda: defaultdict(set))
    jockey_entries = defaultdict(lambda: defaultdict(set))
    latest_trainers = defaultdict(lambda: (None, set()))
    for row in entries:
        race = races[row.race_id]
        event = (track_key(race.track), race.date)
        horse_days[row.horse_id].add(event)
        horse_event_sources[(row.horse_id, event)].add(f"race_entry:{row.id}")
        stable_id = horses[row.horse_id].stable_id
        # Horse.stable is current, not a dated timeline: never project it onto old races.
        if stable_id in stables and race.date >= as_of - timedelta(days=RECENT_DAYS):
            stable_days[stable_id][event].add(row.horse_id)
            for region in (normalize_region(race.source_region), *course_regions.get(event[0], set())):
                if region:
                    event_regions[event].add(region)
        trainer_ids = ({row.trainer_id} if row.trainer_id else set()) | _ids(row.additional_trainer_ids)
        if row.jockey_id in people:
            jockey_entries[row.jockey_id][row.horse_id].add((row.race_id, row.id))
        for person_id in trainer_ids & people.keys():
            trainer_entries[person_id][row.horse_id].add((row.race_id, row.id))
            if stable_id in stables and race.date >= as_of - timedelta(days=RECENT_DAYS):
                trainer_horses[person_id][stable_id].add(row.horse_id)
        prior_date, prior_ids = latest_trainers[row.horse_id]
        if prior_date is None or race.date > prior_date:
            latest_trainers[row.horse_id] = (race.date, trainer_ids)
        elif race.date == prior_date:
            prior_ids.update(trainer_ids)

    presence = defaultdict(set)  # person -> track-day; repeated imports count once
    presence_sources = defaultdict(set)
    for row in imports:
        try:
            day = date.fromisoformat((row.race_day or "")[:10])
        except ValueError:
            continue
        if row.person_id in people and row.track and day <= as_of:
            event = (track_key(row.track), day)
            presence[row.person_id].add(event)
            presence_sources[(row.person_id, event)].add(f"frame_pull:{row.id}")
    for row in attendance:
        if row.person_id in people and row.date <= as_of:
            event = (track_key(row.track), row.date)
            presence[row.person_id].add(event)
            presence_sources[(row.person_id, event)].add(f"manual_attendance:{row.id}")

    def add(kind, source, target, strength, evidence, tier=3):
        if source in nodes and target in nodes and strength >= minimum_strength:
            edges.append({"id": f"{kind}:{source}:{target}", "edge_type": kind, "source": source, "target": target,
                          "strength": strength, "evidence_tier": tier, "evidence": evidence})

    for link in horse_links:
        if link.person_id in people and link.horse_id in horses and is_active_on_date(link.start_date, link.end_date, as_of):
            add("canonical_horse_person", f"person:{link.person_id}", f"horse:{link.horse_id}", 100,
                {"role": link.role, "source_ids": [f"horse_person:{link.id}"], "provenance": [{"tier": 1, "source": "HorsePerson", "id": link.id}]}, 1)
    for link in person_stables:
        if link.person_id in people and link.stable_id in stables and is_active_on_date(link.start_date, link.end_date, as_of):
            add("canonical_person_stable", f"person:{link.person_id}", f"stable:{link.stable_id}", 100,
                {"source_ids": [f"person_stable:{link.id}"], "provenance": [{"tier": 1, "source": "PersonStable", "id": link.id}]}, 1)
    for horse in horses.values():
        if horse.stable_id in stables:
            add("canonical_horse_stable", f"horse:{horse.id}", f"stable:{horse.stable_id}", 100,
                {"source_ids": [f"horse:{horse.id}"], "provenance": [{"tier": 1, "source": "Horse.stable", "id": horse.id}]}, 1)
    for relationship, by_person in (("trainer_structure", trainer_entries), ("jockey_structure", jockey_entries)):
        for person_id, by_horse in by_person.items():
            for horse_id, rows in by_horse.items():
                add(relationship, f"person:{person_id}", f"horse:{horse_id}", min(90, 35 + 8 * len(rows)),
                    {"race_entry_count": len(rows), "physical_presence": False,
                     "source_ids": sorted(f"race_entry:{entry_id}" for _, entry_id in rows),
                     "provenance": [{"tier": 1, "source": "RaceEntry", "count": len(rows)}]}, 1)

    for person_id, events in presence.items():
        for horse_id, raced in horse_days.items():
            common = events & raced
            if common:
                # Meeting size discounts specificity, but never creates attendance.
                weights = [1 / log2(2 + sum(event in days for days in horse_days.values())) for event in common]
                recent = [event for event in common if event[1] >= as_of - timedelta(days=RECENT_DAYS)]
                score = _strength(len(recent), len(common) / max(1, len(raced)), min(1, sum(weights) / max(1, len(common)) * 2))
                if len(recent) >= MIN_ASSOCIATION_DAYS and score >= MIN_ASSOCIATION_STRENGTH:
                    add("likely_horse_associate", f"person:{person_id}", f"horse:{horse_id}", score,
                        {"overlap_days": len(common), "recent_overlap_days": len(recent), "horse_race_days": len(raced),
                         "horse_coverage_ratio": round(len(common) / len(raced), 3), "person_observation_specificity": round(len(common) / len(events), 3),
                         "latest_overlap": max(day for _, day in common).isoformat(),
                         "track_days": sorted(f"{track}:{day.isoformat()}" for track, day in common),
                         "source_ids": sorted({src for event in common for src in (presence_sources[(person_id, event)] | horse_event_sources[(horse_id, event)])}),
                         "provenance": [{"tier": 2, "source": "track_day_overlap", "count": len(common)}],
                         "secondary_support": [{"tier": 4, "source": "canonical_horse_stable", "stable_id": horses[horse_id].stable_id}] if horses[horse_id].stable_id else []})

    stable_coverage = defaultdict(dict)
    for stable_id, events in stable_days.items():
        for person_id, observed in presence.items():
            covered = observed & events.keys()
            if not covered:
                continue
            stable_coverage[stable_id][person_id] = covered
            recent = [event for event in covered if event[1] >= as_of - timedelta(days=RECENT_DAYS)]
            if len(recent) >= MIN_COVERAGE_DAYS:
                add("observed_stable_coverage", f"person:{person_id}", f"stable:{stable_id}",
                    _strength(len(recent), len(covered) / len(events)),
                    {"distinct_track_days": len(covered), "recent_track_days": len(recent), "stable_track_days": len(events),
                     "horses": sorted({horse for event in covered for horse in events[event]}),
                     "tracks": dict(sorted((track, sum(day_track == track for day_track, _ in covered)) for track in {track for track, _ in covered})),
                     "horse_stable_temporal_policy": "Current Horse.stable projected only within recent analysis window; no dated HorseStable timeline exists.",
                     "latest": max(day for _, day in covered).isoformat(),
                     "source_ids": sorted({src for event in covered for src in (presence_sources[(person_id, event)] | {source for horse_id in events[event] for source in horse_event_sources[(horse_id, event)]})}),
                     "provenance": [{"tier": 2, "source": "stable_track_day_overlap", "count": len(covered)}]})

    for person_id, by_stable in trainer_horses.items():
        all_horses = set().union(*by_stable.values())
        for stable_id, linked in by_stable.items():
            if len(linked) >= MIN_TRAINER_HORSES:
                count = sum(len(trainer_entries[person_id][horse]) for horse in linked)
                add("trainer_structure", f"person:{person_id}", f"stable:{stable_id}", _strength(len(linked), len(linked) / max(1, len(all_horses))),
                    {"trainer_horses": len(linked), "all_known_stable_trainer_horses": len(all_horses), "race_entries": count,
                     "physical_presence": False, "source_ids": sorted(f"horse:{horse}" for horse in linked),
                     "provenance": [{"tier": 1, "source": "RaceEntry.trainer", "count": count}, {"tier": 1, "source": "Horse.stable", "count": len(linked)}]}, 1)

    for horse_id, (latest_day, trainer_ids) in latest_trainers.items():
        if not latest_day:
            continue
        candidate_stables = set()
        for person_id in trainer_ids:
            by_stable = trainer_horses.get(person_id, {})
            total = len(set().union(*by_stable.values())) if by_stable else 0
            strong = [sid for sid, linked in by_stable.items() if len(linked) >= MIN_TRAINER_HORSES and len(linked) / max(1, total) >= .75]
            candidate_stables.update(strong)
        if len(candidate_stables) == 1:
            stable_id = next(iter(candidate_stables))
            kind = "possible_stale_stable" if horses[horse_id].stable_id and horses[horse_id].stable_id != stable_id else "likely_horse_stable"
            if not horses[horse_id].stable_id or kind == "possible_stale_stable":
                add(kind, f"horse:{horse_id}", f"stable:{stable_id}", 65,
                    {"latest_trainer_date": latest_day.isoformat(), "trainer_ids": sorted(trainer_ids),
                     "canonical_stable_id": horses[horse_id].stable_id,
                     "provenance": [{"tier": 1, "source": "latest_RaceEntry.trainers", "date": latest_day.isoformat()},
                                    {"tier": 4, "source": "trainer_stable_affinity", "note": "context only, not another observation"}]})

    patterns = []
    for stable_id, event_horses in stable_days.items():
        covered = stable_coverage[stable_id]
        ranked = sorted(covered, key=lambda person_id: (-len(covered[person_id]), person_id))
        for index, person_id in enumerate(ranked):
            days = covered[person_id]
            classification = "insufficient_evidence"
            if len(days) >= MIN_PRIMARY_DAYS and len(days) / len(event_horses) >= .5:
                classification = "likely_primary" if index == 0 and (len(ranked) == 1 or len(days) >= 1.4 * len(covered[ranked[1]])) else "shared_coverage"
            elif len(days) >= MIN_COVERAGE_DAYS:
                classification = "likely_secondary"
            patterns.append({"type": "coverage", "stable_id": stable_id, "person_id": person_id, "classification": classification,
                             "observed_track_days": len(days), "stable_track_days": len(event_horses), "tracks": sorted({track for track, _ in days})})
            track_counts = {track: sum(event_track == track for event_track, _ in days) for track in {track for track, _ in days}}
            if len(days) >= MIN_COVERAGE_DAYS and track_counts:
                dominant = max(track_counts, key=lambda track: (track_counts[track], track))
                if track_counts[dominant] / len(days) >= .7:
                    patterns.append({"type": "track_specialisation", "stable_id": stable_id, "person_id": person_id,
                                     "track": dominant, "track_days": track_counts[dominant], "observed_track_days": len(days),
                                     "provenance": [{"tier": 2, "source": "observed_stable_track_days"}]})
            region_counts = defaultdict(int)
            for event in days:
                if len(event_regions[event]) == 1:
                    region_counts[next(iter(event_regions[event]))] += 1
            if sum(region_counts.values()) >= MIN_COVERAGE_DAYS:
                dominant_region = max(region_counts, key=lambda region: (region_counts[region], region))
                if region_counts[dominant_region] / len(days) >= .7:
                    patterns.append({"type": "region_specialisation", "stable_id": stable_id, "person_id": person_id,
                                     "region": dominant_region, "region_days": region_counts[dominant_region],
                                     "known_region_days": sum(region_counts.values()), "observed_track_days": len(days),
                                     "provenance": [{"tier": 2, "source": "Race.source_region_or_RaceCourse.source_region"}]})
        cutoff = as_of - timedelta(days=SHIFT_RECENT_DAYS)
        historical_events = {event for event in event_horses if event[1] < cutoff}
        recent_events = set(event_horses) - historical_events
        if len(historical_events) >= MIN_PRIMARY_DAYS and len(recent_events) >= MIN_PRIMARY_DAYS and len(ranked) >= 2:
            old_counts = {person_id: len(covered[person_id] & historical_events) for person_id in ranked}
            new_counts = {person_id: len(covered[person_id] & recent_events) for person_id in ranked}
            former = max(ranked, key=lambda person_id: (old_counts[person_id], -person_id))
            current = max(ranked, key=lambda person_id: (new_counts[person_id], -person_id))
            if (former != current and old_counts[former] >= MIN_PRIMARY_DAYS and new_counts[current] >= MIN_PRIMARY_DAYS
                    and old_counts[former] >= 1.4 * max(1, old_counts[current])
                    and new_counts[current] >= 1.4 * max(1, new_counts[former])):
                patterns.append({"type": "coverage_shift", "stable_id": stable_id, "people": [former, current], "former_person_id": former,
                                 "recent_person_id": current, "historical_days": old_counts[former], "recent_days": new_counts[current],
                                 "provenance": [{"tier": 3, "source": "nonoverlapping_observed_track_day_windows"}]})
        by_day = defaultdict(dict)
        for event, horse_ids in event_horses.items():
            by_day[event[1]][event[0]] = sorted(horse_ids)
        for day, tracks in by_day.items():
            if len(tracks) < 2:
                continue
            observed = {track: sorted(person_id for person_id, events in covered.items() if (track, day) in events) for track in tracks}
            if len({person_id for ids in observed.values() for person_id in ids}) >= 2:
                patterns.append({"type": "concurrent_split", "stable_id": stable_id, "date": day.isoformat(), "tracks": tracks, "observed_people": observed,
                                 "provenance": [{"tier": 2, "source": "distinct_track_day_overlap"}]})
        for i, left in enumerate(ranked):
            for right in ranked[i + 1:]:
                left_days = {day for _, day in covered[left]}
                right_days = {day for _, day in covered[right]}
                only_left, only_right, both = len(left_days - right_days), len(right_days - left_days), len(left_days & right_days)
                if min(only_left, only_right) >= MIN_ALTERNATE_DAYS and both <= min(only_left, only_right) // 3:
                    patterns.append({"type": "alternate_coverage", "stable_id": stable_id, "people": [left, right],
                                     "a_only_days": only_left, "b_only_days": only_right, "both_days": both,
                                     "combined_days": len(left_days | right_days), "provenance": [{"tier": 3, "source": "observed_coverage_sets"}]})
                    add("alternate_coverage", f"person:{left}", f"person:{right}", _strength(min(only_left, only_right), (only_left + only_right) / max(1, len(left_days | right_days))),
                        {"stable_id": stable_id, "a_only_days": only_left, "b_only_days": only_right, "both_days": both,
                         "provenance": [{"tier": 3, "source": "observed_coverage_sets"}]})

    split_pairs = defaultdict(set)
    for pattern in patterns:
        if pattern["type"] != "concurrent_split":
            continue
        observed = pattern["observed_people"]
        tracks = sorted(observed)
        for i, left_track in enumerate(tracks):
            for right_track in tracks[i + 1:]:
                for left_person in observed[left_track]:
                    for right_person in observed[right_track]:
                        if left_person != right_person:
                            pair = tuple(sorted((left_person, right_person)))
                            split_pairs[(pattern["stable_id"], pair)].add(pattern["date"])
    for (stable_id, (left, right)), dates in split_pairs.items():
        if len(dates) >= 2:
            patterns.append({"type": "coverage_team", "stable_id": stable_id, "people": [left, right],
                             "split_days": len(dates), "dates": sorted(dates),
                             "provenance": [{"tier": 3, "source": "concurrent_split_events", "count": len(dates)}]})
            add("coverage_team", f"person:{left}", f"person:{right}", _strength(len(dates), .7),
                {"stable_id": stable_id, "split_days": len(dates), "dates": sorted(dates),
                 "provenance": [{"tier": 3, "source": "concurrent_split_events", "count": len(dates)}]})

    edges.sort(key=lambda item: (-item["strength"], item["id"]))
    focus_key = f"{entity_type}:{entity_id}" if entity_type and entity_id else None
    if focus_key:
        # Select direct relationships first; a large secondary neighborhood must not crowd them out.
        direct = [edge for edge in edges if focus_key in (edge["source"], edge["target"])]
        direct_keys = [edge["target"] if edge["source"] == focus_key else edge["source"] for edge in direct]
        ordered_keys = ([focus_key] if focus_key in nodes else []) + list(dict.fromkeys(key for key in direct_keys if key in nodes and key != focus_key))
    else:
        edges = edges[:MAX_EDGES]
        used = {endpoint for edge in edges for endpoint in (edge["source"], edge["target"])}
        ordered_keys = [key for key in sorted(used) if key in nodes]
    selected_nodes = [nodes[key] for key in ordered_keys[:MAX_NODES]]
    selected_ids = {node["id"] for node in selected_nodes}
    if focus_key:
        secondary = [edge for edge in edges if focus_key not in (edge["source"], edge["target"])]
        edges = direct + secondary
    edges = [edge for edge in edges if edge["source"] in selected_ids and edge["target"] in selected_ids][:MAX_EDGES]
    if entity_type and entity_id:
        focus_stable = horses[entity_id].stable_id if entity_type == "horse" and entity_id in horses else None
        patterns = [item for item in patterns if (entity_type == "stable" and item.get("stable_id") == entity_id)
                    or (entity_type == "person" and (item.get("person_id") == entity_id or entity_id in item.get("people", [])
                                                     or any(entity_id in ids for ids in item.get("observed_people", {}).values())))
                    or (focus_stable is not None and item.get("stable_id") == focus_stable)]
    return {"nodes": selected_nodes, "edges": edges, "patterns": sorted(patterns, key=str)[:100],
            "model": {"as_of": as_of.isoformat(), "recent_days": RECENT_DAYS, "shift_recent_days": SHIFT_RECENT_DAYS,
                      "horse_stable_temporal_policy": "Current Horse.stable is projected only across recent race days because no historical HorseStable timeline exists.",
                      "minimum_association_days": MIN_ASSOCIATION_DAYS,
                      "minimum_association_strength": MIN_ASSOCIATION_STRENGTH,
                      "minimum_coverage_days": MIN_COVERAGE_DAYS, "absence_policy": "No observation is neutral; only positive presence counts.",
                      "strength_is_probability": False, "derived_writes": False}}
