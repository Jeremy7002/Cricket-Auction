import os
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import JSON, Column, DateTime, MetaData, String, Table, create_engine, select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.pool import StaticPool


def _database_url():
    url = os.environ.get("DATABASE_URL")
    production = os.environ.get("AUCTION_ENV") == "production"
    if not url:
        if production:
            raise RuntimeError("DATABASE_URL must be set for production.")
        instance_dir = Path(__file__).resolve().parent / "instance"
        instance_dir.mkdir(exist_ok=True)
        url = f"sqlite:///{(instance_dir / 'auction.sqlite3').as_posix()}"
    if production and not url.startswith(
        ("postgres://", "postgresql://", "postgresql+psycopg://")
    ):
        raise RuntimeError("Production must use a PostgreSQL DATABASE_URL.")
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


_database_url_value = _database_url()
_engine_options = {"pool_pre_ping": True}
if _database_url_value.startswith("sqlite"):
    _engine_options["connect_args"] = {"check_same_thread": False}
    if _database_url_value in {"sqlite://", "sqlite:///:memory:"}:
        _engine_options["poolclass"] = StaticPool

engine = create_engine(_database_url_value, **_engine_options)
_metadata = MetaData()
_rooms = Table(
    "auction_rooms",
    _metadata,
    Column("code", String(6), primary_key=True),
    Column("state", JSON, nullable=False),
    Column(
        "updated_at",
        DateTime(timezone=True),
        nullable=False,
    ),
)
_metadata.create_all(engine)


def save_rooms(room_states):
    if not room_states:
        return
    rows = [
        {
            "code": code,
            "state": state,
            "updated_at": datetime.now(timezone.utc),
        }
        for code, state in room_states
    ]
    if engine.dialect.name == "postgresql":
        statement = postgresql_insert(_rooms).values(rows)
    elif engine.dialect.name == "sqlite":
        statement = sqlite_insert(_rooms).values(rows)
    else:
        raise RuntimeError(f"Unsupported database: {engine.dialect.name}")
    statement = statement.on_conflict_do_update(
        index_elements=["code"],
        set_={
            "state": statement.excluded.state,
            "updated_at": statement.excluded.updated_at,
        },
    )
    with engine.begin() as connection:
        connection.execute(statement)


def load_rooms():
    with engine.connect() as connection:
        rows = connection.execute(
            select(_rooms.c.code, _rooms.c.state)
        ).mappings()
        return {row["code"]: row["state"] for row in rows}


def clear_rooms():
    with engine.begin() as connection:
        connection.execute(_rooms.delete())
