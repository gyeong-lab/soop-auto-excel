from contextlib import contextmanager
import hashlib
import os
import secrets
import sqlite3
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence

DB_PATH = Path(__file__).resolve().parent / "soop_excel.db"


def get_database_url() -> str:
    url = os.environ.get("DATABASE_URL", "").strip()
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://") :]
    return url


def is_postgres() -> bool:
    return bool(get_database_url())


class _PgCompatConn:
    """Thin wrapper around psycopg connection so '?' placeholders work identically to sqlite3."""

    def __init__(self, raw_conn: Any) -> None:
        self._conn = raw_conn

    def execute(self, sql: str, params: Sequence[Any] = ()) -> Any:
        pg_sql = sql.replace("?", "%s")
        return self._conn.execute(pg_sql, params)

    def executemany(self, sql: str, seq: Sequence[Sequence[Any]]) -> None:
        pg_sql = sql.replace("?", "%s")
        with self._conn.cursor() as cur:
            cur.executemany(pg_sql, seq)

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        self._conn.close()


@contextmanager
def get_conn() -> Iterator[Any]:
    db_url = get_database_url()
    if db_url:
        import psycopg
        from psycopg.rows import dict_row

        raw = psycopg.connect(db_url, row_factory=dict_row)
        conn: Any = _PgCompatConn(raw)
    else:
        conn = sqlite3.connect(DB_PATH, check_same_thread=False)
        conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def hash_password(password: str, salt: Optional[str] = None) -> str:
    if salt is None:
        salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 100_000).hex()
    return f"{salt}${digest}"


def verify_password(password: str, stored: str) -> bool:
    try:
        salt, _ = stored.split("$", 1)
    except ValueError:
        return False
    return secrets.compare_digest(hash_password(password, salt), stored)


def init_db() -> None:
    pg = is_postgres()
    pk = "SERIAL PRIMARY KEY" if pg else "INTEGER PRIMARY KEY AUTOINCREMENT"
    now_default = (
        "to_char(NOW() AT TIME ZONE 'Asia/Seoul', 'YYYY-MM-DD HH24:MI:SS')"
        if pg
        else "(datetime('now', 'localtime'))"
    )

    statements = [
        f"""
        CREATE TABLE IF NOT EXISTS users (
            id {pk},
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            display_name TEXT NOT NULL DEFAULT '관리자',
            created_at TEXT NOT NULL DEFAULT {now_default}
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS members (
            id {pk},
            name TEXT NOT NULL,
            team TEXT NOT NULL DEFAULT '',
            keyword TEXT NOT NULL DEFAULT '',
            score INTEGER NOT NULL DEFAULT 0,
            goal INTEGER NOT NULL DEFAULT 10000,
            color TEXT NOT NULL DEFAULT '#38bdf8',
            sort_order INTEGER NOT NULL DEFAULT 0
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS donations (
            id {pk},
            donor_name TEXT NOT NULL,
            donor_id TEXT NOT NULL DEFAULT '',
            amount INTEGER NOT NULL,
            sign INTEGER NOT NULL DEFAULT 1,
            member_id INTEGER,
            member_name TEXT NOT NULL DEFAULT '미지정',
            team TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL DEFAULT 'SOOP',
            mode TEXT NOT NULL DEFAULT '멀티엑셀',
            note TEXT NOT NULL DEFAULT '',
            is_jackpot INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT {now_default}
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS app_state (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS overlay_archives (
            id {pk},
            label TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT {now_default}
        )
        """,
    ]

    with get_conn() as conn:
        for stmt in statements:
            conn.execute(stmt)

        if not pg:
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(donations)").fetchall()}
            if "sign" not in cols:
                conn.execute("ALTER TABLE donations ADD COLUMN sign INTEGER NOT NULL DEFAULT 1")

        # Seed default admin account if empty
        if conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()["cnt"] == 0:
            conn.execute(
                "INSERT INTO users (username, password_hash, display_name) VALUES (?, ?, ?)",
                ("admin", hash_password("1234"), "스튜디오 관리자"),
            )

        # Seed default crew members if empty
        if conn.execute("SELECT COUNT(*) AS cnt FROM members").fetchone()["cnt"] == 0:
            defaults = [
                ("멤버A", "", "A,에이", 0, 10000, "#38bdf8", 1),
                ("멤버B", "", "B,비", 0, 10000, "#818cf8", 2),
            ]
            conn.executemany(
                "INSERT INTO members (name, team, keyword, score, goal, color, sort_order) VALUES (?, ?, ?, ?, ?, ?, ?)",
                defaults,
            )

        default_state = {
            "active_mode": "multi_excel",
            "streamer_id": "",
            "jackpot_enabled": "1",
            "jackpot_mode": "roulette",
            "jackpot_prob_pct": "10",
            "jackpot_tiers": '[{"min": 10, "max": 99, "prob": 5}, {"min": 100, "max": 999, "prob": 15}, {"min": 1000, "max": 999999, "prob": 50}]',
            "jackpot_rate_pct": "5",
            "min_balloon_count": "10",
            "jackpot_pool": "0",
            "hanbang_threshold": "1000",
            "jackpot_digits": "77,100,1004,10000",
            "battle_title": "실시간 팀 배틀",
            "battle_timer_sec": "600",
            "battle_running": "0",
            "multiplier": "1",
            "selected_member_id": "",
            "overlay_title": "SOOP 자동 엑셀",
        }
        for k, v in default_state.items():
            conn.execute(
                "INSERT INTO app_state (key, value) VALUES (?, ?) ON CONFLICT(key) DO NOTHING",
                (k, v),
            )


