"""Допоміжні функції для роботи з базою даних бота."""

from pathlib import Path
import logging
import time
from datetime import datetime, timezone

import aiosqlite

from app.dao.event_schema import ensure_event_schema

DB_PATH = Path("data") / "jrfoxy.db"
WELCOME_HTML_KEY = "welcome_text"
RULES_URL_KEY = "rules_url"
logger = logging.getLogger(__name__)


async def _ensure_scheduled_tasks_schema(db: aiosqlite.Connection) -> None:
    """Add idempotency and lease fields to the existing scheduler table."""

    cursor = await db.execute("PRAGMA table_info(scheduled_tasks)")
    columns = {row[1] for row in await cursor.fetchall()}
    additions = {
        "dedupe_key": "TEXT",
        "locked_at": "INTEGER",
        "max_attempts": "INTEGER NOT NULL DEFAULT 4",
    }
    for name, definition in additions.items():
        if name not in columns:
            await db.execute(
                f"ALTER TABLE scheduled_tasks ADD COLUMN {name} {definition}"
            )

    await db.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_scheduled_tasks_dedupe_key
        ON scheduled_tasks (dedupe_key)
        WHERE dedupe_key IS NOT NULL
        """
    )


async def _ensure_warnings_schema(db: aiosqlite.Connection) -> None:
    """Гарантує актуальну схему таблиці `warnings` без втрати історії.

    Підтримуємо міграції через `ALTER TABLE`, бо попередження є аудит-логом
    і видаляти/пересоздавати таблицю не можна.

    Параметри:
        db: Відкрите з'єднання з SQLite.
    """

    cursor = await db.execute("PRAGMA table_info(warnings)")
    columns = {row[1] for row in await cursor.fetchall()}

    if "user_username_snapshot" not in columns:
        await db.execute("ALTER TABLE warnings ADD COLUMN user_username_snapshot TEXT")

    if "admin_username_snapshot" not in columns:
        await db.execute("ALTER TABLE warnings ADD COLUMN admin_username_snapshot TEXT")

    await db.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_warnings_active_lookup
        ON warnings (user_id, is_revoked, expires_at)
        """
    )


async def _ensure_candidates_schema(db: aiosqlite.Connection) -> None:
    """Гарантує актуальну схему таблиці `candidates` без втрати даних."""

    cursor = await db.execute("PRAGMA table_info(candidates)")
    columns = {row[1] for row in await cursor.fetchall()}

    if "invite_message_id" not in columns:
        await db.execute(
            "ALTER TABLE candidates ADD COLUMN invite_message_id INTEGER"
        )

    additions = {
        "rules_status": "TEXT NOT NULL DEFAULT 'not_sent'",
        "rules_first_message_id": "INTEGER",
        "rules_message_id": "INTEGER",
        "rules_responded_at": "INTEGER",
        "rules_block_message_id": "INTEGER",
    }
    for name, definition in additions.items():
        if name not in columns:
            await db.execute(
                f"ALTER TABLE candidates ADD COLUMN {name} {definition}"
            )


async def _ensure_birthday_schema(db: aiosqlite.Connection) -> None:
    """Safely extend birthday storage without losing existing reminders."""

    cursor = await db.execute("PRAGMA table_info(birthday_notifications)")
    columns = {row[1] for row in await cursor.fetchall()}
    additions = {
        "message_id": "INTEGER",
        "sent_at": "INTEGER",
    }
    for name, definition in additions.items():
        if name not in columns:
            await db.execute(
                f"ALTER TABLE birthday_notifications ADD COLUMN {name} {definition}"
            )

    await db.executescript(
        """
        CREATE TABLE IF NOT EXISTS birthday_pre_notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            birthday_date TEXT NOT NULL,
            message_id INTEGER,
            status TEXT NOT NULL DEFAULT 'pending',
            responsible_user_id INTEGER,
            responsible_name TEXT,
            claimed_at INTEGER,
            created_at INTEGER NOT NULL,
            UNIQUE(user_id, birthday_date)
        );
        CREATE INDEX IF NOT EXISTS idx_birthday_pre_notifications_lookup
            ON birthday_pre_notifications (status, birthday_date);
        """
    )

    cursor = await db.execute("PRAGMA table_info(birthday_pre_notifications)")
    columns = {row[1] for row in await cursor.fetchall()}
    for name, definition in {
        "greeting_html": "TEXT",
        "greeting_status": "TEXT NOT NULL DEFAULT 'draft'",
        "allow_main": "INTEGER NOT NULL DEFAULT 0",
        "family_membership": "INTEGER",
        "greeting_chat_id": "INTEGER",
        "greeting_message_id": "INTEGER",
        "greeting_sent_at": "INTEGER",
        "evening_notified": "INTEGER NOT NULL DEFAULT 0",
        "issue_notified": "TEXT",
    }.items():
        if name not in columns:
            await db.execute(f"ALTER TABLE birthday_pre_notifications ADD COLUMN {name} {definition}")


