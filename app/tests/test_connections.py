import os
import sys
import unittest
from datetime import date, datetime
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

os.environ.setdefault("DATABASE_URL", "sqlite://")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from database import Base
from models import Alias, FramePullImport, Horse, HorsePerson, Image, Person, PersonRole, PersonStable, Race, RaceEntry, RaceMeeting, Role, Stable
from services.connections_service import connections_summary, explore_connections, search_connections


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


class ConnectionsPageSourceTest(unittest.TestCase):
    def test_page_is_read_only_and_uses_existing_record_links(self):
        root = Path(__file__).resolve().parents[1]
        page = (root / "static" / "connections.html").read_text(encoding="utf-8")
        router = (root / "routers" / "connections.py").read_text(encoding="utf-8")
        self.assertIn("Read-only intelligence", page)
        self.assertIn("/api/connections/search", page)
        self.assertIn("Open record", page)
        self.assertIn('"record_url": f"/records?person={item.id}"', (root / "services" / "connections_service.py").read_text(encoding="utf-8"))
        self.assertNotIn("method=\"POST\"", page)
        self.assertNotIn("@router.post", router)
        self.assertNotIn("@router.put", router)
        self.assertNotIn("@router.delete", router)

    def test_viewer_keeps_a_touch_tablet_only_two_column_override_and_plain_time(self):
        viewer = (Path(__file__).resolve().parents[1] / "static" / "index.html").read_text(encoding="utf-8")
        self.assertIn("@media (max-width: 1050px)", viewer)
        self.assertIn("(hover: none) and (pointer: coarse)", viewer)
        self.assertIn("grid-template-columns: minmax(0, 1fr) minmax(220px, 240px)", viewer)
        self.assertIn(".side-panel { position: sticky", viewer)
        self.assertIn('raceTimeTooltip.textContent = rawTime || "Time unavailable"', viewer)
        self.assertNotIn("Scheduled ${rawTime}", viewer)


if __name__ == "__main__":
    unittest.main()
