import os
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import (
    JSON,
    Column,
    DateTime,
    MetaData,
    String,
    Table,
    create_engine,
    inspect,
    select,
    text,
)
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
_post_auctions = Table(
    "post_auctions",
    _metadata,
    Column("code", String(6), primary_key=True),
    Column("state", JSON, nullable=False),
    Column(
        "updated_at",
        DateTime(timezone=True),
        nullable=False,
    ),
    Column("archived_at", DateTime(timezone=True), nullable=True),
)
_metadata.create_all(engine)

if "archived_at" not in {
    column["name"] for column in inspect(engine).get_columns("post_auctions")
}:
    timestamp_type = (
        "DATETIME" if engine.dialect.name == "sqlite"
        else "TIMESTAMP WITH TIME ZONE"
    )
    with engine.begin() as connection:
        connection.exec_driver_sql(
            f"ALTER TABLE post_auctions ADD COLUMN archived_at {timestamp_type}"
        )
with engine.begin() as connection:
    connection.execute(text(
        "UPDATE post_auctions SET archived_at = updated_at WHERE archived_at IS NULL"
    ))


def _upsert(table, rows):
    if engine.dialect.name == "postgresql":
        statement = postgresql_insert(table).values(rows)
    elif engine.dialect.name == "sqlite":
        statement = sqlite_insert(table).values(rows)
    else:
        raise RuntimeError(f"Unsupported database: {engine.dialect.name}")
    statement = statement.on_conflict_do_update(
        index_elements=["code"],
        set_={
            "state": statement.excluded.state,
            "updated_at": statement.excluded.updated_at,
        },
    )
    return statement


def _state_rows(room_states):
    return [
        {
            "code": code,
            "state": state,
            "updated_at": datetime.now(timezone.utc),
        }
        for code, state in room_states
    ]


def save_room_states(room_states, post_auction_states):
    if not room_states and not post_auction_states:
        return
    with engine.begin() as connection:
        if room_states:
            connection.execute(_upsert(_rooms, _state_rows(room_states)))
        if post_auction_states:
            post_rows = _state_rows(post_auction_states)
            for row, (_, state) in zip(post_rows, post_auction_states):
                archived_at = state.get("archived_at")
                if archived_at:
                    archived_at = datetime.fromisoformat(archived_at)
                    if archived_at.tzinfo is None:
                        archived_at = archived_at.replace(tzinfo=timezone.utc)
                else:
                    archived_at = datetime.now(timezone.utc)
                row["archived_at"] = archived_at
            post_codes = [code for code, _ in post_auction_states]
            connection.execute(_upsert(_post_auctions, post_rows))
            connection.execute(_rooms.delete().where(_rooms.c.code.in_(post_codes)))


def save_rooms(room_states):
    save_room_states(room_states, [])


def archive_rooms(room_states):
    save_room_states([], room_states)


def load_rooms():
    with engine.connect() as connection:
        rows = connection.execute(
            select(_rooms.c.code, _rooms.c.state)
        ).mappings()
        return {row["code"]: row["state"] for row in rows}


def load_post_auctions():
    with engine.connect() as connection:
        rows = connection.execute(
            select(
                _post_auctions.c.code,
                _post_auctions.c.state,
                _post_auctions.c.archived_at,
            )
        ).mappings()
        archives = {}
        for row in rows:
            state = dict(row["state"])
            if row["archived_at"]:
                state.setdefault("archived_at", row["archived_at"].isoformat())
            archives[row["code"]] = state
        return archives


def expired_post_auction_codes(cutoff):
    with engine.connect() as connection:
        rows = connection.execute(
            select(_post_auctions.c.code).where(
                _post_auctions.c.archived_at <= cutoff
            )
        )
        return [row[0] for row in rows]


def delete_expired_post_auction(code, cutoff):
    with engine.begin() as connection:
        result = connection.execute(
            _post_auctions.delete().where(
                _post_auctions.c.code == code,
                _post_auctions.c.archived_at <= cutoff,
            )
        )
        return result.rowcount > 0


def clear_rooms():
    with engine.begin() as connection:
        connection.execute(_rooms.delete())
        connection.execute(_post_auctions.delete())
