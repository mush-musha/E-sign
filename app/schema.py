"""Create tables and add columns introduced by newer versions (run by `flask init-db`).

Covers additive changes: new tables and new columns. Use Alembic for renames or type changes.
"""
from sqlalchemy import inspect, text

from .extensions import db
from .models import Role


def upgrade() -> list[str]:
    db.create_all()
    engine = db.engine
    insp = inspect(engine)
    done: list[str] = []
    for table in db.metadata.sorted_tables:
        existing = {c["name"] for c in insp.get_columns(table.name)}
        for col in table.columns:
            if col.name in existing:
                continue
            ddl_type = col.type.compile(dialect=engine.dialect)
            with engine.begin() as conn:
                conn.execute(text(f'ALTER TABLE {table.name} ADD COLUMN "{col.name}" {ddl_type}'))
                default = col.default.arg if col.default is not None and not callable(col.default.arg) else None
                if default is not None:
                    conn.execute(text(f'UPDATE {table.name} SET "{col.name}" = :v WHERE "{col.name}" IS NULL'), {"v": default})
            done.append(f"{table.name}.{col.name}")
    # Data migrations from version 1
    with engine.begin() as conn:
        conn.execute(text("UPDATE users SET role = :s WHERE role = 'admin' AND client_id IS NULL"), {"s": Role.SUPERADMIN})
        conn.execute(text("UPDATE clients SET status = 'active' WHERE status IS NULL"))
        conn.execute(text("UPDATE documents SET workflow = 'api' WHERE workflow IS NULL"))
        conn.execute(text("UPDATE documents SET first_viewed_at = signed_at WHERE first_viewed_at IS NULL AND signed_at IS NOT NULL"))
    return done
