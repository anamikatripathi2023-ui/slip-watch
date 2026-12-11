from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .config import settings

_connect_args = {"check_same_thread": False} if settings.database_url.startswith("sqlite") else {}
engine = create_engine(settings.database_url, connect_args=_connect_args, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


# Columns added after the first release. create_all() never alters existing tables,
# so older databases get these added here (safe to run on every start).
_ADDED_COLUMNS = [
    ("organizations", "owner_name", "VARCHAR(120)"),
    ("organizations", "whatsapp_numbers", "JSON"),
    ("organizations", "own_addresses", "JSON"),
    ("purchase_orders", "delivered_at", "TIMESTAMP"),
]


def init_db() -> None:
    from sqlalchemy import inspect, text

    from . import models  # noqa: F401  (register tables)

    Base.metadata.create_all(engine)
    insp = inspect(engine)
    for table, column, ddl in _ADDED_COLUMNS:
        if column not in {c["name"] for c in insp.get_columns(table)}:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))


def get_session():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
