"""Persist daily provider totals without copying the underlying session logs."""

import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path


DailyUsage = dict[tuple[str, str], tuple[int, float]]


def update_usage_archive(
    path: Path, daily: DailyUsage, *, through: date, since: date | None = None
) -> DailyUsage:
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS daily_usage (
                day TEXT NOT NULL,
                provider TEXT NOT NULL,
                tokens INTEGER NOT NULL,
                cost REAL NOT NULL,
                PRIMARY KEY (day, provider)
            )
        """)
        # A partial scan after log rotation can undercount a previously observed
        # day. Rescans preserve that day's highest provider total and its cost.
        connection.executemany("""
            INSERT INTO daily_usage (day, provider, tokens, cost) VALUES (?, ?, ?, ?)
            ON CONFLICT (day, provider) DO UPDATE SET tokens = excluded.tokens, cost = excluded.cost
            WHERE excluded.tokens > daily_usage.tokens OR (
                excluded.tokens = daily_usage.tokens AND excluded.cost != daily_usage.cost
            )
        """, ((day, provider, tokens, cost) for (day, provider), (tokens, cost) in daily.items()))
        rows = connection.execute(
            "SELECT day, provider, tokens, cost FROM daily_usage WHERE day BETWEEN ? AND ?",
            (since.isoformat() if since else "", through.isoformat()),
        )
        return {(day, provider): (tokens, cost) for day, provider, tokens, cost in rows}