def get_all_state() -> Dict[str, str]:
    with get_conn() as conn:
        rows = conn.execute("SELECT key, value FROM app_state").fetchall()
        return {r["key"]: r["value"] for r in rows}


def set_state(updates: Dict[str, Any]) -> None:
    with get_conn() as conn:
        for k, v in updates.items():
            conn.execute(
                "INSERT INTO app_state (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (k, str(v)),
            )


def list_members() -> List[Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT m.id, m.name, m.team, m.keyword, m.score, m.goal, m.color, m.sort_order,
                   COALESCE((SELECT SUM(d.amount) FROM donations d WHERE d.member_id = m.id), 0) AS total_balloons
            FROM members m
            ORDER BY m.score DESC, total_balloons DESC, m.sort_order ASC, m.id ASC
            """
        ).fetchall()
        return [dict(r) for r in rows]


def get_team_totals() -> List[Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT team, COALESCE(SUM(score), 0) AS total_score, COUNT(*) AS member_count
            FROM members
            GROUP BY team
            ORDER BY total_score DESC, team ASC
            """
        ).fetchall()
        return [dict(r) for r in rows]


def recalculate_member_scores(conn: Any) -> None:
    """Recalculate every member's final score from donations (SUM(sign * amount))."""
    conn.execute(
        """
        UPDATE members
        SET score = COALESCE(
            (SELECT SUM(d.sign * d.amount) FROM donations d WHERE d.member_id = members.id),
            0
        )
        """
    )


def list_donations(limit: int = 100, search: str = "") -> List[Dict[str, Any]]:
    with get_conn() as conn:
        if search.strip():
            like = f"%{search.strip()}%"
            rows = conn.execute(
                """
                SELECT * FROM donations
                WHERE donor_name LIKE ? OR member_name LIKE ? OR note LIKE ?
                ORDER BY id DESC LIMIT ?
                """,
                (like, like, like, limit),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM donations ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]


def get_pladan_summary(limit: int = 50) -> List[Dict[str, Any]]:
    """Aggregate donations by donor_name (플단 순위 및 주력 후원 멤버)."""
    with get_conn() as conn:
        donors = conn.execute(
            """
            SELECT donor_name,
                   MAX(donor_id) AS donor_id,
                   SUM(sign * amount) AS total_amount,
                   COUNT(*) AS count,
                   MAX(created_at) AS last_at
            FROM donations
            GROUP BY donor_name
            ORDER BY total_amount DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        result: List[Dict[str, Any]] = []
        for d in donors:
            breakdown_rows = conn.execute(
                """
                SELECT member_name, SUM(sign * amount) AS amt
                FROM donations
                WHERE donor_name = ?
                GROUP BY member_name
                ORDER BY amt DESC
                """,
                (d["donor_name"],),
            ).fetchall()
            result.append(
                {
                    "donor_name": d["donor_name"],
                    "donor_id": d["donor_id"] or "",
                    "total_amount": d["total_amount"],
                    "count": d["count"],
                    "last_at": d["last_at"],
                    "breakdown": [{"member_name": b["member_name"], "amount": b["amt"]} for b in breakdown_rows],
                }
            )
        return result


def get_member_pladan_summary(member_id: int, limit: int = 500) -> List[Dict[str, Any]]:
    """Aggregate donations by donor for a single member (멤버별 플단 시트용)."""
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT donor_name,
                   MAX(donor_id) AS donor_id,
                   SUM(sign * amount) AS total_amount,
                   COUNT(*) AS count
            FROM donations
            WHERE member_id = ?
            GROUP BY donor_name
            HAVING SUM(sign * amount) != 0
            ORDER BY total_amount DESC
            LIMIT ?
            """,
            (member_id, limit),
        ).fetchall()
        return [
            {
                "donor_name": r["donor_name"],
                "donor_id": r["donor_id"] or "",
                "total_amount": r["total_amount"],
                "count": r["count"],
            }
            for r in rows
        ]
