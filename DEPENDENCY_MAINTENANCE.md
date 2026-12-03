# Dependency maintenance

The application targets Python 3.11. The following direct package set was production-validated on 2026-12-03 from the `f22b8ac` baseline and is intentionally pinned in `app/requirements.txt`:

- `fastapi==0.165.0`
- `uvicorn==0.55.0`
- `sqlalchemy==2.1.9`
- `psycopg2-binary==2.9.13`
- `pydantic==2.14.4`
- `python-multipart==0.0.34`
- `pillow==13.0.0`

They are pinned so a normal `pip install -r requirements.txt` cannot silently introduce newer direct dependencies during a Portainer recreate. SQLAlchemy 2.1 must use the explicit `postgresql+psycopg2://` URL because this application installs psycopg2, not psycopg 3.

Do not auto-upgrade these dependencies casually. Schedule upgrades deliberately, review release notes, group compatible dependency families, test on a branch, run the complete suite, and deploy only after review. Review these families together:

- FastAPI / Starlette / Pydantic / AnyIO
- SQLAlchemy / psycopg2
- Pillow
- Uvicorn

Container images are also moving dependencies: `python:3.11-slim`, `postgres:15`, and `cloudflared:latest` where applicable. Before pinning or upgrading container images, first record the exact working production image versions/digests and review their release notes. This maintenance pass does not choose new tags or digests.