async def init_db() -> None:
    """Ініціалізує базу даних та створює таблиці, якщо їх ще немає."""

    DB_PATH.parent.mkdir(parents=True, exist_ok=True)

    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript(
            """
            CREATE TABLE IF NOT EXISTS call_members (
                user_id     INTEGER PRIMARY KEY,
                username    TEXT,
                first_name  TEXT,
                last_name   TEXT,
                is_enabled  INTEGER NOT NULL DEFAULT 1,
                last_seen   INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS admins (
                user_id INTEGER PRIMARY KEY,
                first_name TEXT,
                last_name TEXT,
                username TEXT,
                level INTEGER NOT NULL DEFAULT 1,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS clan_members (
                user_id INTEGER PRIMARY KEY,
                first_joined_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS main_chat_observed (
                user_id INTEGER PRIMARY KEY,
                last_confirmed_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS chat_settings (
                chat_id     INTEGER NOT NULL,
                key         TEXT NOT NULL,
                value       TEXT NOT NULL,
                updated_at  INTEGER NOT NULL,
                PRIMARY KEY (chat_id, key)
            );
            CREATE TABLE IF NOT EXISTS warnings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                chat_id INTEGER NOT NULL,
                reason TEXT NOT NULL,
                issued_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                issued_by INTEGER NOT NULL,
                issued_by_level INTEGER NOT NULL,
                user_username_snapshot TEXT,
                admin_username_snapshot TEXT,
                is_revoked INTEGER NOT NULL DEFAULT 0,
                revoked_at INTEGER,
                revoked_by INTEGER
            );
            CREATE TABLE IF NOT EXISTS candidates (
                user_id INTEGER NOT NULL,
                reception_chat_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'candidate',
                created_at INTEGER NOT NULL,
                review_due_at INTEGER NOT NULL,
                wait_count INTEGER NOT NULL DEFAULT 0,
                last_buttons_msg_id INTEGER,
                reviewed_by INTEGER,
                reviewed_at INTEGER,
                invite_link TEXT,
                invite_message_id INTEGER,
                rules_status TEXT NOT NULL DEFAULT 'not_sent',
                rules_first_message_id INTEGER,
                rules_message_id INTEGER,
                rules_responded_at INTEGER,
                rules_block_message_id INTEGER,
                UNIQUE(user_id, reception_chat_id)
            );
            CREATE INDEX IF NOT EXISTS idx_candidates_status_due
                ON candidates (status, review_due_at);
            CREATE INDEX IF NOT EXISTS idx_candidates_user_id
                ON candidates (user_id);
            CREATE TABLE IF NOT EXISTS profiles (
                user_id INTEGER PRIMARY KEY,
                telegram_username TEXT,
                telegram_full_name TEXT,
                game_nickname TEXT,
                nickname_updated_at TEXT,
                codm_uid TEXT UNIQUE,
                uid_edit_count INTEGER DEFAULT 0,
                birthday TEXT,
                birthday_edit_count INTEGER DEFAULT 0,
                join_date TEXT,
                join_date_source TEXT,
                role TEXT DEFAULT 'Боєць',
                status TEXT DEFAULT 'active',
                first_seen_at TEXT,
                last_seen_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                archived_at TEXT,
                deleted_at TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_profiles_telegram_username
                ON profiles (telegram_username COLLATE NOCASE);
            CREATE TABLE IF NOT EXISTS birthday_notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                birthday_date TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                remind_at INTEGER,
                created_at INTEGER NOT NULL,
                message_id INTEGER,
                sent_at INTEGER,
                UNIQUE(user_id, birthday_date)
            );
            CREATE INDEX IF NOT EXISTS idx_birthday_notifications_lookup
                ON birthday_notifications (status, remind_at);
            CREATE TABLE IF NOT EXISTS daily_talk_activity (
                chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                activity_date TEXT NOT NULL,
                message_count INTEGER NOT NULL DEFAULT 0,
                username TEXT,
                full_name TEXT,
                updated_at TEXT,
                PRIMARY KEY (chat_id, user_id, activity_date)
            );
            CREATE INDEX IF NOT EXISTS idx_daily_talk_activity_record
                ON daily_talk_activity (chat_id, message_count DESC, activity_date);
            CREATE TABLE IF NOT EXISTS rules_reminder_cooldowns (
                chat_id INTEGER PRIMARY KEY,
                last_sent_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS scheduled_tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_type TEXT NOT NULL,
                run_at INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                chat_id INTEGER,
                user_id INTEGER,
                payload_json TEXT,
                tries INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_scheduled_tasks_status_run_at
                ON scheduled_tasks (status, run_at);
            """
        )
        await _ensure_warnings_schema(db)
        await _ensure_candidates_schema(db)
        await _ensure_birthday_schema(db)
        await _ensure_scheduled_tasks_schema(db)
        from app.dao.tiktok import ensure_schema as ensure_tiktok_schema

        await ensure_tiktok_schema(db)
        await ensure_event_schema(db)
        from app.dao.clan_check import ensure_schema as ensure_clan_check_schema

        await ensure_clan_check_schema(db)
        from app.dao.clan_check_responses import ensure_schema as ensure_clan_check_responses_schema

        await ensure_clan_check_responses_schema(db)
        from app.dao.clan_check_admin import ensure_schema as ensure_clan_check_admin_schema

        await ensure_clan_check_admin_schema(db)

        from app.dao.clan_check_formal import ensure_schema as ensure_clan_check_formal_schema

        await ensure_clan_check_formal_schema(db)
        # Retire the legacy audit exclusions so all current members are checked.
        await db.execute("DROP TABLE IF EXISTS profile_audit_ignored")
        from app.core.config import BOT_OWNER_ID

        # The owner previously had level 4 in `admins` but a default fighter role.
        await db.execute(
            "UPDATE profiles SET role='Лідер' WHERE user_id=?",
            (BOT_OWNER_ID,),
        )
        await db.commit()

    async with aiosqlite.connect(DB_PATH) as db:
        from app.dao.clan_exit import ensure_schema as ensure_clan_exit_schema
        await ensure_clan_exit_schema(db)


