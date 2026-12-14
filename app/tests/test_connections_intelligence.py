import os
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from fastapi import FastAPI
from fastapi.testclient import TestClient
from unittest.mock import patch

os.environ.setdefault("DATABASE_URL", "sqlite://")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from database import Base
from models import FramePullImport, Horse, HorsePerson, Person, PersonStable, Race, RaceCourse, RaceEntry, Stable, TrackAlias
from services.connections_intelligence_service import RECENT_DAYS, _ids, build_intelligence_graph
from routers import connections


class IntelligenceGraphTest(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
        self.engine = engine
        Base.metadata.create_all(engine)
        self.db = sessionmaker(bind=engine)()
        self.day = date(2026, 12, 10)
        self.stable = Stable(name="Marsh Racing")
        self.other = Stable(name="Other Racing")
        self.a, self.b, self.trainer, self.one_off = [Person(name=name) for name in ("Ash", "Blair", "Trainer", "One-off")]
        self.horses = [Horse(name=f"Horse {i}", stable=self.stable) for i in range(4)]
        self.stray = Horse(name="Stray", stable=self.other)
        self.db.add_all([self.stable, self.other, self.a, self.b, self.trainer, self.one_off, *self.horses, self.stray])
        self.db.flush()
        for i in range(10):
            day = self.day - timedelta(days=9-i)
            race = Race(track="Te Rapa", date=day, race_number=1, source_region="Northern")
            self.db.add(race)
            self.db.flush()
            self.db.add(RaceEntry(race_id=race.id, horse_id=self.horses[0].id, trainer_id=self.trainer.id))
            if i < 6:
                self.observe(self.a, "Te Rapa", day, i * 10 + 1)
            if i >= 4:
                self.observe(self.b, "Te Rapa", day, i * 10 + 2)
            if i < 2:
                southern = Race(track="Riccarton", date=day, race_number=1, source_region="Southern")
                self.db.add(southern)
                self.db.flush()
                self.db.add(RaceEntry(race_id=southern.id, horse_id=self.horses[1].id, trainer_id=self.trainer.id))
                self.observe(self.b, "Riccarton", day, i * 10 + 3)
        for i, horse in enumerate([*self.horses[2:], self.stray]):
            race = Race(track="Ellerslie", date=self.day - timedelta(days=i), race_number=2, source_region="Northern")
            self.db.add(race)
            self.db.flush()
            self.db.add(RaceEntry(race_id=race.id, horse_id=horse.id, trainer_id=self.trainer.id))
        self.observe(self.one_off, "Te Rapa", self.day, 999)
        self.db.commit()

    def observe(self, person, track, day, source_id):
        self.db.add(FramePullImport(person_id=person.id, source_kind="group", source_id=source_id, track=track, race_day=day.isoformat()))

    def tearDown(self):
        self.db.close()

    def test_repeated_distinct_days_strengthen_without_canonical_writes(self):
        before = (self.db.query(HorsePerson).count(), self.db.query(PersonStable).count(), self.horses[0].stable_id)
        graph = build_intelligence_graph(self.db, as_of=self.day)
        edges = {(edge["edge_type"], edge["source"], edge["target"]): edge for edge in graph["edges"]}
        key = ("likely_horse_associate", f"person:{self.a.id}", f"horse:{self.horses[0].id}")
        self.assertEqual(edges[key]["evidence"]["overlap_days"], 6)
        self.assertEqual(edges[key]["evidence_tier"], 3)
        self.assertNotIn(("likely_horse_associate", f"person:{self.one_off.id}", f"horse:{self.horses[0].id}"), edges)
        self.assertIn(("trainer_structure", f"person:{self.trainer.id}", f"stable:{self.stable.id}"), edges)
        self.assertFalse(edges[("trainer_structure", f"person:{self.trainer.id}", f"stable:{self.stable.id}")]["evidence"]["physical_presence"])
        self.assertEqual(before, (self.db.query(HorsePerson).count(), self.db.query(PersonStable).count(), self.horses[0].stable_id))
        self.assertEqual(graph, build_intelligence_graph(self.db, as_of=self.day))

    def test_duplicate_portraits_are_one_presence_event_and_split_is_detected(self):
        self.observe(self.a, "Te Rapa", self.day - timedelta(days=9), 1000)
        self.db.commit()
        graph = build_intelligence_graph(self.db, as_of=self.day)
        edge = next(edge for edge in graph["edges"] if edge["edge_type"] == "likely_horse_associate" and edge["source"] == f"person:{self.a.id}" and edge["target"] == f"horse:{self.horses[0].id}")
        self.assertEqual(edge["evidence"]["overlap_days"], 6)
        splits = [item for item in graph["patterns"] if item["type"] == "concurrent_split"]
        self.assertGreaterEqual(len(splits), 2)
        self.assertTrue(any(item["type"] == "coverage_team" and item["split_days"] >= 2 for item in graph["patterns"]))

    def test_old_presence_stays_source_history_but_does_not_make_recent_association(self):
        graph = build_intelligence_graph(self.db, as_of=self.day + timedelta(days=RECENT_DAYS + 20))
        self.assertFalse(any(edge["edge_type"] == "likely_horse_associate" for edge in graph["edges"]))

    def test_likely_stable_for_unassigned_horse_uses_latest_trainer_without_writing(self):
        unknown = Horse(name="Unknown stable")
        race = Race(track="Te Rapa", date=self.day, race_number=3, source_region="Northern")
        self.db.add_all([unknown, race])
        self.db.flush()
        self.db.add(RaceEntry(race_id=race.id, horse_id=unknown.id, trainer_id=self.trainer.id))
        self.db.commit()
        graph = build_intelligence_graph(self.db, "horse", unknown.id, as_of=self.day)
        self.assertTrue(any(edge["edge_type"] == "likely_horse_stable" and edge["target"] == f"stable:{self.stable.id}" for edge in graph["edges"]))
        self.assertIsNone(unknown.stable_id)

    def test_small_sample_does_not_force_primary_or_specialisation(self):
        little = Stable(name="Little Stable")
        horse = Horse(name="Little Horse", stable=little)
        race = Race(track="Wanganui", date=self.day, race_number=6, source_region="Central")
        self.db.add_all([little, horse, race])
        self.db.flush()
        self.db.add(RaceEntry(race_id=race.id, horse_id=horse.id))
        self.observe(self.a, "Wanganui", self.day, 2001)
        self.db.commit()
        patterns = [item for item in build_intelligence_graph(self.db, as_of=self.day)["patterns"] if item.get("stable_id") == little.id]
        self.assertTrue(any(item["classification"] == "insufficient_evidence" for item in patterns if item["type"] == "coverage"))
        self.assertFalse(any(item["type"] == "track_specialisation" for item in patterns))

    def test_alternating_coverage_needs_independent_days_not_joint_presence(self):
        stable = Stable(name="Alternating Stable")
        horse = Horse(name="Alternating Horse", stable=stable)
        self.db.add_all([stable, horse])
        self.db.flush()
        for i in range(8):
            day = self.day - timedelta(days=20 + i)
            race = Race(track="Awapuni", date=day, race_number=8, source_region="Central")
            self.db.add(race)
            self.db.flush()
            self.db.add(RaceEntry(race_id=race.id, horse_id=horse.id))
            self.observe(self.a if i < 4 else self.b, "Awapuni", day, 3000 + i)
        self.db.commit()
        patterns = build_intelligence_graph(self.db, as_of=self.day)["patterns"]
        self.assertTrue(any(item["type"] == "alternate_coverage" and item["stable_id"] == stable.id for item in patterns))
        for i in range(4):
            self.observe(self.b, "Awapuni", self.day - timedelta(days=20+i), 3100+i)
        self.db.commit()
        patterns = build_intelligence_graph(self.db, as_of=self.day)["patterns"]
        self.assertFalse(any(item["type"] == "alternate_coverage" and item["stable_id"] == stable.id for item in patterns))

    def test_one_conflicting_horse_does_not_erase_trainer_stable_affinity(self):
        graph = build_intelligence_graph(self.db, as_of=self.day)
        edge = next(item for item in graph["edges"] if item["edge_type"] == "trainer_structure" and item["source"] == f"person:{self.trainer.id}" and item["target"] == f"stable:{self.stable.id}")
        self.assertEqual(edge["evidence"]["trainer_horses"], 4)
        self.assertFalse(edge["evidence"]["physical_presence"])

    def test_graph_uses_bounded_bulk_queries(self):
        queries = []
        def record(_connection, _cursor, statement, _parameters, _context, _many):
            if statement.lstrip().upper().startswith("SELECT"):
                queries.append(statement)
        event.listen(self.engine, "before_cursor_execute", record)
        try:
            build_intelligence_graph(self.db, as_of=self.day)
        finally:
            event.remove(self.engine, "before_cursor_execute", record)
        self.assertLessEqual(len(queries), 12)

    def test_primary_secondary_and_track_patterns_need_repeated_presence(self):
        stable = Stable(name="Coverage Stable")
        horse = Horse(name="Coverage Horse", stable=stable)
        self.db.add_all([stable, horse])
        self.db.flush()
        for i in range(10):
            day = self.day - timedelta(days=40 + i)
            race = Race(track="Cambridge" if i < 8 else "Te Rapa", date=day, race_number=7, source_region="Northern")
            self.db.add(race)
            self.db.flush()
            self.db.add(RaceEntry(race_id=race.id, horse_id=horse.id))
            if i < 8:
                self.observe(self.a, race.track, day, 4000 + i)
            if i >= 6:
                self.observe(self.b, race.track, day, 4100 + i)
        self.db.commit()
        patterns = [item for item in build_intelligence_graph(self.db, as_of=self.day)["patterns"] if item.get("stable_id") == stable.id]
        coverage = {item["person_id"]: item["classification"] for item in patterns if item["type"] == "coverage"}
        self.assertEqual(coverage[self.a.id], "likely_primary")
        self.assertEqual(coverage[self.b.id], "likely_secondary")
        self.assertTrue(any(item["type"] == "track_specialisation" and item["person_id"] == self.a.id for item in patterns))

    def test_canonical_stable_conflict_is_reported_not_changed(self):
        for i in range(2):
            supporting = Horse(name=f"Supporting {i}", stable=self.stable)
            supporting_race = Race(track="Te Rapa", date=self.day - timedelta(days=i+15), race_number=5, source_region="Northern")
            self.db.add_all([supporting, supporting_race])
            self.db.flush()
            self.db.add(RaceEntry(race_id=supporting_race.id, horse_id=supporting.id, trainer_id=self.trainer.id))
        horse = Horse(name="Potential stale", stable=self.other)
        race = Race(track="Te Rapa", date=self.day, race_number=4, source_region="Northern")
        self.db.add_all([horse, race])
        self.db.flush()
        self.db.add(RaceEntry(race_id=race.id, horse_id=horse.id, trainer_id=self.trainer.id))
        self.db.commit()
        graph = build_intelligence_graph(self.db, "horse", horse.id, as_of=self.day)
        self.assertTrue(any(edge["edge_type"] == "possible_stale_stable" and edge["target"] == f"stable:{self.stable.id}" for edge in graph["edges"]))
        self.assertEqual(horse.stable_id, self.other.id)

    def test_latest_co_trainers_agree_without_historical_trainer_override(self):
        co = Person(name="Co Trainer")
        former = Person(name="Former Trainer")
        horse = Horse(name="Latest cohort horse")
        self.db.add_all([co, former, horse])
        self.db.flush()
        for i in range(3):
            support = Horse(name=f"Co support {i}", stable=self.stable)
            past = Horse(name=f"Former support {i}", stable=self.other)
            race = Race(track="Te Rapa", date=self.day - timedelta(days=i+30), race_number=10, source_region="Northern")
            self.db.add_all([support, past, race])
            self.db.flush()
            self.db.add_all([RaceEntry(race_id=race.id, horse_id=support.id, trainer_id=co.id), RaceEntry(race_id=race.id, horse_id=past.id, trainer_id=former.id)])
        old_race = Race(track="Te Rapa", date=self.day - timedelta(days=20), race_number=11, source_region="Northern")
        latest = Race(track="Te Rapa", date=self.day, race_number=11, source_region="Northern")
        self.db.add_all([old_race, latest])
        self.db.flush()
        self.db.add_all([RaceEntry(race_id=old_race.id, horse_id=horse.id, trainer_id=former.id), RaceEntry(race_id=latest.id, horse_id=horse.id, trainer_id=self.trainer.id, additional_trainer_ids=str(co.id))])
        self.db.commit()
        graph = build_intelligence_graph(self.db, "horse", horse.id, as_of=self.day)
        self.assertTrue(any(edge["edge_type"] == "likely_horse_stable" and edge["target"] == f"stable:{self.stable.id}" for edge in graph["edges"]))
        self.assertIsNone(horse.stable_id)

    def test_comma_separated_additional_trainers_enter_latest_cohort_and_structure(self):
        extra = [Person(name="Additional One"), Person(name="Additional Two")]
        horse = Horse(name="Three trainers")
        race = Race(track="Te Rapa", date=self.day, race_number=23, source_region="Northern")
        self.db.add_all([*extra, horse, race])
        self.db.flush()
        self.db.add(RaceEntry(race_id=race.id, horse_id=horse.id, trainer_id=self.trainer.id,
                              additional_trainer_ids=f"{extra[0].id},{extra[1].id}"))
        self.db.commit()
        graph = build_intelligence_graph(self.db, "horse", horse.id, as_of=self.day)
        structure = {edge["source"] for edge in graph["edges"] if edge["edge_type"] == "trainer_structure" and edge["target"] == f"horse:{horse.id}"}
        self.assertEqual(structure, {f"person:{person.id}" for person in [self.trainer, *extra]})
        stable = next(edge for edge in graph["edges"] if edge["edge_type"] == "likely_horse_stable")
        self.assertEqual(stable["evidence"]["trainer_ids"], sorted([self.trainer.id, *(person.id for person in extra)]))

    def test_malformed_comma_list_deduplicates_and_ignores_invalid_ids(self):
        extra = [Person(name="Additional Three"), Person(name="Additional Four")]
        horse = Horse(name="Messy trainers")
        race = Race(track="Te Rapa", date=self.day, race_number=24, source_region="Northern")
        self.db.add_all([*extra, horse, race])
        self.db.flush()
        self.db.add(RaceEntry(race_id=race.id, horse_id=horse.id, trainer_id=self.trainer.id,
                              additional_trainer_ids=f" {extra[0].id}, {extra[1].id},{extra[0].id},bad,0,-4 "))
        self.db.commit()
        graph = build_intelligence_graph(self.db, "horse", horse.id, as_of=self.day)
        structure = {edge["source"] for edge in graph["edges"] if edge["edge_type"] == "trainer_structure" and edge["target"] == f"horse:{horse.id}"}
        self.assertEqual(structure, {f"person:{person.id}" for person in [self.trainer, *extra]})
        self.assertEqual(next(edge for edge in graph["edges"] if edge["edge_type"] == "likely_horse_stable")["evidence"]["trainer_ids"],
                         sorted([self.trainer.id, *(person.id for person in extra)]))

    def test_trainer_id_parser_accepts_storage_format_and_defensive_json_array(self):
        for raw, expected in ((None, set()), ("", set()), ("12", {12}), ("12,34", {12, 34}),
                              (" 12, 34,12 ", {12, 34}), ("bad,0,-2,12", {12}), ("[12,34]", {12, 34})):
            self.assertEqual(_ids(raw), expected)

    def test_configured_track_alias_joins_one_observed_track_day(self):
        self.db.add_all([RaceCourse(name="Te Rapa", loveracing_name="Te Rapa Racecourse", short_code="TR", source_region="Northern"),
                         TrackAlias(alias="Hamilton Racing", canonical_track="Te Rapa")])
        for i in range(7):
            self.observe(self.one_off, "  HAMILTON RACING  ", self.day - timedelta(days=9-i), 6000+i)
        self.db.commit()
        graph = build_intelligence_graph(self.db, "person", self.one_off.id, as_of=self.day)
        edge = next(edge for edge in graph["edges"] if edge["edge_type"] == "likely_horse_associate" and edge["target"] == f"horse:{self.horses[0].id}")
        self.assertEqual(edge["evidence"]["overlap_days"], 8)
        self.assertTrue(all(item.startswith("te rapa:") for item in edge["evidence"]["track_days"]))

    def test_old_stable_days_cannot_define_current_primary_or_current_stable_coverage(self):
        stable = Stable(name="Recently covered")
        horse = Horse(name="Recent stable horse", stable=stable)
        self.db.add_all([stable, horse])
        self.db.flush()
        for i in range(16):
            day = self.day - timedelta(days=3*365+i)
            race = Race(track="Taupo", date=day, race_number=30, source_region="Northern")
            self.db.add(race)
            self.db.flush()
            self.db.add(RaceEntry(race_id=race.id, horse_id=horse.id))
            self.observe(self.a, "Taupo", day, 7000+i)
        self.db.commit()
        old_only = build_intelligence_graph(self.db, "stable", stable.id, as_of=self.day)
        self.assertFalse(any(edge["edge_type"] == "observed_stable_coverage" for edge in old_only["edges"]))
        self.assertFalse(any(pattern["type"] == "coverage" for pattern in old_only["patterns"]))
        for i in range(8):
            day = self.day - timedelta(days=i)
            race = Race(track="Taupo", date=day, race_number=31, source_region="Northern")
            self.db.add(race)
            self.db.flush()
            self.db.add(RaceEntry(race_id=race.id, horse_id=horse.id))
            self.observe(self.b, "Taupo", day, 7100+i)
        self.db.commit()
        graph = build_intelligence_graph(self.db, "stable", stable.id, as_of=self.day)
        coverage = [item for item in graph["patterns"] if item["type"] == "coverage"]
        self.assertEqual([(item["person_id"], item["classification"], item["stable_track_days"]) for item in coverage],
                         [(self.b.id, "likely_primary", 8)])
        self.assertTrue(any(edge["edge_type"] == "observed_stable_coverage" and edge["source"] == f"person:{self.b.id}" for edge in graph["edges"]))
        self.assertIn("recent", graph["model"]["horse_stable_temporal_policy"])

    def test_region_specialisation_requires_known_repeated_region_evidence(self):
        for name, region in (("Known region", "Northern"), ("Unknown region", None)):
            stable = Stable(name=name)
            horse = Horse(name=f"{name} horse", stable=stable)
            self.db.add_all([stable, horse])
            self.db.flush()
            for i in range(8):
                day = self.day - timedelta(days=40+i)
                race = Race(track=f"{name} Track", date=day, race_number=32,
                            source_region="Central" if name == "Known region" and i == 7 else region)
                self.db.add(race)
                self.db.flush()
                self.db.add(RaceEntry(race_id=race.id, horse_id=horse.id))
                self.observe(self.a, race.track, day, 8000 + (100 if region is None else 0) + i)
            self.db.commit()
            patterns = build_intelligence_graph(self.db, "stable", stable.id, as_of=self.day)["patterns"]
            regions = [item for item in patterns if item["type"] == "region_specialisation"]
            self.assertEqual([item["region"] for item in regions], ["Northern"] if region else [])

    def test_conflicting_race_and_course_regions_do_not_supply_region_evidence(self):
        course = RaceCourse(name="Conflict Track", source_region="Northern")
        stable = Stable(name="Conflicted Region Stable")
        horse = Horse(name="Conflicted Region Horse", stable=stable)
        self.db.add_all([course, stable, horse])
        self.db.flush()
        for i in range(8):
            day = self.day - timedelta(days=50+i)
            race = Race(track=course.name, date=day, race_number=33, source_region="Central")
            self.db.add(race)
            self.db.flush()
            self.db.add(RaceEntry(race_id=race.id, horse_id=horse.id))
            self.observe(self.a, course.name, day, 8500+i)
        self.db.commit()
        patterns = build_intelligence_graph(self.db, "stable", stable.id, as_of=self.day)["patterns"]
        self.assertFalse(any(item["type"] == "region_specialisation" for item in patterns))

    def test_focused_cap_keeps_strong_high_id_over_weak_low_ids(self):
        weak = [Person(name=f"Weak {i:02d}") for i in range(65)]
        strong = Person(name="Strong high ID")
        self.db.add_all([*weak, strong])
        self.db.flush()
        for person in weak:
            for i in range(4):
                self.observe(person, "Te Rapa", self.day - timedelta(days=i), 9000 + person.id*10+i)
        self.db.add(PersonStable(person_id=strong.id, stable_id=self.stable.id))
        self.db.commit()
        graph = build_intelligence_graph(self.db, "stable", self.stable.id, as_of=self.day)
        node_ids = {node["id"] for node in graph["nodes"]}
        self.assertEqual(len(graph["nodes"]), 60)
        self.assertIn(f"stable:{self.stable.id}", node_ids)
        self.assertIn(f"person:{strong.id}", node_ids)
        self.assertTrue(any(f"person:{person.id}" not in node_ids for person in weak))
        self.assertFalse(self.db.dirty)

    def test_coverage_shift_requires_two_sufficient_time_windows(self):
        stable = Stable(name="Changing Stable")
        horse = Horse(name="Changing Horse", stable=stable)
        self.db.add_all([stable, horse])
        self.db.flush()
        for i in range(12):
            day = self.day - timedelta(days=220+i if i < 6 else i-6)
            race = Race(track="Taupo", date=day, race_number=12, source_region="Northern")
            self.db.add(race)
            self.db.flush()
            self.db.add(RaceEntry(race_id=race.id, horse_id=horse.id))
            self.observe(self.a if i < 6 else self.b, "Taupo", day, 5000+i)
        self.db.commit()
        shifts = [item for item in build_intelligence_graph(self.db, as_of=self.day)["patterns"] if item["type"] == "coverage_shift" and item["stable_id"] == stable.id]
        self.assertEqual([(item["former_person_id"], item["recent_person_id"]) for item in shifts], [(self.a.id, self.b.id)])
        focused = build_intelligence_graph(self.db, "person", self.a.id, as_of=self.day)
        self.assertTrue(any(item["type"] == "coverage_shift" and item["stable_id"] == stable.id for item in focused["patterns"]))

    def test_large_focused_neighborhood_keeps_selected_node(self):
        extra = [Person(name=f"Representative {i:02d}") for i in range(65)]
        self.db.add_all(extra)
        self.db.flush()
        self.db.add_all(PersonStable(person_id=person.id, stable_id=self.stable.id) for person in extra)
        self.db.commit()
        graph = build_intelligence_graph(self.db, "stable", self.stable.id, as_of=self.day)
        self.assertIn(f"stable:{self.stable.id}", {node["id"] for node in graph["nodes"]})
        self.assertLessEqual(len(graph["nodes"]), 60)

    def test_canonical_is_distinct_from_inference_and_focus_is_bounded(self):
        self.db.add(HorsePerson(horse_id=self.horses[0].id, person_id=self.a.id, role="Stable Representative"))
        self.db.commit()
        graph = build_intelligence_graph(self.db, "person", self.a.id, as_of=self.day)
        types = {edge["edge_type"] for edge in graph["edges"]}
        self.assertIn("canonical_horse_person", types)
        self.assertIn("likely_horse_associate", types)
        self.assertLessEqual(len(graph["nodes"]), 60)
        self.assertLessEqual(len(graph["edges"]), 120)

    def test_graph_endpoint_requires_edit_or_master_pin(self):
        app = FastAPI()
        app.include_router(connections.router)
        app.dependency_overrides[connections.get_db] = lambda: self.db
        client = TestClient(app)
        with patch("services.auth_service.get_setting_value_safe", return_value=None), patch.dict(os.environ, {}, clear=True):
            path = f"/api/connections/intelligence/graph?entity_type=person&entity_id={self.a.id}"
            self.assertEqual(client.get(path).status_code, 401)
            self.assertEqual(client.get(path, headers={"X-Admin-Pin": "4321"}).status_code, 200)
            self.assertEqual(client.get(path, headers={"X-Admin-Pin": "54321"}).status_code, 200)


if __name__ == "__main__":
    unittest.main()
