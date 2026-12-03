import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker


ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("DATABASE_URL", "sqlite://")
sys.path.insert(0, str(ROOT))

from database import Base, DEFAULT_DATABASE_URL, database_url
from models import FramePullImport, Image, Person, RaceCourse
from services import backup_service


class DatabaseConfigurationTest(unittest.TestCase):
    def test_default_database_url_explicitly_selects_psycopg2(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(database_url(), DEFAULT_DATABASE_URL)
        self.assertEqual(make_url(DEFAULT_DATABASE_URL).drivername, "postgresql+psycopg2")

    def test_database_url_environment_override_is_preserved(self):
        override = "sqlite:///override.sqlite"
        with patch.dict(os.environ, {"DATABASE_URL": override}, clear=True):
            self.assertEqual(database_url(), override)

    def test_known_good_direct_dependencies_are_pinned(self):
        requirements = (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
        self.assertEqual(requirements, [
            "fastapi==0.165.0", "uvicorn==0.55.0", "sqlalchemy==2.1.9",
            "psycopg2-binary==2.9.13", "pydantic==2.14.4",
            "python-multipart==0.0.34", "pillow==13.0.0",
        ])

    def test_reference_compose_builds_a_matching_psycopg2_url(self):
        compose = (ROOT.parent / "docker-compose.yml").read_text(encoding="utf-8")
        example = (ROOT.parent / ".env.example").read_text(encoding="utf-8")
        self.assertIn("postgresql+psycopg2://${POSTGRES_USER:-app}:${POSTGRES_PASSWORD", compose)
        self.assertIn("POSTGRES_PASSWORD=replace-with-a-local-secret", example)


class FramePullBackupRestoreTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.engine = create_engine(f"sqlite:///{Path(self.temp.name, 'backup.sqlite').as_posix()}", future=True)
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, autoflush=False, autocommit=False, future=True)
        self.db = self.Session()
        self.backup_dir = Path(self.temp.name) / "backups"
        self.engine_patch = patch.object(backup_service, "engine", self.engine)
        self.directory_patch = patch.object(backup_service, "BACKUP_DIR", self.backup_dir)
        self.engine_patch.start()
        self.directory_patch.start()

    def tearDown(self):
        self.db.close()
        self.engine_patch.stop()
        self.directory_patch.stop()
        self.engine.dispose()
        self.temp.cleanup()

    def _create_frame_pull_import(self):
        person = Person(name="Backup Subject")
        course = RaceCourse(name="Backup Course")
        self.db.add_all([person, course])
        self.db.flush()
        image = Image(person_id=person.id, file_path="images/backup-subject.jpg", thumbnail_path="images/backup-subject-thumb.jpg")
        self.db.add(image)
        self.db.flush()
        imported = FramePullImport(
            source_kind="group", source_id=72, person_id=person.id, image_id=image.id,
            original_name="Backup Subject", race_day="2026-12-03", track="Backup Course",
            role_context="Trainer", source_metadata='{"candidate": 72}',
            imported_at=datetime(2026, 12, 3, 10, 30), acknowledged_at=datetime(2026, 12, 3, 10, 35),
            acknowledgement_error="previous retry timed out",
        )
        self.db.add(imported)
        self.db.commit()
        return person, image, imported

    def test_frame_pull_provenance_restores_with_links_and_unique_source(self):
        person, image, imported = self._create_frame_pull_import()
        snapshot = backup_service.create_backup_snapshot(self.db, reason="test")
        payload = json.loads((self.backup_dir / snapshot["filename"]).read_text(encoding="utf-8"))
        self.assertEqual(payload["tables"]["frame_pull_imports"][0]["source_metadata"], '{"candidate": 72}')
        self.assertEqual(payload["tables"]["frame_pull_imports"][0]["acknowledgement_error"], "previous retry timed out")

        self.db.query(FramePullImport).delete()
        self.db.commit()
        backup_service.restore_backup_snapshot(snapshot["filename"])
        self.db.expire_all()
        restored = self.db.query(FramePullImport).one()
        self.assertEqual((restored.source_kind, restored.source_id), ("group", 72))
        self.assertEqual(restored.person_id, person.id)
        self.assertEqual(restored.image_id, image.id)
        self.assertEqual(restored.original_name, "Backup Subject")
        self.assertEqual(restored.race_day, "2026-12-03")
        self.assertEqual(restored.track, "Backup Course")
        self.assertEqual(restored.role_context, "Trainer")
        self.assertEqual(restored.source_metadata, '{"candidate": 72}')
        self.assertEqual(restored.imported_at, datetime(2026, 12, 3, 10, 30))
        self.assertEqual(restored.acknowledged_at, datetime(2026, 12, 3, 10, 35))
        self.assertEqual(restored.acknowledgement_error, "previous retry timed out")
        self.assertEqual(restored.person.name, "Backup Subject")
        self.assertEqual(restored.image.file_path, "images/backup-subject.jpg")

        self.db.add(FramePullImport(source_kind="group", source_id=72, person_id=person.id))
        with self.assertRaises(IntegrityError):
            self.db.commit()
        self.db.rollback()

    def test_legacy_backup_without_frame_pull_section_restores(self):
        self._create_frame_pull_import()
        snapshot = backup_service.create_backup_snapshot(self.db, reason="test")
        path = self.backup_dir / snapshot["filename"]
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["tables"].pop("frame_pull_imports")
        path.write_text(json.dumps(payload), encoding="utf-8")

        result = backup_service.restore_backup_snapshot(snapshot["filename"])
        self.assertEqual(result["status"], "ok")
        self.db.expire_all()
        self.assertEqual(self.db.query(FramePullImport).count(), 0)

    def test_all_durable_models_are_covered_by_backup_and_restore(self):
        durable_tables = set(Base.metadata.tables)
        backup_tables = {model.__table__.name for model in backup_service.BACKUP_TABLES}
        restore_tables = {model.__table__.name for model in backup_service.RESTORE_TABLES}
        self.assertSetEqual(backup_tables, durable_tables)
        self.assertSetEqual(restore_tables, durable_tables)


class PublicDebugSurfaceTest(unittest.TestCase):
    def test_unauthenticated_debug_route_is_not_registered(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertNotIn('/api/debug/routes', source)


if __name__ == "__main__":
    unittest.main()