async def reserve_rules_reminder(
    chat_id: int,
    cooldown_seconds: int,
) -> bool:
    """Атомарно резервує нагадування про правила, якщо кулдаун минув."""

    now = int(time.time())
    threshold = now - cooldown_seconds
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """
            INSERT INTO rules_reminder_cooldowns (chat_id, last_sent_at)
            VALUES (?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                last_sent_at=excluded.last_sent_at
            WHERE rules_reminder_cooldowns.last_sent_at <= ?
            """,
            (chat_id, now, threshold),
        )
        await db.commit()
        return cursor.rowcount > 0


async def ensure_clan_member(user_id: int, joined_at: int) -> None:
    """Гарантує наявність запису про першого вступу користувача до клану."""

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT OR IGNORE INTO clan_members (user_id, first_joined_at)
            VALUES (?, ?)
            """,
            (user_id, joined_at),
        )
        await db.commit()


async def upsert_call_member(
    user_id: int,
    username: str | None,
    first_name: str | None,
    last_name: str | None,
    last_seen: int,
) -> None:
    """Додає або оновлює учасника для /call і фіксує час останньої активності."""

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO call_members (
                user_id, username, first_name, last_name, is_enabled, last_seen
                )
            VALUES (?, ?, ?, ?, 1, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username=excluded.username,
                first_name=excluded.first_name,
                last_name=excluded.last_name,
                last_seen=excluded.last_seen
            """,
            (user_id, username, first_name, last_name, last_seen),
        )
        await db.commit()


async def get_call_members(limit: int | None = None) -> list[tuple[int, str | None]]:
    """Повертає список активних учасників для /call (за потреби з лімітом)."""

    async with aiosqlite.connect(DB_PATH) as db:
        query = """
        SELECT user_id, username
        FROM call_members
        WHERE is_enabled = 1
        ORDER BY last_seen DESC
        """
        if limit:
            query += f" LIMIT {limit}"

        cursor = await db.execute(query)
        return await cursor.fetchall()


