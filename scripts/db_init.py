"""Apply migrations/001_init.sql.

Usage: uv run scripts/db_init.py DATABASE_URL   (use Neon's direct, non-pooled URL for DDL)
"""

import sys
from pathlib import Path

import psycopg

SQL = Path(__file__).resolve().parent.parent / "migrations" / "001_init.sql"

with psycopg.connect(sys.argv[1], autocommit=True) as conn:
    conn.execute(SQL.read_text("utf-8"))
print("schema applied")
