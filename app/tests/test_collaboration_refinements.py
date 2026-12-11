import os
import sys
import unittest
from pathlib import Path

os.environ.setdefault("DATABASE_URL", "sqlite://")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database import Base
from models import Image, Person
from services.ingest_service import _duplicate_response


ROOT = Path(__file__).resolve().parents[1]


class DuplicateAttributionTest(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine)
        self.db = sessionmaker(bind=engine)()
        self.person = Person(name="Anthony Burton")
        self.db.add(self.person)
        self.db.flush()
        self.image = Image(person_id=self.person.id, file_path="images/1/existing.jpg", file_hash="hash")
        self.db.add(self.image)
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def test_duplicate_uses_actual_image_owner_not_typed_filename(self):
        response = _duplicate_response(self.image, "duplicate")
        self.assertEqual(response.person_id, self.person.id)
        self.assertEqual(response.person_name, "Anthony Burton")

    def test_bulk_duplicate_is_read_only_and_has_owner_link(self):
        page = (ROOT / "static" / "bulk_ingest.html").read_text(encoding="utf-8")
        self.assertIn("existingPersonName", page)
        self.assertIn("Open ${escapeHtml(item.existingPersonName", page)
        self.assertIn("item.saved && !item.duplicate", page)
        self.assertNotIn("already existed and were removed", page)


class SharedEditGateAndViewportContractTest(unittest.TestCase):
    def test_gate_exports_helpers_before_async_auth_and_validates_cached_pin(self):
        gate = (ROOT / "static" / "admin_gate.js").read_text(encoding="utf-8")
        self.assertLess(gate.index("window.adminHeaders"), gate.index("window.peopleEditAuthReady"))
        self.assertIn("/api/admin/edit-check", gate)
        self.assertIn("clearAuth()", gate)
        self.assertIn("X-Admin-Pin", gate)
        self.assertIn("if (await check(cached))", gate)
        self.assertNotIn("sessionStorage.getItem(UNLOCK_KEY)) return", gate)

    def test_protected_pages_wait_for_shared_auth(self):
        for name in ("connections.html", "frame_pull.html"):
            page = (ROOT / "static" / name).read_text(encoding="utf-8")
            self.assertIn("await window.peopleEditAuthReady", page)
            self.assertIn("window.adminHeaders", page)

    def test_viewer_quick_look_preference_and_diagnostics_contract(self):
        viewer = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
        settings = (ROOT / "static" / "settings.html").read_text(encoding="utf-8")
        self.assertIn("quickLookPosition", viewer)
        self.assertIn("quick-look-right", viewer)
        self.assertIn("minmax(180px,min(38vw,220px))", viewer)
        self.assertIn("quick-look-below", viewer)
        self.assertIn(".layout.no-side .side-panel { display: none; }", viewer)
        self.assertIn("minmax(190px,min(40vw,220px))", viewer)
        self.assertIn('id="quick-look-position"', settings)
        self.assertIn("viewport-diagnostics", settings)
        self.assertIn("window.innerWidth", settings)
        self.assertIn("devicePixelRatio", settings)
        self.assertIn('Quick Look ${preference}; effective ${right ? "Right" : "Below"}', settings)


if __name__ == "__main__":
    unittest.main()