async def add_admin(
    user_id: int,
    first_name: str = "",
    last_name: str = "",
    username: str = "",
) -> None:
    """Додає адміністратора або оновлює його профіль із рівнем за замовчуванням."""

    now = int(time.time())
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO admins (
                user_id, first_name, last_name, username, level, created_at, updated_at
                )
            VALUES (?, ?, ?, ?, 1, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                first_name=excluded.first_name,
                last_name=excluded.last_name,
                username=excluded.username,
                updated_at=excluded.updated_at
            """,
            (user_id, first_name, last_name, username, now, now),
        )
        await db.commit()


async def set_admin_level(user_id: int, level: int) -> bool:
    """Змінює рівень адміністратора та повертає True, якщо запис оновлено."""

    now = int(time.time())
    params = (int(level), now, user_id)
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            "UPDATE admins SET level=?, updated_at=? WHERE user_id=?",
            params,
        )
        await db.commit()
        return cursor.rowcount > 0


async def delete_admin(user_id: int) -> bool:
    """Видаляє адміністратора та повертає True, якщо запис існував."""

    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            "DELETE FROM admins WHERE user_id=?",
            (user_id,),
        )
        await db.commit()
        return cursor.rowcount > 0


async def get_admin_level(user_id: int) -> int:
    """Resolve permissions from the active clan role, never from stale admin rows."""

    from app.core.config import BOT_OWNER_ID

    if int(user_id) == BOT_OWNER_ID:
        return 4

    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """
            SELECT role FROM profiles
            WHERE user_id=? AND COALESCE(status, 'active')='active'
              AND archived_at IS NULL AND deleted_at IS NULL
            """,
            (user_id,),
        )
        row = await cursor.fetchone()
        return {
            "Офіцер": 1,
            "Адміністратор": 2,
            "Заступник": 3,
        }.get(row[0], 0) if row else 0


async def list_admins() -> list[tuple[int, str, str, str, int]]:
    """Return current role holders, excluding obsolete legacy admin entries."""

    from app.core.config import BOT_OWNER_ID

    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """
            SELECT
                a.user_id,
                COALESCE(a.first_name, ''),
                COALESCE(a.last_name, ''),
                COALESCE(a.username, ''),
                CASE
                    WHEN a.user_id=? THEN 4
                    WHEN p.role='Заступник' THEN 3
                    WHEN p.role='Адміністратор' THEN 2
                    WHEN p.role='Офіцер' THEN 1
                    ELSE 0
                END AS effective_level
            FROM admins a
            LEFT JOIN profiles p ON p.user_id=a.user_id
            WHERE a.user_id=? OR (
                p.role IN ('Заступник', 'Адміністратор', 'Офіцер')
                AND COALESCE(p.status, 'active')='active'
                AND p.archived_at IS NULL AND p.deleted_at IS NULL
            )
            ORDER BY effective_level DESC, a.user_id ASC
            """,
            (BOT_OWNER_ID, BOT_OWNER_ID),
        )
        rows = await cursor.fetchall()
        return [(int(r[0]), r[1], r[2], r[3], int(r[4])) for r in rows]


async def update_admin_profile(
    user_id: int,
    first_name: str,
    last_name: str,
    username: str,
) -> bool:
    """Оновлює дані профілю адміністратора та повертає True при успіху."""

    now = int(time.time())
    params = (first_name, last_name, username, now, user_id)
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """
            UPDATE admins
            SET first_name=?, last_name=?, username=?, updated_at=?
            WHERE user_id=?
            """,
            params,
        )
        await db.commit()
        return cursor.rowcount > 0


async def set_chat_setting(chat_id: int, key: str, value: str) -> None:
    """Зберігає або оновлює налаштування чату за ключем."""

    now = int(time.time())
    normalized_chat_id = int(chat_id)

    logger.info(
    "set_chat_setting: db_path=%s chat_id=%s key=%s value_len=%s",
    DB_PATH.resolve(),
    normalized_chat_id,
    key,
    len(value),
    )
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO chat_settings (chat_id, key, value, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(chat_id, key) DO UPDATE SET
                value=excluded.value,
                updated_at=excluded.updated_at
            """,
            (normalized_chat_id, key, value, now),
        )
        await db.commit()


async def get_chat_setting(chat_id: int, key: str) -> str | None:
    """Повертає значення налаштування чату або None, якщо ключ відсутній."""

    normalized_chat_id = int(chat_id)

    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            "SELECT value FROM chat_settings WHERE chat_id=? AND key=?",
            (normalized_chat_id, key),
        )

        row = await cursor.fetchone()

        logger.info(
            "get_chat_setting: db_path=%s chat_id=%s key=%s found=%s",
            DB_PATH.resolve(),
            normalized_chat_id,
            key,
            row is not None,
        )

        return str(row[0]) if row else None


async def find_user_id_by_username_snapshot(username: str) -> int | None:
    """Шукає user_id за збереженим username у таблиці warnings.

    Працює для випадку, коли Telegram API не може резолвнути @username напряму.
    Повертає останній відомий user_id для цього username, якщо він є в історії варнів.
    """
    username = username.lstrip("@")
    async with aiosqlite.connect(DB_PATH) as db:
        await _ensure_warnings_schema(db)
        cur = await db.execute(
            """
            SELECT user_id
            FROM warnings
            WHERE user_username_snapshot = ? COLLATE NOCASE
            ORDER BY issued_at DESC
            LIMIT 1
            """,
            (username,),
        )
        row = await cur.fetchone()
        return int(row[0]) if row else None


