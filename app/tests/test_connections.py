import os
import json
import re
import sys
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

os.environ.setdefault("DATABASE_URL", "sqlite://")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from database import Base
from models import Alias, AuditEvent, FramePullImport, Horse, HorsePerson, Image, Person, PersonRole, PersonStable, Race, RaceEntry, RaceMeeting, Role, Stable
from services.connections_service import connections_summary, explore_connections, horse_stable_suggestion, person_stable_suggestion, search_connections, set_horse_associate, set_horse_stable, set_person_stable
from services.people_service import _to_viewer_person


class ConnectionsServiceTest(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine)
        self.db = sessionmaker(bind=engine)()
        self.rep = Person(name="Ash Tomkinson")
        self.trainer = Person(name="Stephen Marsh")
        self.sparse = Person(name="Sparse Person")
        self.db.add_all([self.rep, self.trainer, self.sparse])
        self.db.flush()
        rep_role, trainer_role = Role(name="Stable Representative"), Role(name="Trainer")
        stable, empty_stable = Stable(name="Marsh Racing"), Stable(name="Empty Stable")
        horse = Horse(name="Fast Runner", stable=stable)
        self.db.add_all([rep_role, trainer_role, stable, empty_stable, horse])
        self.db.flush()
        self.db.add_all([
            PersonRole(person_id=self.rep.id, role_id=rep_role.id),
            PersonRole(person_id=self.trainer.id, role_id=trainer_role.id),
            PersonStable(person_id=self.rep.id, stable_id=stable.id),
            HorsePerson(person_id=self.rep.id, horse_id=horse.id, role="Stable Representative"),
            HorsePerson(person_id=self.trainer.id, horse_id=horse.id, role="Mystery liaison"),
            Alias(person_id=self.rep.id, alias="A Tomkinson"),
            Image(person_id=self.rep.id, file_path="ash.jpg"),
            FramePullImport(source_kind="group", source_id=1, person_id=self.rep.id, original_name="Ash Tomkinson", track="Te Rapa", race_day="2026-11-30", acknowledged_at=datetime.utcnow()),
            FramePullImport(source_kind="interview", source_id=2, person_id=self.rep.id, original_name="Ash Tomkinson", acknowledgement_error="offline"),
            FramePullImport(source_kind="interview", source_id=3, person_id=self.rep.id, original_name="Ash Tomkinson"),
        ])
        meeting = RaceMeeting(source_url="https://example.test/meeting", date=date(2026, 11, 30), venue_name="Te Rapa")
        self.db.add(meeting)
        self.db.flush()
        race = Race(meeting_id=meeting.id, track="Te Rapa", race_number=4, date=date(2026, 11, 30))
        self.db.add(race)
        self.db.flush()
        self.db.add(RaceEntry(race_id=race.id, horse_id=horse.id, horse_number=4))
        self.db.commit()
        self.stable, self.horse = stable, horse

    def tearDown(self):
        self.db.close()

    def test_summary_counts_and_quality_gaps_are_deterministic(self):
        report = connections_summary(self.db)
        summary = report["summary"]
        self.assertEqual(summary["people"], 3)
        self.assertEqual(summary["people_with_images"], 1)
        self.assertEqual(summary["frame_pull_acknowledged"], 1)
        self.assertEqual(summary["frame_pull_pending"], 1)
        self.assertEqual(summary["frame_pull_failed"], 1)
        categories = {item["key"]: item for item in report["quality"]}
        self.assertEqual(categories["stable_reps_without_stable"]["count"], 0)
        self.assertEqual(categories["trainers_without_stable"]["items"][0]["name"], "Stephen Marsh")
        self.assertEqual(categories["stables_without_people"]["items"][0]["name"], "Empty Stable")
        self.assertEqual(categories["unusual_horse_roles"]["items"][0]["role"], "Mystery liaison")
        self.assertEqual(categories["frame_pull_attention"]["count"], 2)

    def test_search_and_each_supported_explorer_entity(self):
        person = search_connections(self.db, "Tomkinson")
        self.assertEqual(person[0]["entity_type"], "person")
        self.assertEqual(explore_connections(self.db, "person", self.rep.id)["stables"][0]["name"], "Marsh Racing")
        self.assertEqual(explore_connections(self.db, "stable", self.stable.id)["horses"][0]["name"], "Fast Runner")
        horse = explore_connections(self.db, "horse", self.horse.id)
        self.assertEqual(horse["race_entries"][0]["track"], "Te Rapa")
        self.assertIsNone(explore_connections(self.db, "unknown", 1))

    def test_observed_evidence_suggestions_conflicts_and_writes_are_conservative_and_audited(self):
        # Imported race evidence remains observed evidence until the operator confirms it.
        race = self.db.query(Race).one()
        self.db.add_all([
            RaceEntry(race_id=race.id, horse_id=self.horse.id, trainer_id=self.trainer.id, horse_number=4),
            RaceEntry(race_id=race.id, horse_id=self.horse.id, additional_trainer_ids=str(self.trainer.id), horse_number=4),
        ])
        self.db.add(PersonStable(person_id=self.trainer.id, stable_id=self.stable.id))
        self.db.commit()
        detail = explore_connections(self.db, "horse", self.horse.id)
        self.assertEqual(detail["observed_trainers"][0]["name"], "Stephen Marsh")
        self.assertEqual(detail["observed_trainers"][0]["appearances"], 2)
        self.assertEqual(detail["stable_suggestion"]["stable"]["name"], "Marsh Racing")
        self.assertNotIn("Trainer", [link["role"] for link in detail["people"] if link["id"] == self.trainer.id])

        other_stable = Stable(name="Conflicting Racing")
        other_trainer = Person(name="Conflicting Trainer")
        self.db.add_all([other_stable, other_trainer])
        self.db.flush()
        self.db.add_all([
            PersonStable(person_id=other_trainer.id, stable_id=other_stable.id),
            RaceEntry(race_id=race.id, horse_id=self.horse.id, trainer_id=other_trainer.id, horse_number=4),
        ])
        self.db.commit()
        self.assertIsNone(horse_stable_suggestion(self.db, self.horse))

        second_horse = Horse(name="Second Runner", stable_id=self.stable.id)
        self.db.add(second_horse)
        self.db.flush()
        self.db.add_all([
            HorsePerson(person_id=self.trainer.id, horse_id=self.horse.id, role="Trainer"),
            HorsePerson(person_id=self.trainer.id, horse_id=second_horse.id, role="Trainer"),
        ])
        self.db.commit()
        self.assertEqual(person_stable_suggestion(self.trainer)["stable"]["id"], self.stable.id)

        set_horse_stable(self.db, self.horse.id, None)
        set_person_stable(self.db, self.trainer.id, self.stable.id)
        set_horse_associate(self.db, self.horse.id, self.trainer.id, "Trainer", end=True)
        events = self.db.query(AuditEvent).filter(AuditEvent.action.like("connections_%")).all()
        self.assertGreaterEqual(len(events), 3)
        ended = self.db.query(HorsePerson).filter_by(horse_id=self.horse.id, person_id=self.trainer.id, role="Trainer").first()
        self.assertIsNotNone(ended.end_date)

    def test_multi_role_updates_and_endings_target_only_matching_role(self):
        start = date(2026, 1, 2)
        with patch("services.connections_service.local_today", return_value=date(2026, 12, 12)):
            set_horse_associate(self.db, self.horse.id, self.trainer.id, "Trainer", start_date=start)
            set_horse_associate(self.db, self.horse.id, self.trainer.id, "Stable Representative")
            set_horse_associate(self.db, self.horse.id, self.trainer.id, "trainer")
            links = self.db.query(HorsePerson).filter_by(horse_id=self.horse.id, person_id=self.trainer.id).all()
            trainer = next(link for link in links if link.role == "Trainer")
            representative = next(link for link in links if link.role == "Stable Representative")
            self.assertEqual(trainer.start_date, start)
            self.assertIsNone(representative.end_date)
            set_horse_associate(self.db, self.horse.id, self.trainer.id, "Stable Representative", end=True)
            self.assertEqual(representative.end_date, date(2026, 12, 12))
            self.assertIsNone(trainer.end_date)
            set_horse_associate(self.db, self.horse.id, self.trainer.id, "Trainer", start_date=date(2026, 2, 3))
            self.assertEqual(trainer.start_date, date(2026, 2, 3))

    def test_future_and_past_relationships_are_not_current(self):
        with patch("services.connections_service.local_today", return_value=date(2026, 12, 12)):
            self.db.add(PersonStable(person_id=self.trainer.id, stable_id=self.stable.id, start_date=date(2027, 1, 1)))
            self.db.commit()
            detail = explore_connections(self.db, "person", self.trainer.id)
            self.assertEqual(detail["stables"], [])

    def test_stable_switch_is_immediate_and_historical_viewer_is_correct(self):
        today = date(2026, 12, 12)
        old = PersonStable(person_id=self.trainer.id, stable_id=self.stable.id, start_date=date(2025, 1, 1))
        new_stable = Stable(name="New Racing")
        self.db.add_all([old, new_stable])
        self.db.commit()
        with patch("services.connections_service.local_today", return_value=today):
            after = set_person_stable(self.db, self.trainer.id, new_stable.id)
            self.assertEqual(after["stable_ids"], [new_stable.id])
            self.assertEqual([item["name"] for item in explore_connections(self.db, "person", self.trainer.id)["stables"]], ["New Racing"])
        new = self.db.query(PersonStable).filter_by(person_id=self.trainer.id, stable_id=new_stable.id).one()
        self.assertEqual(old.end_date, date(2026, 12, 11))
        self.assertEqual(new.start_date, today)
        self.assertIsNone(new.end_date)
        self.assertEqual(_to_viewer_person(self.trainer, today).stables, ["New Racing"])
        self.assertEqual(_to_viewer_person(self.trainer, date(2026, 12, 11)).stables, ["Marsh Racing"])
        event = self.db.query(AuditEvent).filter_by(action="connections_set_person_stable").one()
        self.assertEqual(json.loads(event.before_json)["stable_ids"], [self.stable.id])
        self.assertEqual(json.loads(event.after_json), {"stable_ids": [new_stable.id], "effective_date": today.isoformat()})

    def test_brand_new_stable_starts_on_nz_today(self):
        today = date(2026, 12, 12)
        with patch("services.connections_service.local_today", return_value=today):
            after = set_person_stable(self.db, self.trainer.id, self.stable.id)
        assignment = self.db.query(PersonStable).filter_by(person_id=self.trainer.id).one()
        self.assertEqual(after["stable_ids"], [self.stable.id])
        self.assertEqual(assignment.start_date, today)
        self.assertIsNone(assignment.end_date)

    def test_future_target_is_reused_with_existing_end_preserved(self):
        today = date(2026, 12, 12)
        for future_end in (None, date(2027, 12, 31)):
            with self.subTest(future_end=future_end):
                assignment = PersonStable(person_id=self.trainer.id, stable_id=self.stable.id, start_date=date(2027, 1, 1), end_date=future_end)
                self.db.add(assignment)
                self.db.commit()
                with patch("services.connections_service.local_today", return_value=today):
                    self.assertEqual(set_person_stable(self.db, self.trainer.id, self.stable.id)["stable_ids"], [self.stable.id])
                self.assertEqual(self.db.query(PersonStable).filter_by(person_id=self.trainer.id).count(), 1)
                self.assertEqual(assignment.start_date, today)
                self.assertEqual(assignment.end_date, future_end)
                self.db.delete(assignment)
                self.db.commit()

    def test_multiple_future_targets_reject_without_changing_timeline(self):
        rows = [PersonStable(person_id=self.trainer.id, stable_id=self.stable.id, start_date=date(2027, 1, 1), end_date=date(2027, 6, 1)), PersonStable(person_id=self.trainer.id, stable_id=self.stable.id, start_date=date(2027, 7, 1))]
        self.db.add_all(rows)
        self.db.commit()
        with patch("services.connections_service.local_today", return_value=date(2026, 12, 12)):
            with self.assertRaisesRegex(ValueError, "Multiple future assignments"):
                set_person_stable(self.db, self.trainer.id, self.stable.id)
        self.assertEqual([row.start_date for row in rows], [date(2027, 1, 1), date(2027, 7, 1)])

    def test_completed_target_history_remains_when_new_period_starts(self):
        old = PersonStable(person_id=self.trainer.id, stable_id=self.stable.id, start_date=date(2024, 1, 1), end_date=date(2024, 12, 31))
        self.db.add(old)
        self.db.commit()
        with patch("services.connections_service.local_today", return_value=date(2026, 12, 12)):
            set_person_stable(self.db, self.trainer.id, self.stable.id)
        rows = self.db.query(PersonStable).filter_by(person_id=self.trainer.id).order_by(PersonStable.start_date).all()
        self.assertEqual([(row.start_date, row.end_date) for row in rows], [(date(2024, 1, 1), date(2024, 12, 31)), (date(2026, 12, 12), None)])

    def test_existing_target_with_future_end_is_not_duplicated_and_legacy_overlap_closes(self):
        today = date(2026, 12, 12)
        second = Stable(name="Second Stable")
        target = PersonStable(person_id=self.trainer.id, stable_id=self.stable.id, start_date=date(2026, 1, 1), end_date=date(2026, 12, 31))
        self.db.add_all([second, target])
        self.db.flush()
        other = PersonStable(person_id=self.trainer.id, stable_id=second.id, start_date=date(2025, 1, 1))
        self.db.add(other)
        self.db.commit()
        with patch("services.connections_service.local_today", return_value=today):
            after = set_person_stable(self.db, self.trainer.id, self.stable.id)
            self.assertEqual(after["stable_ids"], [self.stable.id])
            set_person_stable(self.db, self.trainer.id, self.stable.id)
        self.assertEqual(self.db.query(PersonStable).filter_by(person_id=self.trainer.id, stable_id=self.stable.id).count(), 1)
        self.assertEqual(target.end_date, date(2026, 12, 31))
        self.assertEqual(other.end_date, date(2026, 12, 11))

    def test_end_now_rejects_same_day_start_and_never_creates_invalid_range(self):
        today = date(2026, 12, 12)
        new = PersonStable(person_id=self.trainer.id, stable_id=self.stable.id, start_date=today)
        self.db.add(new)
        self.db.commit()
        with patch("services.connections_service.local_today", return_value=today):
            with self.assertRaisesRegex(ValueError, "beginning today"):
                set_person_stable(self.db, self.trainer.id, None, end_current=True)
            self.assertIsNone(new.end_date)
            new.start_date = date(2026, 1, 1)
            self.db.commit()
            self.assertEqual(set_person_stable(self.db, self.trainer.id, None, end_current=True)["stable_ids"], [])
        self.assertEqual(new.end_date, date(2026, 12, 11))

    def test_associate_date_writes_allow_history_and_validate_bounds(self):
        with patch("services.connections_service.local_today", return_value=date(2026, 12, 12)):
            set_horse_associate(self.db, self.horse.id, self.trainer.id, "Trainer")
            trainer = self.db.query(HorsePerson).filter_by(horse_id=self.horse.id, person_id=self.trainer.id, role="Trainer").one()
            self.assertIsNone(trainer.start_date)
            set_horse_associate(self.db, self.horse.id, self.trainer.id, "Trainer", start_date=date(2026, 1, 1))
            set_horse_associate(self.db, self.horse.id, self.trainer.id, "Trainer")
            self.assertEqual(trainer.start_date, date(2026, 1, 1))
            set_horse_associate(self.db, self.horse.id, self.trainer.id, "Trainer", end_date=date(2026, 12, 20))
            self.assertEqual(trainer.end_date, date(2026, 12, 20))
            set_horse_associate(self.db, self.horse.id, self.trainer.id, "Jockey", start_date=date(2027, 1, 1))
            set_horse_associate(self.db, self.horse.id, self.trainer.id, "Owner", start_date=date(2025, 1, 1), end_date=date(2025, 12, 31))
            set_horse_associate(self.db, self.horse.id, self.trainer.id, "Associate", end_date=date(2026, 1, 1))
            self.assertEqual(self.db.query(HorsePerson).filter_by(horse_id=self.horse.id, person_id=self.trainer.id, role="Owner").one().end_date, date(2025, 12, 31))
            with self.assertRaises(ValueError):
                set_horse_associate(self.db, self.horse.id, self.trainer.id, "Owner", start_date=date(2026, 2, 1), end_date=date(2026, 1, 1))
            with self.assertRaises(ValueError):
                set_horse_associate(self.db, self.horse.id, self.trainer.id, "Trainer", start_date=date(2026, 12, 21))
            with self.assertRaises(ValueError):
                set_horse_associate(self.db, self.horse.id, self.trainer.id, "Owner", end=True)
            self.assertEqual(trainer.end_date, date(2026, 12, 20))

    def test_same_role_future_overlap_and_inclusive_boundary_are_rejected(self):
        future = HorsePerson(horse_id=self.horse.id, person_id=self.trainer.id, role="Trainer", start_date=date(2027, 1, 1))
        self.db.add(future)
        self.db.commit()
        with patch("services.connections_service.local_today", return_value=date(2026, 12, 12)):
            with self.assertRaisesRegex(ValueError, "overlap"):
                set_horse_associate(self.db, self.horse.id, self.trainer.id, "trainer")
            set_horse_associate(self.db, self.horse.id, self.trainer.id, "Trainer", start_date=date(2026, 12, 12), end_date=date(2026, 12, 31))
            set_horse_associate(self.db, self.horse.id, self.trainer.id, "Stable Representative")
        self.assertEqual(self.db.query(HorsePerson).filter_by(horse_id=self.horse.id, person_id=self.trainer.id, role="Trainer").count(), 2)
        self.assertEqual(future.start_date, date(2027, 1, 1))

    def test_inclusive_boundary_and_expansion_into_other_period(self):
        old = HorsePerson(horse_id=self.horse.id, person_id=self.trainer.id, role="Trainer", start_date=date(2026, 1, 1), end_date=date(2027, 1, 1))
        self.db.add(old)
        self.db.commit()
        with patch("services.connections_service.local_today", return_value=date(2027, 2, 1)):
            with self.assertRaisesRegex(ValueError, "overlap"):
                set_horse_associate(self.db, self.horse.id, self.trainer.id, "Trainer", start_date=date(2027, 1, 1))
            set_horse_associate(self.db, self.horse.id, self.trainer.id, "Trainer", start_date=date(2027, 1, 2))
            with self.assertRaisesRegex(ValueError, "overlap"):
                set_horse_associate(self.db, self.horse.id, self.trainer.id, "Trainer", start_date=date(2026, 12, 31))

    def test_multiple_non_overlapping_historical_role_periods(self):
        periods = [(date(2024, 1, 1), date(2024, 12, 31)), (date(2025, 6, 1), date(2025, 12, 31)), (date(2026, 3, 1), None)]
        with patch("services.connections_service.local_today", return_value=date(2026, 2, 1)):
            for start, end in periods:
                set_horse_associate(self.db, self.horse.id, self.trainer.id, "Trainer", start_date=start, end_date=end)
        rows = self.db.query(HorsePerson).filter_by(horse_id=self.horse.id, person_id=self.trainer.id, role="Trainer").order_by(HorsePerson.start_date).all()
        self.assertEqual([(row.start_date, row.end_date) for row in rows], periods)

    def test_latest_trainer_cohort_excludes_historical_conflict(self):
        old = self.db.query(Race).one()
        old_entry = self.db.query(RaceEntry).one()
        old_entry.trainer_id = self.trainer.id
        newer = Race(track="Te Rapa", race_number=5, date=date(2026, 12, 10))
        co = Person(name="New co-trainer")
        current = Person(name="New trainer")
        self.db.add_all([newer, co, current])
        self.db.flush()
        self.db.add_all([PersonStable(person_id=current.id, stable_id=self.stable.id), PersonStable(person_id=co.id, stable_id=self.stable.id), RaceEntry(race_id=newer.id, horse_id=self.horse.id, trainer_id=current.id, additional_trainer_ids=str(co.id))])
        self.db.commit()
        detail = explore_connections(self.db, "horse", self.horse.id)
        self.assertEqual({item["name"] for item in detail["observed_trainers"] if item["latest_cohort"]}, {"New trainer", "New co-trainer"})
        self.assertEqual(detail["stable_suggestion"]["stable"]["id"], self.stable.id)


