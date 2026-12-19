"""Stage 2 slow load tests: 5,000-user matching + rate-limited dispatch against temp SQLite."""

import sqlite3

import pytest

from ku_notice_monitor.storage import SQLiteStorage
from scripts.load_test import format_report, run_load_test


@pytest.mark.slow
def test_load_5000_users_matching_and_rate_limited_dispatch(tmp_path):
    db_path = tmp_path / "load_5000.sqlite3"
    report = run_load_test(num_users=5000, seed=42, db_path=db_path)
    formatted = format_report(report)

    assert "5,000 users" in formatted
    assert "SQLite queries:" in formatted
    assert "peak Python memory=" in formatted

    # Correctness & accounting
    assert report.active_users > 4000
    assert report.enqueued_deliveries > 3000
    assert report.sent_messages > 3000
    assert report.blocked_deactivated > 50
    assert report.muted_deferred > 200
    assert report.remaining_pending == report.muted_deferred
    assert report.rate_limit_429_hits == 2
    assert report.rate_limit_violations == 0

    # Verify zero duplicate (chat_id, notice, kind) deliveries and proper DB indexes
    conn = sqlite3.connect(db_path)
    try:
        dup = conn.execute(
            """
            SELECT COUNT(*) FROM (
                SELECT chat_id, notice, kind, COUNT(*) c
                FROM deliveries
                GROUP BY chat_id, notice, kind
                HAVING c > 1
            )
            """
        ).fetchone()[0]
        assert dup == 0

        sent_rows = conn.execute("SELECT COUNT(*) FROM deliveries WHERE status='sent'").fetchone()[0]
        cancelled_rows = conn.execute("SELECT COUNT(*) FROM deliveries WHERE status='cancelled'").fetchone()[0]
        pending_rows = conn.execute("SELECT COUNT(*) FROM deliveries WHERE status='pending'").fetchone()[0]
        assert sent_rows == report.sent_messages
        assert pending_rows == report.remaining_pending
        assert sent_rows + cancelled_rows + pending_rows == report.enqueued_deliveries

        indexes = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert {"users_active_batch", "notices_board", "deliveries_sent_at"} <= indexes
    finally:
        conn.close()

    # Hot-spot regression guards (post-optimization bounds)
    assert report.match_queries < 4 * report.num_users
    assert report.dispatch_queries < 6 * (report.sent_messages + report.blocked_deactivated + 50)
    assert report.total_seconds < 30.0
    assert report.peak_memory_mb < 100.0


def test_storage_schema_v3_indexes_created():
    conn = sqlite3.connect(":memory:")
    try:
        SQLiteStorage(conn)
        indexes = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert {"delivery_state", "ready", "users_active_batch", "notices_board", "deliveries_sent_at"} <= indexes
    finally:
        conn.close()


def test_load_refuses_existing_file(tmp_path):
    path = tmp_path / "existing.sqlite"
    path.write_bytes(b"existing")
    with pytest.raises(FileExistsError):
        run_load_test(db_path=path)
    assert path.read_bytes() == b"existing"