async def find_user_by_username(
    username: str,
) -> (
    tuple[
        int,
        str | None,
        str | None,
        str | None,
    ]
    | None
):
    """Шукає користувача по username в локальній БД.

    Джерела (в пріоритеті):
    1) call_members (бот "чув" в чаті)
    2) admins (якщо ведете профілі адмінів)
    3) warnings.user_username_snapshot (якщо вже були варни)

    Повертає:
        (user_id, first_name, last_name, username) або None
    """

    username = username.lstrip("@")
    if not username:
        return None

    async with aiosqlite.connect(DB_PATH) as db:
        await _ensure_warnings_schema(db)

        # 1) call_members — основне джерело
        cur = await db.execute(
            """
            SELECT user_id, first_name, last_name, username
            FROM call_members
            WHERE username = ? COLLATE NOCASE
            ORDER BY last_seen DESC
            LIMIT 1
            """,
            (username,),
        )
        row = await cur.fetchone()
        if row:
            return int(row[0]), row[1], row[2], row[3]

        # 2) admins — якщо username є в таблиці адмінів
        cur = await db.execute(
            """
            SELECT user_id, first_name, last_name, username
            FROM admins
            WHERE username = ? COLLATE NOCASE
            LIMIT 1
            """,
            (username,),
        )
        row = await cur.fetchone()
        if row:
            return int(row[0]), row[1], row[2], row[3]

        # 3) warnings snapshot — якщо були варни раніше
        cur = await db.execute(
            """
            SELECT user_id, NULL, NULL, user_username_snapshot
            FROM warnings
            WHERE user_username_snapshot = ? COLLATE NOCASE
            ORDER BY issued_at DESC
            LIMIT 1
            """,
            (username,),
        )
        row = await cur.fetchone()
        if row:
            return int(row[0]), None, None, row[3]

        return None


def _candidate_from_row(row: tuple) -> dict | None:
    if row is None:
        return None
    return {
        "user_id": int(row[0]),
        "reception_chat_id": int(row[1]),
        "status": str(row[2]),
        "created_at": int(row[3]),
        "review_due_at": int(row[4]),
        "wait_count": int(row[5]),
        "last_buttons_msg_id": row[6],
        "reviewed_by": row[7],
        "reviewed_at": row[8],
        "invite_link": row[9],
        "invite_message_id": row[10],
        "rules_status": str(row[11]),
        "rules_first_message_id": row[12],
        "rules_message_id": row[13],
        "rules_responded_at": row[14],
        "rules_block_message_id": row[15],
    }


async def upsert_candidate_on_join(
    user_id: int,
    reception_chat_id: int,
    review_due_at: int,
) -> None:
    now = int(time.time())
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO candidates (
                user_id,
                reception_chat_id,
                status,
                created_at,
                review_due_at,
                wait_count,
                last_buttons_msg_id,
                reviewed_by,
                reviewed_at,
                invite_link,
                invite_message_id
                , rules_status, rules_first_message_id, rules_message_id,
                rules_responded_at, rules_block_message_id
            )
            VALUES (?, ?, 'candidate', ?, ?, 0, NULL, NULL, NULL, NULL, NULL,
                    'not_sent', NULL, NULL, NULL, NULL)
            ON CONFLICT(user_id, reception_chat_id) DO UPDATE SET
                status='candidate',
                created_at=excluded.created_at,
                review_due_at=excluded.review_due_at,
                wait_count=0,
                last_buttons_msg_id=NULL,
                reviewed_by=NULL,
                reviewed_at=NULL,
                invite_link=NULL,
                invite_message_id=NULL
                , rules_status='not_sent', rules_first_message_id=NULL,
                rules_message_id=NULL, rules_responded_at=NULL,
                rules_block_message_id=NULL
            """,
            (user_id, reception_chat_id, now, review_due_at),
        )
        await db.commit()


async def get_candidate(user_id: int, reception_chat_id: int) -> dict | None:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """
            SELECT
                user_id,
                reception_chat_id,
                status,
                created_at,
                review_due_at,
                wait_count,
                last_buttons_msg_id,
                reviewed_by,
                reviewed_at,
                invite_link,
                invite_message_id
                , rules_status, rules_first_message_id, rules_message_id,
                rules_responded_at, rules_block_message_id
            FROM candidates
            WHERE user_id=? AND reception_chat_id=?
            """,
            (user_id, reception_chat_id),
        )
        row = await cur.fetchone()
        return _candidate_from_row(row)


async def list_active_candidate_ids(reception_chat_id: int) -> list[int]:
    """Return candidate records needing reconciliation with live membership."""
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """SELECT user_id FROM candidates
               WHERE reception_chat_id=? AND status IN ('candidate', 'wait', 'invited')""",
            (reception_chat_id,),
        )
        return [int(row[0]) for row in await cursor.fetchall()]


async def get_candidate_in_any_chat(user_id: int) -> dict | None:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """
            SELECT
                user_id,
                reception_chat_id,
                status,
                created_at,
                review_due_at,
                wait_count,
                last_buttons_msg_id,
                reviewed_by,
                reviewed_at,
                invite_link,
                invite_message_id
                , rules_status, rules_first_message_id, rules_message_id,
                rules_responded_at, rules_block_message_id
            FROM candidates
            WHERE user_id=?
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (user_id,),
        )
        row = await cur.fetchone()
        return _candidate_from_row(row)


