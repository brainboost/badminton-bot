"""Apply migrations/*.sql in name order. Each one is idempotent, so re-running is safe.

Usage: uv run scripts/db_init.py DATABASE_URL   (use Neon's direct, non-pooled URL for DDL)
"""

import sys
from pathlib import Path

import psycopg

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"

with psycopg.connect(sys.argv[1], autocommit=True) as conn:
    for migration in sorted(MIGRATIONS.glob("*.sql")):
        conn.execute(migration.read_text("utf-8"))
        print(f"applied {migration.name}")
