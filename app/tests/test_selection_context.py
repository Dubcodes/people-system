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


class SelectionContextTest(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(engine)
        self.db = sessionmaker(bind=engine)()
        self.jockey, self.trainer, self.associate = Person(name="Jockey"), Person(name="Trainer"), Person(name="Associate")
        stable = Stable(name="Wexford Stables")
        horse_one, horse_two = Horse(name="Horse One", stable=stable), Horse(name="Horse Two", stable=stable)
        race = Race(track="Ellerslie", race_number=5, date=date(2026, 11, 5), start_time="2:37 PM")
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


if __name__ == "__main__":
    unittest.main()