async def reserve_candidate_rules(
    user_id: int, reception_chat_id: int, first_message_id: int
) -> bool:
    """Атомарно резервує перше надсилання правил активному кандидату."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """
            UPDATE candidates
            SET rules_status='pending', rules_first_message_id=?
            WHERE user_id=? AND reception_chat_id=?
              AND status IN ('candidate', 'wait') AND rules_status='not_sent'
            """,
            (first_message_id, user_id, reception_chat_id),
        )
        await db.commit()
        return cur.rowcount > 0


async def finish_candidate_rules_send(
    user_id: int, reception_chat_id: int, message_id: int
) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE candidates SET rules_message_id=? WHERE user_id=? AND reception_chat_id=? AND rules_status='pending'",
            (message_id, user_id, reception_chat_id),
        )
        await db.commit()


async def release_candidate_rules_reservation(
    user_id: int, reception_chat_id: int
) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """UPDATE candidates SET rules_status='not_sent', rules_first_message_id=NULL
               WHERE user_id=? AND reception_chat_id=? AND rules_status='pending'
                 AND rules_message_id IS NULL""",
            (user_id, reception_chat_id),
        )
        await db.commit()


async def answer_candidate_rules(
    user_id: int, reception_chat_id: int, answer: str, responded_at: int
) -> bool:
    """Одноразово записує відповідь лише на актуальний pending-договір."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """UPDATE candidates SET rules_status=?, rules_responded_at=?
               WHERE user_id=? AND reception_chat_id=? AND rules_status='pending'""",
            (answer, responded_at, user_id, reception_chat_id),
        )
        await db.commit()
        return cur.rowcount > 0


async def reset_candidate_rules(user_id: int, reception_chat_id: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """UPDATE candidates
               SET rules_status='pending', rules_message_id=NULL, rules_responded_at=NULL
               WHERE user_id=? AND reception_chat_id=? AND status IN ('candidate', 'wait')""",
            (user_id, reception_chat_id),
        )
        await db.commit()
        return cur.rowcount > 0


async def set_candidate_rules_block_message(
    user_id: int, reception_chat_id: int, message_id: int | None
) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE candidates SET rules_block_message_id=? WHERE user_id=? AND reception_chat_id=?",
            (message_id, user_id, reception_chat_id),
        )
        await db.commit()


async def update_candidate_status(
    user_id: int,
    reception_chat_id: int,
    status: str,
    reviewed_by: int | None = None,
    reviewed_at: int | None = None,
    invite_link: str | None = None,
) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            UPDATE candidates
            SET status=?,
                reviewed_by=COALESCE(?, reviewed_by),
                reviewed_at=COALESCE(?, reviewed_at),
                invite_link=COALESCE(?, invite_link)
            WHERE user_id=? AND reception_chat_id=?
            """,
            (status, reviewed_by, reviewed_at, invite_link, user_id, reception_chat_id),
        )
        await db.commit()


async def postpone_candidate_review(
    user_id: int,
    reception_chat_id: int,
    review_due_at: int,
) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            UPDATE candidates
            SET review_due_at=?, wait_count=wait_count+1
            WHERE user_id=? AND reception_chat_id=?
            """,
            (review_due_at, user_id, reception_chat_id),
        )
        await db.commit()


async def set_candidate_buttons_message(
    user_id: int,
    reception_chat_id: int,
    message_id: int | None,
) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            UPDATE candidates
            SET last_buttons_msg_id=?
            WHERE user_id=? AND reception_chat_id=?
            """,
            (message_id, user_id, reception_chat_id),
        )
        await db.commit()


