import os
import sys
import unittest
from datetime import date
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from database import Base
from models import Horse, HorsePerson, Person, Race, RaceEntry, Stable
from services.selection_context_service import build_selection_context
from services.people_service import get_viewer_overview
from services.time_service import is_active_on_date


class SelectionContextTest(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(engine)
        self.db = sessionmaker(bind=engine)()
        self.jockey, self.trainer, self.associate = Person(name="Jockey"), Person(name="Trainer"), Person(name="Associate")
        stable = Stable(name="Wexford Stables")
        horse_one, horse_two = Horse(name="Horse One", stable=stable), Horse(name="Horse Two", stable=stable)
        race = Race(track="Ellerslie", source_region="Northern", race_number=5, date=date(2026, 11, 5), start_time="2:37 PM")
        self.db.add_all([self.jockey, self.trainer, self.associate, horse_one, horse_two, race])
        self.db.flush()
        self.db.add_all([
            HorsePerson(horse_id=horse_one.id, person_id=self.associate.id, role="Stable Representative"),
            RaceEntry(race_id=race.id, horse_id=horse_one.id, horse_number=1, jockey_id=self.jockey.id, trainer_id=self.trainer.id, silk_image_url="/silks/one.png"),
            RaceEntry(race_id=race.id, horse_id=horse_two.id, horse_number=2, trainer_id=self.trainer.id),
        ])
        self.db.commit()
        self.race, self.horse_one = race, horse_one

    def context(self, **state):
        return build_selection_context(self.db, {"revision": 9, "region": "Northern", "selected_race_id": self.race.id, **state})

    def test_jockey_and_horse_selection_share_selected_horse_context(self):
        context = self.context(selected_person_id=self.jockey.id, selected_horse_id=self.horse_one.id, selected_entity_type="jockey")
        self.assertEqual(context["horse"]["id"], self.horse_one.id)
        self.assertEqual(context["horse"]["silk_image"], "/silks/one.png")
        self.assertEqual(context["jockey"]["id"], self.jockey.id)
        self.assertEqual(context["race"]["scheduled_time"], "2:37 PM")

    def test_ambiguous_trainer_does_not_guess_a_horse(self):
        context = self.context(selected_person_id=self.trainer.id, selected_entity_type="trainer")
        self.assertIsNone(context["horse"])
        self.assertEqual(len(context["candidate_horse_ids"]), 2)

    def test_clear_is_null_context_and_revision_is_carried(self):
        self.assertIsNone(self.context(selected_person_id=None, selected_horse_id=None))
        context = self.context(selected_person_id=self.associate.id, selected_horse_id=self.horse_one.id, selected_entity_type="associate")
        self.assertEqual(context["revision"], 9)

    def test_inclusive_relationship_boundaries_on_historical_race(self):
        race_day = self.race.date
        link = self.db.query(HorsePerson).one()
        cases = [
            (None, None, True),
            (date(2026, 11, 4), None, True),
            (race_day, None, True),
            (date(2026, 11, 6), None, False),
            (None, date(2026, 11, 6), True),
            (None, race_day, True),
            (None, date(2026, 11, 4), False),
            (date(2026, 11, 1), date(2026, 11, 10), True),
        ]
        for start, end, expected in cases:
            with self.subTest(start=start, end=end):
                link.start_date, link.end_date = start, end
                self.db.flush()
                context = self.context(selected_person_id=self.associate.id, selected_entity_type="associate")
                self.assertEqual(self.horse_one.id in context["candidate_horse_ids"] or context["horse"] is not None, expected)
                selected = self.context(selected_person_id=self.associate.id, selected_horse_id=self.horse_one.id)
                self.assertEqual(any(item["id"] == self.associate.id for item in selected["associates"]), expected)
                overview = get_viewer_overview(self.db, race_id=self.race.id, race_date=race_day, include_inactive=True)
                self.assertEqual(self.associate.id in overview.active_race_meta.entries[0].associated_person_ids, expected)
                self.assertEqual(is_active_on_date(start, end, race_day), expected)

    def test_state_date_fallback_uses_nz_day_when_no_race(self):
        self.assertTrue(is_active_on_date(None, None, date(2026, 11, 5)))


if __name__ == "__main__":
    unittest.main()
