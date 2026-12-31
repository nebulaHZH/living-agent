"""SQLite-first database engine, schema initialization, and session helper."""

from __future__ import annotations

import os
from collections.abc import Generator
from pathlib import Path

from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.engine.url import make_url
from sqlmodel import Session, SQLModel, create_engine

DEFAULT_DB_PATH = Path(__file__).resolve().parents[2] / "data" / "amygdala.db"

_engine: Engine | None = None


def get_database_url() -> str:
    """Return DATABASE_URL from environment, defaulting to local SQLite file."""
    return os.getenv("DATABASE_URL", "").strip() or f"sqlite:///{DEFAULT_DB_PATH}"


def create_db_engine(database_url: str | None = None) -> Engine:
    """Create a SQLAlchemy Engine, ensuring parent dirs exist for file-backed SQLite."""
    url = (database_url or get_database_url()).strip()
    parsed = make_url(url)
    connect_args: dict[str, object] = {}

    file_backed_sqlite = False
    if parsed.drivername.startswith("sqlite"):
        connect_args["check_same_thread"] = False
        if parsed.database and parsed.database != ":memory:":
            Path(parsed.database).parent.mkdir(parents=True, exist_ok=True)
            file_backed_sqlite = True

    engine = create_engine(url, connect_args=connect_args, pool_pre_ping=True, echo=False)
    if parsed.drivername.startswith("sqlite"):
        @event.listens_for(engine, "connect")
        def _set_sqlite_pragmas(dbapi_conn: object, _record: object) -> None:
            cursor = dbapi_conn.cursor()  # type: ignore[attr-defined]
            cursor.execute("PRAGMA busy_timeout=5000")
            if file_backed_sqlite:
                cursor.execute("PRAGMA journal_mode=WAL")
            cursor.close()

    return engine


def get_engine() -> Engine:
    """Return cached default SQLAlchemy Engine."""
    global _engine
    if _engine is None:
        _engine = create_db_engine()
    return _engine


def init_db(engine: Engine | None = None) -> Engine:
    """Register domain tables and create all SQLModel metadata tables."""
    import src.domain.amygdala  # noqa: F401
    import src.domain.hippocampus  # noqa: F401
    import src.domain.inbox  # noqa: F401
    import src.domain.message  # noqa: F401
    import src.domain.outbox  # noqa: F401
    import src.domain.worker  # noqa: F401

    target_engine = engine or get_engine()
    SQLModel.metadata.create_all(target_engine)
    _migrate_emotion_state_columns(target_engine)
    _migrate_worker_job_columns(target_engine)
    return target_engine


def _migrate_emotion_state_columns(engine: Engine) -> None:
    """幂等补齐 emotion_states 新增的行为状态列，保留已有 SQLite 数据。"""
    if not engine.dialect.name.startswith("sqlite"):
        return
    new_cols = (("energy", 0.7), ("irritation", 0.1), ("focus", 0.2))
    with engine.begin() as conn:
        existing = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(emotion_states)").fetchall()}
        for col, default in new_cols:
            if col not in existing:
                conn.exec_driver_sql(
                    f"ALTER TABLE emotion_states ADD COLUMN {col} REAL NOT NULL DEFAULT {default}"
                )


def _migrate_worker_job_columns(engine: Engine) -> None:
    """幂等补齐 worker_jobs 新增的 worktree 隔离、多轮协作与合并列。"""
    if not engine.dialect.name.startswith("sqlite"):
        return
    new_cols = (
        ("title", "TEXT NOT NULL DEFAULT ''"),
        ("branch_name", "TEXT NOT NULL DEFAULT ''"),
        ("worktree_path", "TEXT NOT NULL DEFAULT ''"),
        ("base_sha", "TEXT NOT NULL DEFAULT ''"),
        ("session_id", "TEXT NOT NULL DEFAULT ''"),
        ("rounds", "INTEGER NOT NULL DEFAULT 1"),
        ("diff_summary", "TEXT NOT NULL DEFAULT ''"),
        ("conversation", "TEXT NOT NULL DEFAULT '[]'"),
    )
    with engine.begin() as conn:
        existing = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(worker_jobs)").fetchall()}
        for col, ddl in new_cols:
            if col not in existing:
                conn.exec_driver_sql(f"ALTER TABLE worker_jobs ADD COLUMN {col} {ddl}")


def get_session(engine: Engine | None = None) -> Generator[Session, None, None]:
    """Yield a managed SQLModel Session."""
    with Session(engine or get_engine()) as session:
        yield session