async def set_candidate_invite_message(
    user_id: int,
    reception_chat_id: int,
    message_id: int | None,
) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            UPDATE candidates
            SET invite_message_id=?
            WHERE user_id=? AND reception_chat_id=?
            """,
            (message_id, user_id, reception_chat_id),
        )
        await db.commit()


async def get_candidate_invite_message(
    user_id: int,
    reception_chat_id: int,
) -> int | None:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """
            SELECT invite_message_id
            FROM candidates
            WHERE user_id=? AND reception_chat_id=?
            """,
            (user_id, reception_chat_id),
        )
        row = await cur.fetchone()
        if not row or row[0] is None:
            return None
        return int(row[0])


async def schedule_task(
    task_type: str,
    run_at: int,
    chat_id: int | None = None,
    user_id: int | None = None,
    payload_json: str | None = None,
    *,
    dedupe_key: str | None = None,
    max_attempts: int = 4,
) -> int:
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")

    now = int(time.time())
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """
            INSERT INTO scheduled_tasks (
                task_type,
                run_at,
                status,
                chat_id,
                user_id,
                payload_json,
                tries,
                dedupe_key,
                locked_at,
                max_attempts,
                created_at,
                updated_at
            )
            VALUES (?, ?, 'pending', ?, ?, ?, 0, ?, NULL, ?, ?, ?)
            ON CONFLICT(dedupe_key) WHERE dedupe_key IS NOT NULL DO NOTHING
            """,
            (
                task_type,
                run_at,
                chat_id,
                user_id,
                payload_json,
                dedupe_key,
                max_attempts,
                now,
                now,
            ),
        )
        if cur.rowcount == 0:
            existing = await db.execute(
                "SELECT id FROM scheduled_tasks WHERE dedupe_key=?",
                (dedupe_key,),
            )
            row = await existing.fetchone()
            if row is None:
                raise RuntimeError("deduplicated task disappeared before lookup")
            task_id = int(row[0])
        else:
            task_id = int(cur.lastrowid)
        await db.commit()
        return task_id


async def ensure_periodic_task(
    task_type: str, run_at: int, *, include_running: bool = True
) -> int:
    """Keep an existing due time, or atomically repair a missing periodic job."""
    now = int(time.time())
    states = ("pending", "running") if include_running else ("pending",)
    placeholders = ",".join("?" for _ in states)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            f"SELECT id FROM scheduled_tasks WHERE task_type=? "
            f"AND status IN ({placeholders}) ORDER BY run_at, id LIMIT 1",
            (task_type, *states),
        )
        row = await cur.fetchone()
        if row:
            await db.commit()
            return int(row[0])
        cur = await db.execute(
            """INSERT INTO scheduled_tasks
               (task_type, run_at, status, tries, max_attempts, created_at, updated_at)
               VALUES (?, ?, 'pending', 0, 4, ?, ?)""",
            (task_type, run_at, now, now),
        )
        await db.commit()
        return int(cur.lastrowid)


async def cancel_pending_tasks(
    task_type: str,
    chat_id: int | None = None,
    user_id: int | None = None,
) -> int:
    conditions = ["task_type=?", "status='pending'"]
    params: list[int | str] = [task_type]
    if chat_id is not None:
        conditions.append("chat_id=?")
        params.append(chat_id)
    if user_id is not None:
        conditions.append("user_id=?")
        params.append(user_id)

    now = int(time.time())
    query = f"""
        UPDATE scheduled_tasks
        SET status='cancelled', updated_at=?
        WHERE {' AND '.join(conditions)}
    """
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(query, (now, *params))
        await db.commit()
        return cur.rowcount


async def fetch_due_tasks(limit: int = 20) -> list[dict]:
    now = int(time.time())
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """
            SELECT
                id, task_type, run_at, status, chat_id, user_id,
                payload_json, tries, dedupe_key, locked_at, max_attempts
            FROM scheduled_tasks
            WHERE status='pending' AND run_at<=?
            ORDER BY run_at ASC, id ASC
            LIMIT ?
            """,
            (now, limit),
        )
        rows = await cur.fetchall()

    return [
        {
            "id": int(row[0]),
            "task_type": str(row[1]),
            "run_at": int(row[2]),
            "status": str(row[3]),
            "chat_id": row[4],
            "user_id": row[5],
            "payload_json": row[6],
            "tries": int(row[7]),
            "dedupe_key": row[8],
            "locked_at": row[9],
            "max_attempts": int(row[10]),
        }
        for row in rows
    ]


async def mark_task_running(task_id: int) -> bool:
    now = int(time.time())
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """
            UPDATE scheduled_tasks
            SET status='running', locked_at=?, updated_at=?
            WHERE id=? AND status='pending'
            """,
            (now, now, task_id),
        )
        await db.commit()
        return cur.rowcount > 0


async def mark_task_done(task_id: int) -> None:
    now = int(time.time())
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            UPDATE scheduled_tasks
            SET status='done', locked_at=NULL, updated_at=?
            WHERE id=? AND status='running'
            """,
            (now, task_id),
        )
        await db.commit()


