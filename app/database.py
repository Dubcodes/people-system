import os

from sqlalchemy import create_engine
from sqlalchemy.orm import declarative_base, sessionmaker

DEFAULT_DATABASE_URL = "postgresql+psycopg2://app:app@db:5432/people"


def database_url() -> str:
    """Return the configured database URL, with the installed PostgreSQL driver explicit."""
    return os.getenv("DATABASE_URL", DEFAULT_DATABASE_URL)


DATABASE_URL = database_url()

engine = create_engine(DATABASE_URL, future=True, pool_pre_ping=True, pool_recycle=1800)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)

Base = declarative_base()
