"""MySQL _migrate 的 INFORMATION_SCHEMA 查询必须限定当前数据库。"""
from __future__ import annotations

import re

from momentum_agent.storage.mysql import MySQLTaskStore


def test_mysql_migrate_information_schema_queries_filter_current_database():
    executed: list[str] = []

    class FakeCursor:
        def __init__(self) -> None:
            self.rows: list[dict[str, str]] = []

        def execute(self, sql: str, params=None):
            normalized = " ".join(str(sql).split())
            executed.append(normalized)
            upper = normalized.upper()
            if "INFORMATION_SCHEMA.COLUMNS" in upper:
                if "'USERS'" in upper:
                    self.rows = [{"COLUMN_NAME": "password_hash"}]
                elif "'TASKS'" in upper:
                    self.rows = [
                        {"COLUMN_NAME": "recurrence"},
                        {"COLUMN_NAME": "user_id"},
                        {"COLUMN_NAME": "tags"},
                    ]
                elif "'SESSIONS'" in upper:
                    self.rows = [{"COLUMN_NAME": "expires_at"}]
                else:
                    self.rows = []
            else:
                self.rows = []
            return self

        def fetchone(self):
            return self.rows[0] if self.rows else None

        def fetchall(self):
            return list(self.rows)

    cursor = FakeCursor()
    store = MySQLTaskStore.__new__(MySQLTaskStore)
    store._cursor = lambda _conn: cursor

    store._migrate(object())

    info_queries = [sql for sql in executed if "INFORMATION_SCHEMA" in sql.upper()]
    assert len(info_queries) >= 3, info_queries
    assert any("TABLE_NAME = 'users'" in sql for sql in info_queries)
    assert any("TABLE_NAME = 'tasks'" in sql for sql in info_queries)
    assert any("TABLE_NAME = 'sessions'" in sql for sql in info_queries)
    pattern = re.compile(r"TABLE_SCHEMA\s*=\s*DATABASE\s*\(\s*\)", re.IGNORECASE)
    for sql in info_queries:
        assert pattern.search(sql), f"INFORMATION_SCHEMA 查询缺少 TABLE_SCHEMA = DATABASE(): {sql}"