async def mark_task_failed(task_id: int, error_text: str) -> None:
    now = int(time.time())
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            UPDATE scheduled_tasks
            SET
                tries=tries+1,
                status=CASE
                    WHEN tries+1 < max_attempts THEN 'pending'
                    ELSE 'failed'
                END,
                run_at=CASE
                    WHEN tries+1 < max_attempts THEN ? + (30 * (tries+1))
                    ELSE run_at
                END,
                locked_at=NULL,
                last_error=?,
                updated_at=?
            WHERE id=? AND status='running'
            """,
            (now, error_text[:1000], now, task_id),
        )
        await db.commit()


async def recover_stale_running_tasks(
    lease_seconds: int = 5 * 60,
    *,
    now: int | None = None,
) -> dict[str, int]:
    """Return expired running jobs to pending or fail exhausted jobs."""

    if lease_seconds < 1:
        raise ValueError("lease_seconds must be positive")

    current = int(time.time()) if now is None else int(now)
    stale_before = current - lease_seconds
    async with aiosqlite.connect(DB_PATH) as db:
        pending = await db.execute(
            """
            UPDATE scheduled_tasks
            SET
                tries=tries+1,
                status='pending',
                locked_at=NULL,
                run_at=MIN(run_at, ?),
                last_error='worker lease expired',
                updated_at=?
            WHERE status='running'
              AND COALESCE(locked_at, updated_at) <= ?
              AND tries+1 < max_attempts
            """,
            (current, current, stale_before),
        )
        failed = await db.execute(
            """
            UPDATE scheduled_tasks
            SET
                tries=tries+1,
                status='failed',
                locked_at=NULL,
                last_error='worker lease expired; attempts exhausted',
                updated_at=?
            WHERE status='running'
              AND COALESCE(locked_at, updated_at) <= ?
              AND tries+1 >= max_attempts
            """,
            (current, stale_before),
        )
        await db.commit()
        return {"recovered": pending.rowcount, "failed": failed.rowcount}

async def increment_daily_talk_activity(
    chat_id: int,
    user_id: int,
    activity_date: str,
    username: str | None,
    full_name: str | None,
) -> None:
    """Збільшує денний лічильник активності користувача в чаті."""

    updated_at = datetime.now(timezone.utc).isoformat()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO daily_talk_activity (
                chat_id, user_id, activity_date, message_count, username, full_name, updated_at
            )
            VALUES (?, ?, ?, 1, ?, ?, ?)
            ON CONFLICT(chat_id, user_id, activity_date) DO UPDATE SET
                message_count=message_count + 1,
                username=excluded.username,
                full_name=excluded.full_name,
                updated_at=excluded.updated_at
            """,
            (chat_id, user_id, activity_date, username, full_name, updated_at),
        )
        await db.commit()


async def get_daily_talk_top(
    chat_id: int,
    activity_date: str,
    limit: int = 7,
) -> list[dict]:
    """Повертає топ активних користувачів за день."""

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            """
            SELECT chat_id, user_id, activity_date, message_count, username, full_name
            FROM daily_talk_activity
            WHERE chat_id=? AND activity_date=? AND message_count > 0
            ORDER BY message_count DESC, user_id ASC
            LIMIT ?
            """,
            (chat_id, activity_date, limit),
        )
        return [dict(row) for row in await cur.fetchall()]


async def get_talk_record_before(
    chat_id: int,
    before_date: str | None = None,
) -> dict | None:
    """Повертає історичний рекорд активності до вказаної дати або за весь час."""

    conditions = ["chat_id=?", "message_count > 0"]
    params: list[int | str] = [chat_id]
    if before_date is not None:
        conditions.append("activity_date < ?")
        params.append(before_date)

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            f"""
            SELECT chat_id, user_id, activity_date, message_count, username, full_name
            FROM daily_talk_activity
            WHERE {' AND '.join(conditions)}
            ORDER BY message_count DESC, activity_date ASC, user_id ASC
            LIMIT 1
            """,
            params,
        )
        row = await cur.fetchone()
        return dict(row) if row else None