class ConnectionsPageSourceTest(unittest.TestCase):
    def test_page_uses_edit_gated_evidence_and_audited_corrections(self):
        root = Path(__file__).resolve().parents[1]
        page = (root / "static" / "connections.html").read_text(encoding="utf-8")
        router = (root / "routers" / "connections.py").read_text(encoding="utf-8")
        self.assertIn("Evidence-led correction workbench", page)
        self.assertIn("/api/connections/search", page)
        self.assertIn("Open record", page)
        self.assertIn('"record_url": f"/records?person={item.id}"', (root / "services" / "connections_service.py").read_text(encoding="utf-8"))
        self.assertIn("Observed from race entries", page)
        self.assertIn("Confirm suggested stable", page)
        self.assertIn("Set current stable", page)
        self.assertIn("Add or update associate", page)
        self.assertIn("postRequest", page)
        self.assertIn("peopleEditAuthReady", page)
        self.assertIn("@router.post", router)
        self.assertIn("start_date", router)
        self.assertIn("require_edit_pin", router)
        self.assertNotIn("@router.delete", router)

    def test_viewer_uses_viewport_sized_tablet_override_and_plain_time(self):
        viewer = (Path(__file__).resolve().parents[1] / "static" / "index.html").read_text(encoding="utf-8")
        desktop = viewer.index(".layout {\n      display: grid;")
        stacked = viewer.index("@media (max-width: 1050px)")
        tablet = viewer.index("@media (min-width: 700px) and (max-width: 1050px) and (min-height: 500px)")
        phone = viewer.index("@media (max-width: 600px)")
        tablet_block = viewer[tablet:phone]

        # Ordering makes the tablet override win over the generic <=1050px stack.
        self.assertLess(desktop, stacked)
        self.assertLess(stacked, tablet)
        self.assertLess(tablet, phone)
        self.assertNotRegex(tablet_block, r"\b(?:hover|pointer)\s*:")
        self.assertRegex(tablet_block, r"\.layout\s*\{\s*grid-template-columns: minmax\(0, 1fr\) minmax\(220px, 240px\);")
        self.assertRegex(tablet_block, r"\.layout\.large-side\s*\{\s*grid-template-columns: minmax\(0, 1fr\) minmax\(230px, 280px\);")
        self.assertRegex(tablet_block, r"\.side-panel\s*\{\s*position: sticky;")

        def tablet_two_column(width, height):
            return 700 <= width <= 1050 and height >= 500

        for viewport in ((800, 1280), (900, 600), (1024, 768)):
            self.assertTrue(tablet_two_column(*viewport), viewport)
        for viewport in ((390, 844), (412, 915), (844, 390)):
            self.assertFalse(tablet_two_column(*viewport), viewport)

        # Desktop rules stay outside the tablet media query; no-side remains more specific.
        desktop_css = viewer[desktop:stacked]
        self.assertIn("grid-template-columns: minmax(0, 1fr) 250px", desktop_css)
        self.assertIn("var(--quick-look-large-width, 400px)", desktop_css)
        self.assertIn(".layout.no-side .side-panel { display: none; }", desktop_css)
        self.assertIn('raceTimeTooltip.textContent = rawTime || "Time unavailable"', viewer)
        self.assertNotIn("Scheduled ${rawTime}", viewer)


if __name__ == "__main__":
    unittest.main()
