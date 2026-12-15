from __future__ import annotations

import asyncio
import json
import math
import os
import random
import re
import shutil
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import aiosqlite
import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv


# ============================================================
# 1) 기본 설정
# ============================================================
load_dotenv(Path(__file__).resolve().with_name(".env"))

# ============================================================
# 봇 토큰 설정
# main.py와 같은 폴더에 .env 파일을 만들고 아래 형식으로 저장하세요.
# DISCORD_TOKEN=새로_발급받은_봇_토큰
# BOT_DATA_DIR=/영구저장소/경로  (호스팅 서비스의 영구 볼륨을 쓰는 경우 지정)
# .env 파일은 GitHub에 올리지 마세요.
# ============================================================
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "").strip()

# 설정과 게임 데이터는 코드 파일과 분리된 고정 데이터 폴더에 저장합니다.
# bot.py를 새 버전으로 교체해도 이 폴더와 SQLite 파일을 유지하면 설정이 보존됩니다.
# 호스팅 서비스에서 영구 볼륨을 제공한다면 BOT_DATA_DIR을 그 볼륨 경로로 지정하세요.
BOT_DATA_DIR = Path(
    os.getenv("BOT_DATA_DIR", str(Path.home() / ".usagi_bot_data"))
).expanduser().resolve()
BOT_DATA_DIR.mkdir(parents=True, exist_ok=True)

LEGACY_APP_DIR = Path(__file__).resolve().parent


def resolve_persistent_db_path(env_name: str, filename: str) -> str:
    configured = os.getenv(env_name, "").strip()
    if configured:
        target = Path(configured).expanduser().resolve()
    else:
        target = (BOT_DATA_DIR / filename).resolve()

    # 이전 버전에서 bot.py와 같은 폴더에 만들던 DB가 있으면 최초 1회 자동 이전합니다.
    legacy = (LEGACY_APP_DIR / filename).resolve()
    if not target.exists() and legacy.exists() and legacy != target:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(legacy, target)
        for suffix in ("-wal", "-shm"):
            legacy_sidecar = Path(str(legacy) + suffix)
            if legacy_sidecar.exists():
                shutil.copy2(legacy_sidecar, Path(str(target) + suffix))
        print(f"기존 데이터베이스를 영구 데이터 폴더로 이전했어요: {target}")

    return str(target)


DB_PATH = resolve_persistent_db_path("DB_PATH", "bot_data.sqlite3")

# 채널·카테고리·역할 ID는 코드에 고정하지 않고 서버별 설정 명령어로 저장합니다.
VOICE_PANEL_DESCRIPTION = "통화방이 필요하신가요? 아래 버튼을 눌러 새 방을 만들 수 있어요."
VOICE_PANEL_READY_GUILDS: set[int] = set()

# Windows에는 시간대 데이터가 없는 경우가 있어서, 없으면 한국 시간(UTC+9)으로 대체합니다.
try:
    KST = ZoneInfo("Asia/Seoul")
except ZoneInfoNotFoundError:
    KST = timezone(timedelta(hours=9))
UTC = timezone.utc

EXP_SHOP_ITEMS = [
    (1_000, 100, "100 EXP"),
    (5_000, 500, "500 EXP"),
    (10_000, 1_000, "1,000 EXP"),
    (100_000, 10_000, "10,000 EXP"),
    (1_000_000, 100_000, "100,000 EXP"),
]

# EXP 2배 상품: 가격(엔)과 지속 시간(초). 채팅·음성·출석으로 받는 EXP에만 적용되고, EXP 구매에는 적용되지 않아요.
EXP_BOOST_PRICE = 50_000
EXP_BOOST_SECONDS = 60 * 60

# 역할별 추가 EXP: 채팅·음성 보상에 더해져요. 똥은 0, 위로 갈수록 5씩 늘어요.
# 역할 이름에서 한글만 뽑아(예: "💩 | 똥" → "똥") 아래 이름과 정확히 같을 때만 적용해요.
ROLE_EXP_BONUS_ORDER = [
    "똥", "설사", "배탈", "개똥", "소똥", "말똥", "화장실", "뚫어뻥", "변비", "공중화장실",
]
ROLE_EXP_BONUS = {name: index * 5 for index, name in enumerate(ROLE_EXP_BONUS_ORDER)}

# 출석 보상 / 제초하기 / 레벨 설정
ATTENDANCE_COINS = 1_000
ATTENDANCE_EXP = 50
ATTENDANCE_COOLDOWN_SECONDS = 12 * 60 * 60
WORK_COOLDOWN_SECONDS = 30 * 60
# 제초하기로 벌 수 있는 엔의 범위
WORK_MIN_COINS = 10_000
WORK_MAX_COINS = 50_000


def required_exp(level: int) -> int:
    """현재 레벨에서 다음 레벨로 올라가는 데 필요한 EXP.

    레벨 0 -> 100 EXP, 레벨 1 -> 250 EXP, 레벨 2 -> 400 EXP...
    """
    return 100 + (150 * max(0, level))


def format_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}시간 {minutes}분"
    if minutes:
        return f"{minutes}분 {secs}초"
    return f"{secs}초"


def make_embed(title: str, description: str = "", color: discord.Color | None = None) -> discord.Embed:
    return discord.Embed(
        title=title,
        description=description,
        color=color or discord.Color.from_rgb(90, 160, 210),
        timestamp=datetime.now(UTC),
    )


# ============================================================
# 2) 데이터베이스
# ============================================================
DB: aiosqlite.Connection | None = None
QUIZ_LOCK = asyncio.Lock()
ATTENDANCE_REWARD_LOCK = asyncio.Lock()

# 초대 링크별 사용 횟수를 캐시해 입장 시 초대한 사람을 확인합니다.
INVITE_CACHE: dict[int, dict[str, int]] = {}
INVITE_LOCKS: dict[int, asyncio.Lock] = {}
INVITE_PENDING: dict[int, list[discord.Invite]] = {}


async def init_db() -> None:
    global DB
    db_file = Path(DB_PATH)
    db_file.parent.mkdir(parents=True, exist_ok=True)
    DB = await aiosqlite.connect(str(db_file))
    DB.row_factory = aiosqlite.Row
    await DB.execute("PRAGMA journal_mode=WAL")
    await DB.execute("PRAGMA foreign_keys=ON")

    await DB.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            coins INTEGER NOT NULL DEFAULT 0,
            exp INTEGER NOT NULL DEFAULT 0,
            level INTEGER NOT NULL DEFAULT 0,
            total_attendance INTEGER NOT NULL DEFAULT 0,
            streak INTEGER NOT NULL DEFAULT 0,
            last_attendance REAL,
            last_work REAL,
            warnings INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (guild_id, user_id)
        )
        """
    )
    await DB.execute(
        """
        CREATE TABLE IF NOT EXISTS guild_settings (
            guild_id INTEGER PRIMARY KEY,
            punishments TEXT NOT NULL,
            levelup_message TEXT NOT NULL,
            admin_role_id INTEGER,
            voice_panel_channel_id INTEGER,
            voice_category_id INTEGER,
            warning_log_channel_id INTEGER,
            warning_remove_log_channel_id INTEGER,
            levelup_channel_id INTEGER,
            ticket_report_category_id INTEGER,
            ticket_inquiry_category_id INTEGER,
            ticket_bug_category_id INTEGER,
            ticket_admin_role_id INTEGER,
            verification_channel_id INTEGER,
            default_role_id INTEGER,
            gamble_delay_seconds INTEGER,
            join_log_channel_id INTEGER,
            leave_log_channel_id INTEGER,
            attendance_channel_id INTEGER,
            general_channel_id INTEGER,
            chat_log_channel_id INTEGER
        )
        """
    )
    # 역할 상점 상품은 서버별로 저장합니다. bot.py를 교체해도 목록과 가격이 유지됩니다.
    await DB.execute(
        """
        CREATE TABLE IF NOT EXISTS role_shop_items (
            guild_id INTEGER NOT NULL,
            role_id INTEGER NOT NULL,
            price INTEGER NOT NULL,
            PRIMARY KEY (guild_id, role_id)
        )
        """
    )
    # 초대 집계: 초대받은 사람 한 명당 서버별 기록 한 건을 보관합니다.
    await DB.execute(
        """
        CREATE TABLE IF NOT EXISTS invite_tracking (
            guild_id INTEGER NOT NULL,
            invitee_id INTEGER NOT NULL,
            inviter_id INTEGER,
            invite_code TEXT,
            joined_at TEXT NOT NULL,
            is_active INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY (guild_id, invitee_id)
        )
        """
    )
    await DB.execute(
        "CREATE INDEX IF NOT EXISTS idx_invite_tracking_inviter "
        "ON invite_tracking (guild_id, inviter_id)"
    )

    # 처벌 규칙은 기본값 없이 비워 둡니다. 구버전 문자열 형식의 처벌값은
    # 새 형식 검사에서 적용되지 않으며, /처벌설정으로 새로 지정한 값만 적용됩니다.

    # 기존 bot_data.sqlite3에도 서버 설정 컬럼을 추가해 데이터를 유지합니다.
    async with DB.execute("PRAGMA table_info(guild_settings)") as cursor:
        guild_settings_columns = {str(row["name"]) for row in await cursor.fetchall()}
    for column_name, column_type in {
        "admin_role_id": "INTEGER",
        "voice_panel_channel_id": "INTEGER",
        "voice_category_id": "INTEGER",
        "warning_log_channel_id": "INTEGER",
        "warning_remove_log_channel_id": "INTEGER",
        "levelup_channel_id": "INTEGER",
        "ticket_report_category_id": "INTEGER",
        "ticket_inquiry_category_id": "INTEGER",
        "ticket_bug_category_id": "INTEGER",
        "ticket_admin_role_id": "INTEGER",
        "verification_channel_id": "INTEGER",
        "default_role_id": "INTEGER",
        "gamble_delay_seconds": "INTEGER",
        "join_log_channel_id": "INTEGER",
        "leave_log_channel_id": "INTEGER",
        "attendance_channel_id": "INTEGER",
        "general_channel_id": "INTEGER",
        "general_channel_ids": "TEXT",
        "chat_log_channel_id": "INTEGER",
        "chat_exp_amount": "INTEGER",
        "voice_exp_interval_seconds": "INTEGER",
        "voice_exp_amount": "INTEGER",
    }.items():
        if column_name not in guild_settings_columns:
            await DB.execute(
                f"ALTER TABLE guild_settings ADD COLUMN {column_name} {column_type}"
            )

    await DB.execute(
        """
        CREATE TABLE IF NOT EXISTS warning_history (
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            warning_number INTEGER NOT NULL,
            reason TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (guild_id, user_id, warning_number)
        )
        """
    )
    # 회수된 경고와 현재 유효한 경고를 구분합니다.
    async with DB.execute("PRAGMA table_info(warning_history)") as cursor:
        warning_history_columns = {str(row["name"]) for row in await cursor.fetchall()}
    if "is_active" not in warning_history_columns:
        await DB.execute(
            "ALTER TABLE warning_history ADD COLUMN is_active INTEGER NOT NULL DEFAULT 1"
        )
    if "moderator_id" not in warning_history_columns:
        await DB.execute("ALTER TABLE warning_history ADD COLUMN moderator_id INTEGER")
    if "moderator_name" not in warning_history_columns:
        await DB.execute(
            "ALTER TABLE warning_history ADD COLUMN moderator_name TEXT NOT NULL DEFAULT '기존 기록'"
        )

    # 서버별 자동 모더레이션: 욕설 목록과 행동별 자동 처벌 설정을 저장합니다.
    await DB.execute(
        """
        CREATE TABLE IF NOT EXISTS automod_bad_words (
            guild_id INTEGER NOT NULL,
            word TEXT NOT NULL,
            added_by INTEGER,
            created_at TEXT NOT NULL,
            PRIMARY KEY (guild_id, word)
        )
        """
    )
    await DB.execute(
        """
        CREATE TABLE IF NOT EXISTS automod_rules (
            guild_id INTEGER NOT NULL,
            behavior TEXT NOT NULL,
            action_json TEXT NOT NULL,
            PRIMARY KEY (guild_id, behavior)
        )
        """
    )

    # 서버 공통 출석 보상 설정: 유저별 설정 없이 조건에 도달한 모든 유저에게 적용합니다.
    await DB.execute(
        """
        CREATE TABLE IF NOT EXISTS attendance_reward_configs (
            guild_id INTEGER NOT NULL,
            attendance_type TEXT NOT NULL,
            threshold INTEGER NOT NULL,
            reward_type TEXT NOT NULL,
            reward_value TEXT NOT NULL,
            PRIMARY KEY (guild_id, attendance_type, threshold)
        )
        """
    )
    # 각 유저가 해당 보상을 이미 받았는지 기록하여 중복 지급을 방지합니다.
    await DB.execute(
        """
        CREATE TABLE IF NOT EXISTS attendance_reward_claims (
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            attendance_type TEXT NOT NULL,
            threshold INTEGER NOT NULL,
            claimed_at TEXT NOT NULL,
            PRIMARY KEY (guild_id, user_id, attendance_type, threshold)
        )
        """
    )
    await DB.execute(
        """
        CREATE TABLE IF NOT EXISTS bot_data_migrations (
            migration_key TEXT PRIMARY KEY,
            applied_at TEXT NOT NULL
        )
        """
    )
    # 채널별 자동 임베드 메시지 설정은 서버/채널 조합으로 영구 저장합니다.
    await DB.execute(
        """
        CREATE TABLE IF NOT EXISTS auto_chat_settings (
            guild_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            content TEXT NOT NULL DEFAULT '',
            interval_seconds INTEGER NOT NULL DEFAULT 3600,
            next_send_at REAL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (guild_id, channel_id)
        )
        """
    )

    # 구버전에는 회수 이력이 별도로 없었으므로, 당시 누적 경고 수만큼
    # 오래된 경고를 유효 상태로 남기고 나머지는 회수된 기록으로 처리합니다.
    async with DB.execute(
        "SELECT 1 FROM bot_data_migrations WHERE migration_key=?",
        ("warning_active_state_v1",),
    ) as cursor:
        warning_migration_done = await cursor.fetchone()
    if warning_migration_done is None:
        await DB.execute("UPDATE warning_history SET is_active=0")
        async with DB.execute(
            "SELECT guild_id, user_id, warnings FROM users WHERE warnings > 0"
        ) as cursor:
            warning_users = await cursor.fetchall()
        for warning_user in warning_users:
            current_warnings = max(0, int(warning_user["warnings"] or 0))
            if current_warnings:
                await DB.execute(
                    """
                    UPDATE warning_history SET is_active=1
                    WHERE rowid IN (
                        SELECT rowid FROM warning_history
                        WHERE guild_id=? AND user_id=?
                        ORDER BY warning_number ASC LIMIT ?
                    )
                    """,
                    (
                        warning_user["guild_id"],
                        warning_user["user_id"],
                        current_warnings,
                    ),
                )
        await DB.execute(
            "INSERT INTO bot_data_migrations (migration_key, applied_at) VALUES (?, ?)",
            ("warning_active_state_v1", datetime.now(UTC).isoformat()),
        )

    await DB.execute(
        """
        CREATE TABLE IF NOT EXISTS ticket_settings (
            guild_id INTEGER PRIMARY KEY,
            welcome_message TEXT NOT NULL
        )
        """
    )
    await DB.execute(
        """
        CREATE TABLE IF NOT EXISTS ticket_call_cooldowns (
            channel_id INTEGER PRIMARY KEY,
            last_called_at REAL NOT NULL DEFAULT 0
        )
        """
    )
    await DB.execute(
        """
        CREATE TABLE IF NOT EXISTS bot_panels (
            panel_key TEXT PRIMARY KEY,
            message_id INTEGER NOT NULL
        )
        """
    )
    # 통화방 생성자 기록: 패널의 '통화방 삭제' 버튼이 본인이 만든 방만 지우도록 사용합니다.
    await DB.execute(
        """
        CREATE TABLE IF NOT EXISTS voice_rooms (
            channel_id INTEGER PRIMARY KEY,
            guild_id INTEGER NOT NULL,
            owner_id INTEGER NOT NULL
        )
        """
    )
    # 랭킹 통계: 봇 명령어 사용 횟수, 일반 채팅 수, 토벌 퀴즈 응답 수
    await DB.execute(
        """
        CREATE TABLE IF NOT EXISTS bot_usage_stats (
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            uses INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (guild_id, user_id)
        )
        """
    )
    await DB.execute(
        """
        CREATE TABLE IF NOT EXISTS chat_stats (
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            messages INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (guild_id, user_id)
        )
        """
    )
    await DB.execute(
        """
        CREATE TABLE IF NOT EXISTS quiz_stats (
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            answered INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (guild_id, user_id)
        )
        """
    )
    # 토벌은 사용자별 하루 50문제까지 가능하며, 같은 서버에서 이미 출제한 문제는 다시 주지 않습니다.
    await DB.execute(
        """
        CREATE TABLE IF NOT EXISTS quiz_daily_limits (
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            usage_date TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (guild_id, user_id, usage_date)
        )
        """
    )
    await DB.execute(
        """
        CREATE TABLE IF NOT EXISTS quiz_seen_questions (
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            question TEXT NOT NULL,
            used_at TEXT NOT NULL,
            PRIMARY KEY (guild_id, user_id, question)
        )
        """
    )
    # 라멘 효과: 구매자의 엔 획득 2배 종료 시각(Unix timestamp)을 저장합니다.
    await DB.execute(
        """
        CREATE TABLE IF NOT EXISTS money_boosts (
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            expires_at REAL NOT NULL,
            PRIMARY KEY (guild_id, user_id)
        )
        """
    )
    # EXP 2배 효과: 구매자의 효과 종료 시각(Unix timestamp)을 저장합니다.
    await DB.execute(
        """
        CREATE TABLE IF NOT EXISTS exp_boosts (
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            expires_at REAL NOT NULL,
            PRIMARY KEY (guild_id, user_id)
        )
        """
    )
    # 음성 채널 EXP: 아직 보상으로 바뀌지 않은 누적 체류 시간(초)을 저장합니다.
    await DB.execute(
        """
        CREATE TABLE IF NOT EXISTS voice_time (
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            seconds REAL NOT NULL DEFAULT 0,
            PRIMARY KEY (guild_id, user_id)
        )
        """
    )
    await DB.execute(
        """
        CREATE TABLE IF NOT EXISTS events (
            event_id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL DEFAULT 0,
            prize TEXT NOT NULL,
            winner_count INTEGER NOT NULL,
            host_id INTEGER NOT NULL,
            ends_at REAL NOT NULL,
            entry_fee INTEGER NOT NULL DEFAULT 0,
            active INTEGER NOT NULL DEFAULT 1,
            reward_type TEXT NOT NULL DEFAULT 'coins',
            entry_fee_type TEXT NOT NULL DEFAULT 'coins'
        )
        """
    )
    # 기존 이벤트 DB도 유지하면서 보상/참가비 재화 종류 컬럼을 추가합니다.
    async with DB.execute("PRAGMA table_info(events)") as cursor:
        event_columns = {str(row["name"]) for row in await cursor.fetchall()}
    if "reward_type" not in event_columns:
        await DB.execute("ALTER TABLE events ADD COLUMN reward_type TEXT NOT NULL DEFAULT 'coins'")
    if "entry_fee_type" not in event_columns:
        await DB.execute("ALTER TABLE events ADD COLUMN entry_fee_type TEXT NOT NULL DEFAULT 'coins'")
    await DB.execute(
        """
        CREATE TABLE IF NOT EXISTS event_participants (
            event_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            joined_at REAL NOT NULL,
            PRIMARY KEY (event_id, user_id),
            FOREIGN KEY (event_id) REFERENCES events(event_id) ON DELETE CASCADE
        )
        """
    )
    await DB.commit()


DEFAULT_TICKET_WELCOME_MESSAGE = (
    "안녕하세요, {user}님! **{ticket_type}** 티켓이 열렸어요.\n"
    "어떤 일로 찾아 주셨나요? 내용을 남겨 주시면 운영진이 확인할게요."
)


async def get_ticket_welcome_message(guild_id: int) -> str:
    assert DB is not None
    await DB.execute(
        "INSERT OR IGNORE INTO ticket_settings (guild_id, welcome_message) VALUES (?, ?)",
        (guild_id, DEFAULT_TICKET_WELCOME_MESSAGE),
    )
    await DB.commit()
    async with DB.execute(
        "SELECT welcome_message FROM ticket_settings WHERE guild_id=?",
        (guild_id,),
    ) as cursor:
        row = await cursor.fetchone()
    return str(row["welcome_message"]) if row else DEFAULT_TICKET_WELCOME_MESSAGE


async def ensure_user(guild_id: int, user_id: int) -> aiosqlite.Row:
    assert DB is not None
    await DB.execute(
        "INSERT OR IGNORE INTO users (guild_id, user_id) VALUES (?, ?)",
        (guild_id, user_id),
    )
    await DB.commit()
    async with DB.execute(
        "SELECT * FROM users WHERE guild_id=? AND user_id=?",
        (guild_id, user_id),
    ) as cursor:
        row = await cursor.fetchone()
    assert row is not None
    return row


async def get_active_warning_count(guild_id: int, user_id: int) -> int:
    """회수되지 않은 경고 기록을 기준으로 현재 누적 경고 수를 계산합니다."""
    assert DB is not None
    async with DB.execute(
        "SELECT COUNT(*) FROM warning_history "
        "WHERE guild_id=? AND user_id=? AND is_active=1",
        (guild_id, user_id),
    ) as cursor:
        row = await cursor.fetchone()
    return int(row[0] or 0) if row else 0


async def increment_stat(table: str, column: str, guild_id: int, user_id: int) -> None:
    """서버별 랭킹 통계를 1 증가시킵니다. 테이블/컬럼은 내부 상수만 전달합니다."""
    assert DB is not None
    allowed = {
        ("bot_usage_stats", "uses"),
        ("chat_stats", "messages"),
        ("quiz_stats", "answered"),
    }
    if (table, column) not in allowed:
        raise ValueError("허용되지 않은 통계 항목이에요.")
    await DB.execute(
        f"INSERT INTO {table} (guild_id, user_id, {column}) VALUES (?, ?, 1) "
        f"ON CONFLICT(guild_id, user_id) DO UPDATE SET {column}={column}+1",
        (guild_id, user_id),
    )
    await DB.commit()


async def get_ranking_rows(table: str, column: str, guild_id: int, limit: int):
    assert DB is not None
    allowed = {
        ("bot_usage_stats", "uses"),
        ("chat_stats", "messages"),
        ("quiz_stats", "answered"),
    }
    if (table, column) not in allowed:
        raise ValueError("허용되지 않은 랭킹 항목이에요.")
    async with DB.execute(
        f"SELECT user_id, {column} AS score FROM {table} "
        f"WHERE guild_id=? ORDER BY {column} DESC, user_id ASC LIMIT ?",
        (guild_id, limit),
    ) as cursor:
        return await cursor.fetchall()


async def get_guild_settings(guild_id: int) -> dict:
    assert DB is not None
    await DB.execute(
        "INSERT OR IGNORE INTO guild_settings (guild_id, punishments, levelup_message) VALUES (?, ?, ?)",
        (
            guild_id,
            json.dumps({}, ensure_ascii=False),
            "🎉 {user}님, 레벨 업 축하해요!",
        ),
    )
    await DB.commit()
    async with DB.execute(
        "SELECT * FROM guild_settings WHERE guild_id=?",
        (guild_id,),
    ) as cursor:
        row = await cursor.fetchone()
    return {
        "punishments": json.loads(row["punishments"]),
        "levelup_message": row["levelup_message"],
        "admin_role_id": row["admin_role_id"],
        "voice_panel_channel_id": row["voice_panel_channel_id"],
        "voice_category_id": row["voice_category_id"],
        "warning_log_channel_id": row["warning_log_channel_id"],
        "warning_remove_log_channel_id": row["warning_remove_log_channel_id"],
        "levelup_channel_id": row["levelup_channel_id"],
        "ticket_report_category_id": row["ticket_report_category_id"],
        "ticket_inquiry_category_id": row["ticket_inquiry_category_id"],
        "ticket_bug_category_id": row["ticket_bug_category_id"],
        "ticket_admin_role_id": row["ticket_admin_role_id"],
        "verification_channel_id": row["verification_channel_id"],
        "default_role_id": row["default_role_id"],
        "gamble_delay_seconds": row["gamble_delay_seconds"],
        "join_log_channel_id": row["join_log_channel_id"],
        "leave_log_channel_id": row["leave_log_channel_id"],
        "attendance_channel_id": row["attendance_channel_id"],
        "general_channel_id": row["general_channel_id"],
        "general_channel_ids": _parse_general_channel_ids(
            row["general_channel_ids"], row["general_channel_id"]
        ),
        "chat_log_channel_id": row["chat_log_channel_id"],
        "chat_exp_amount": int(row["chat_exp_amount"] or 0),
        "voice_exp_interval_seconds": int(row["voice_exp_interval_seconds"] or 0),
        "voice_exp_amount": int(row["voice_exp_amount"] or 0),
    }


def _parse_general_channel_ids(stored_ids, legacy_channel_id) -> list[int]:
    """기존 단일 채널 설정과 새 복수 채널 설정을 함께 읽습니다."""
    channel_ids: set[int] = set()
    if stored_ids:
        try:
            decoded = json.loads(stored_ids) if isinstance(stored_ids, str) else stored_ids
            if isinstance(decoded, list):
                channel_ids.update(int(value) for value in decoded if str(value).isdigit())
        except (TypeError, ValueError, json.JSONDecodeError):
            pass
    if legacy_channel_id is not None:
        try:
            channel_ids.add(int(legacy_channel_id))
        except (TypeError, ValueError):
            pass
    return sorted(channel_ids)


async def is_config_admin(interaction: discord.Interaction) -> bool:
    """서버 관리자 또는 관리자역할로 지정 된 역할 보유자만 관리 명령어를 사용합니다."""
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        return False
    if interaction.user.guild_permissions.administrator:
        return True
    settings = await get_guild_settings(interaction.guild.id)
    role_id = settings.get("admin_role_id")
    return bool(role_id and any(role.id == int(role_id) for role in interaction.user.roles))


RAMEN_BOOST_SECONDS = 15 * 60


async def money_boost_remaining(guild_id: int, user_id: int) -> int:
    """라멘의 엔 2배 효과가 남아 있는 초를 반환합니다."""
    assert DB is not None
    async with DB.execute(
        "SELECT expires_at FROM money_boosts WHERE guild_id=? AND user_id=?",
        (guild_id, user_id),
    ) as cursor:
        row = await cursor.fetchone()
    if row is None:
        return 0
    return max(0, int(float(row["expires_at"]) - time.time()))


async def boosted_coin_amount(guild_id: int, user_id: int, amount: int) -> int:
    return amount * (2 if await money_boost_remaining(guild_id, user_id) > 0 else 1)


async def activate_ramen_boost(guild_id: int, user_id: int) -> tuple[bool, int]:
    """효과가 없을 때 15분 효과를 시작합니다. 이미 활성화 중이면 남은 시간만 반환합니다."""
    assert DB is not None
    await ensure_user(guild_id, user_id)
    now = time.time()
    remaining = await money_boost_remaining(guild_id, user_id)
    if remaining > 0:
        return False, remaining
    expires_at = now + RAMEN_BOOST_SECONDS
    await DB.execute(
        "INSERT INTO money_boosts (guild_id, user_id, expires_at) VALUES (?, ?, ?) "
        "ON CONFLICT(guild_id, user_id) DO UPDATE SET expires_at=excluded.expires_at",
        (guild_id, user_id, expires_at),
    )
    await DB.commit()
    return True, RAMEN_BOOST_SECONDS


async def add_coins(guild_id: int, user_id: int, amount: int) -> None:
    """엔을 그대로 더합니다. 환불 등 배수 적용이 없어야 하는 경우 사용합니다."""
    assert DB is not None
    await ensure_user(guild_id, user_id)
    await DB.execute(
        "UPDATE users SET coins = coins + ? WHERE guild_id=? AND user_id=?",
        (amount, guild_id, user_id),
    )
    await DB.commit()


async def award_coins(guild_id: int, user_id: int, base_amount: int) -> int:
    """게임 보상에 활성화된 엔 배수를 적용하고 실제 지급량을 반환합니다."""
    actual_amount = await boosted_coin_amount(guild_id, user_id, base_amount)
    await add_coins(guild_id, user_id, actual_amount)
    return actual_amount


async def try_spend_coins(guild_id: int, user_id: int, amount: int) -> bool:
    assert DB is not None
    await ensure_user(guild_id, user_id)
    async with DB.execute(
        "UPDATE users SET coins = coins - ? WHERE guild_id=? AND user_id=? AND coins >= ?",
        (amount, guild_id, user_id, amount),
    ) as cursor:
        success = cursor.rowcount == 1
    await DB.commit()
    return success


async def add_exp(member: discord.Member, amount: int) -> tuple[int, int, int, int]:
    """EXP를 지급하고 레벨업을 처리한다. (이전 레벨, 현재 레벨, 남은 EXP, 다음 요구량) 반환."""
    assert DB is not None and member.guild is not None
    row = await ensure_user(member.guild.id, member.id)
    old_level = int(row["level"])
    current_level = old_level
    current_exp = int(row["exp"]) + amount

    while current_exp >= required_exp(current_level):
        current_exp -= required_exp(current_level)
        current_level += 1

    await DB.execute(
        "UPDATE users SET exp=?, level=? WHERE guild_id=? AND user_id=?",
        (current_exp, current_level, member.guild.id, member.id),
    )
    await DB.commit()

    if current_level > old_level:
        await announce_level_up(member, old_level, current_level)

    return old_level, current_level, current_exp, required_exp(current_level)


async def exp_boost_remaining(guild_id: int, user_id: int) -> int:
    """EXP 2배 효과가 남아 있는 초를 반환합니다."""
    assert DB is not None
    async with DB.execute(
        "SELECT expires_at FROM exp_boosts WHERE guild_id=? AND user_id=?",
        (guild_id, user_id),
    ) as cursor:
        row = await cursor.fetchone()
    if row is None:
        return 0
    return max(0, int(float(row["expires_at"]) - time.time()))


async def boosted_exp_amount(guild_id: int, user_id: int, amount: int) -> int:
    return amount * (2 if await exp_boost_remaining(guild_id, user_id) > 0 else 1)


async def activate_exp_boost(guild_id: int, user_id: int) -> tuple[bool, int]:
    """효과가 없을 때만 EXP 2배를 시작해요. 이미 적용 중이면 (False, 남은 초)를 반환합니다."""
    assert DB is not None
    await ensure_user(guild_id, user_id)
    now = time.time()
    async with DB.execute(
        "INSERT INTO exp_boosts (guild_id, user_id, expires_at) VALUES (?, ?, ?) "
        "ON CONFLICT(guild_id, user_id) DO UPDATE SET expires_at=excluded.expires_at "
        "WHERE exp_boosts.expires_at <= ?",
        (guild_id, user_id, now + EXP_BOOST_SECONDS, now),
    ) as cursor:
        activated = cursor.rowcount == 1
    await DB.commit()
    if activated:
        return True, EXP_BOOST_SECONDS
    return False, await exp_boost_remaining(guild_id, user_id)


async def award_exp(member: discord.Member, base_amount: int) -> tuple[int, tuple[int, int, int, int]]:
    """채팅·음성·출석으로 번 EXP를 지급해요. EXP 2배 효과가 있으면 2배로 지급합니다.

    EXP 구매, 관리자 지급, 환불은 2배를 적용하지 않으므로 add_exp를 그대로 사용해요.
    (실제 지급량, add_exp 결과)를 반환합니다.
    """
    actual = await boosted_exp_amount(member.guild.id, member.id, base_amount)
    return actual, await add_exp(member, actual)


def role_exp_bonus(member: discord.Member) -> int:
    """멤버가 가진 역할 중 가장 높은 추가 EXP를 반환해요. 해당하는 역할이 없으면 0이에요."""
    best = 0
    for role in member.roles:
        if role.is_default():
            continue
        for piece in re.findall(r"[가-힣]+", role.name):
            best = max(best, ROLE_EXP_BONUS.get(piece, 0))
    return best


def role_hangul_label(member: discord.Member) -> str:
    """가장 높은 역할 중 한글이 들어 있는 역할의 이름에서 한글만 뽑아요. (@everyone·봇 전용 역할은 제외)"""
    for role in sorted(member.roles, key=lambda item: item.position, reverse=True):
        if role.is_default() or role.managed:
            continue
        pieces = re.findall(r"[가-힣]+", role.name)
        if pieces:
            return " ".join(pieces)
    return ""


def build_level_nickname(member: discord.Member, level: int) -> str:
    """`Lv. 50 | 플레이어 [ 역할 ]` 모양의 닉네임을 만들어요. 32자를 넘으면 플레이어 이름을 줄여요."""
    # 이미 붙어 있는 Lv. 숫자 | 접두사가 여러 번이어도 모두 제거합니다.
    base_name = re.sub(r"^(?:Lv\.\s*\d+\s*\|\s*)+", "", member.display_name).strip()
    # 이전에 붙인 [ 역할 ] 표시가 남아 있으면 지우고 새로 붙입니다.
    base_name = re.sub(r"\s*\[\s*[가-힣 ]*\s*\]\s*$", "", base_name).strip() or base_name
    prefix = f"Lv. {level} | "
    label = role_hangul_label(member)
    if label:
        max_label = 32 - len(prefix) - len(" [  ]") - min(len(base_name), 4)
        label = label[:max_label].strip() if max_label > 0 else ""
    suffix = f" [ {label} ]" if label else ""
    room = 32 - len(prefix) - len(suffix)
    return f"{prefix}{base_name[:room]}{suffix}"


async def update_level_nickname(member: discord.Member, level: int, reason: str) -> bool:
    """레벨 표시 닉네임을 한 곳에서 관리해 중복 접두사가 쌓이지 않게 합니다."""
    new_nick = build_level_nickname(member, level)
    try:
        await member.edit(nick=new_nick, reason=reason)
        return True
    except (discord.Forbidden, discord.HTTPException):
        return False


async def announce_level_up(member: discord.Member, old_level: int, new_level: int) -> None:
    settings = await get_guild_settings(member.guild.id)
    raw_message = settings["levelup_message"]
    try:
        celebration = raw_message.format(
            user=member.mention,
            old_level=old_level,
            new_level=new_level,
            name=member.display_name,
        )
    except (KeyError, ValueError):
        celebration = raw_message

    embed = make_embed("🎉 레벨 업!", celebration, discord.Color.gold())
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.add_field(name="레벨업 전", value=f"Lv. {old_level}", inline=True)
    embed.add_field(name="현재 레벨", value=f"Lv. {new_level}", inline=True)

    # 설정된 레벨업 채널에 공개하고, 채널이 아직 설정되지 않았을 때만 기존 DM 방식을 사용합니다.
    levelup_channel_id = settings.get("levelup_channel_id")
    target_channel = None
    if levelup_channel_id:
        target_channel = member.guild.get_channel(int(levelup_channel_id))
        if target_channel is None:
            try:
                target_channel = await member.guild.fetch_channel(int(levelup_channel_id))
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                target_channel = None
    if isinstance(target_channel, discord.TextChannel):
        try:
            await target_channel.send(
                embed=embed,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except (discord.Forbidden, discord.HTTPException) as exc:
            print(f"레벨업 채널 전송 실패: {target_channel.id} ({exc!r})")
    else:
        try:
            await member.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except (discord.Forbidden, discord.HTTPException):
            print(f"레벨업 DM 전송 실패: {member} ({member.id})")

    await update_level_nickname(member, new_level, "레벨 업 닉네임 표시")


# ============================================================
# 3) 봇 초기화 및 권한
# ============================================================
intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.invites = True
intents.message_content = True


class VerificationButtonView(discord.ui.View):
    """/인증 명령어를 실행한 사용자에게만 보이는 임시 인증 버튼입니다."""

    def __init__(self, owner_id: int) -> None:
        super().__init__(timeout=180)
        self.owner_id = owner_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "이 인증 버튼은 방금 `/인증`을 실행한 분만 사용할 수 있어요!",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(
        label="인증하기",
        style=discord.ButtonStyle.success,
        emoji="✅",
        custom_id="una:verification:private_grant_default_role",
    )
    async def verify_member(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                "인증은 서버 안에서 진행해 주세요.", ephemeral=True
            )
            return

        if interaction.user.bot:
            await interaction.response.send_message(
                "봇 계정은 인증 대상이 아니에요!", ephemeral=True
            )
            return

        settings = await get_guild_settings(interaction.guild.id)
        role_id = settings.get("default_role_id")
        if not role_id:
            await interaction.response.send_message(
                "인증 역할이 아직 준비되지 않았어요. 서버 관리자에게 설정을 부탁해 주세요!",
                ephemeral=True,
            )
            return

        role = interaction.guild.get_role(int(role_id))
        if role is None:
            await interaction.response.send_message(
                "설정된 인증 역할을 찾지 못했어요. 관리자에게 역할이 삭제되거나 변경되지 않았는지 확인해 달라고 해 주세요!",
                ephemeral=True,
            )
            return

        member = interaction.user
        bot_member = interaction.guild.me
        if (
            bot_member is None
            or not bot_member.guild_permissions.manage_roles
            or role >= bot_member.top_role
            or role.is_default()
            or role.managed
        ):
            await interaction.response.send_message(
                "역할을 지급하려면 봇에 역할 관리 권한이 있어야 하고, 지급할 역할은 봇 역할보다 아래에 있어야 해요.",
                ephemeral=True,
            )
            return

        # 기본 역할을 먼저 지급한 뒤, 봇이 관리할 수 있는 기존 역할을 제거합니다.
        # @everyone 및 연동/봇 관리 역할, 봇보다 높은 역할은 Discord 권한상 유지됩니다.
        roles_to_remove = [
            existing_role
            for existing_role in member.roles
            if not existing_role.is_default()
            and not existing_role.managed
            and existing_role.id != role.id
            and existing_role < bot_member.top_role
        ]

        try:
            if role not in member.roles:
                await member.add_roles(
                    role,
                    reason="/인증 비공개 버튼을 통한 기본 역할 지급",
                )

            if roles_to_remove:
                await member.remove_roles(
                    *roles_to_remove,
                    reason="인증 완료: 기존 역할을 기본 역할로 교체",
                )
        except discord.Forbidden:
            await interaction.response.send_message(
                "역할을 변경하지 못했어요. 봇에 역할 관리 권한이 있는지, 봇 역할이 지급할 역할보다 위에 있는지 확인해 주세요!",
                ephemeral=True,
            )
            return
        except discord.HTTPException as exc:
            print(f"인증 역할 변경 실패: {exc!r}")
            await interaction.response.send_message(
                "인증 처리 중 문제가 생겼어요. 잠깐 뒤에 버튼을 한 번 더 눌러 주세요!",
                ephemeral=True,
            )
            return

        remaining_unmanaged = [
            existing_role.mention
            for existing_role in member.roles
            if not existing_role.is_default()
            and existing_role.id != role.id
        ]
        extra_note = (
            "\n일부 연동 역할이나 봇보다 높은 역할은 Discord 권한 때문에 지울 수 없어서 그대로 뒀어요."
            if remaining_unmanaged else ""
        )
        await interaction.response.send_message(
            f"✅ 인증이 완료됐어요! {role.mention} 역할을 지급했어요.\n기존 역할도 정리해 뒀어요.{extra_note}",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class ModerationCommandTree(app_commands.CommandTree):
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.guild is None or interaction.channel_id is None:
            return True
        if not isinstance(interaction.user, discord.Member) or interaction.user.bot:
            return True

        settings = await get_guild_settings(interaction.guild.id)
        command_name = (
            str(interaction.data.get("name", ""))
            if isinstance(interaction.data, dict) else ""
        )

        channel_id = int(interaction.channel_id)
        behavior = None
        block_message = ""
        general_channel_ids = {
            int(value) for value in settings.get("general_channel_ids", [])
        }
        if channel_id in general_channel_ids:
            if command_name == "자동채팅내용":
                return True
            behavior = "general_channel"
            block_message = "이 채널에서는 명령어를 사용할 수 없어요. 일반 채팅 채널을 이용해 주세요."
        elif settings.get("attendance_channel_id") and channel_id == int(settings["attendance_channel_id"]):
            if command_name in {"출석체크", "자동채팅내용"}:
                return True
            behavior = "attendance_channel"
            block_message = "이 채널에서는 `/출석체크`만 사용할 수 있어요."

        if behavior is None:
            return True

        try:
            await interaction.response.send_message(block_message, ephemeral=True)
        except discord.HTTPException:
            pass
        await issue_automatic_warning(
            interaction.guild,
            interaction.user,
            behavior,
            "허용되지 않은 채널에서 슬래시 명령어를 사용함",
        )
        return False


class UnaBot(commands.Bot):
    def __init__(self, *args, **kwargs) -> None:
        kwargs.setdefault("tree_cls", ModerationCommandTree)
        super().__init__(*args, **kwargs)

    async def setup_hook(self) -> None:
        await init_db()
        await init_stock_tables()
        # 상점 메시지의 버튼은 봇이 재시작되어도 계속 작동하도록 등록합니다.
        self.add_view(ShopRootView())
        self.add_view(ExpShopView())
        self.add_view(LowShopView())
        self.add_view(TicketPanelView())
        self.add_view(TicketControlView())
        self.add_view(VoiceRoomPanelView())
        async with DB.execute("SELECT event_id, message_id FROM events WHERE active=1") as cursor:
            active_events = await cursor.fetchall()
        for event in active_events:
            self.add_view(EventView(int(event["event_id"])), message_id=int(event["message_id"]))
        self.event_expiry_task = asyncio.create_task(event_expiry_worker())
        self.voice_exp_task = asyncio.create_task(voice_exp_worker())
        self.auto_chat_task = asyncio.create_task(auto_chat_worker())
        self.stock_task = asyncio.create_task(stock_price_worker())
        # 명령어 동기화는 on_ready에서 서버별로 한 번만 진행합니다.
        # 전역/서버별 중복 등록을 방지하고 새 명령어가 즉시 표시되게 합니다.


bot = UnaBot(command_prefix="!", intents=intents, help_command=None)
# 슬래시 명령어는 서버별 등록만 사용해 즉시 반영하고 중복을 방지합니다.
GUILD_COMMANDS_SYNCED_ON_READY = False


# ============================================================
# 티켓 패널 / 비공개 티켓 생성
# ============================================================
TICKET_TYPES = {
    "report": "신고",
    "inquiry": "문의",
    "bug": "버그 제보",
}

# 서버별 티켓 카테고리는 아래 설정 명령어로 지정합니다.
TICKET_CATEGORY_COLUMNS = {
    "report": "ticket_report_category_id",
    "inquiry": "ticket_inquiry_category_id",
    "bug": "ticket_bug_category_id",
}
TICKET_CATEGORY_COMMANDS = {
    "report": "/신고채널생성",
    "inquiry": "/문의채널생성",
    "bug": "/버그제보채널생성",
}


async def get_ticket_admin_role(guild: discord.Guild) -> discord.Role | None:
    """/티켓관리자역할로 해당 서버에 설정된 역할만 반환합니다."""
    settings = await get_guild_settings(guild.id)
    role_id = settings.get("ticket_admin_role_id")
    return guild.get_role(int(role_id)) if role_id else None


async def create_ticket_channel(interaction: discord.Interaction, ticket_key: str) -> None:
    """선택한 종류의 비공개 티켓 채널을 해당 카테고리에 생성합니다."""
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message("이 기능은 서버 안에서만 쓸 수 있어요. 서버 채널에서 다시 이용해 주세요!", ephemeral=True)
        return

    ticket_info = TICKET_TYPES.get(ticket_key)
    if ticket_info is None:
        await interaction.response.send_message("티켓 종류를 확인해 주세요. 신고, 문의, 버그 제보 중에서 골라 주시면 돼요.", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    guild = interaction.guild
    ticket_label = ticket_info

    guild_settings = await get_guild_settings(guild.id)
    configured_category_id = guild_settings.get(TICKET_CATEGORY_COLUMNS[ticket_key])
    if not configured_category_id:
        await interaction.followup.send(
            f"{ticket_label} 카테고리가 설정되지 않았어요. `{TICKET_CATEGORY_COMMANDS[ticket_key]}`로 먼저 설정해 주세요.",
            ephemeral=True,
        )
        return
    category_id = int(configured_category_id)
    category = guild.get_channel(category_id)
    if category is None:
        try:
            category = await guild.fetch_channel(category_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            category = None
    if not isinstance(category, discord.CategoryChannel):
        await interaction.followup.send(
            f"{ticket_label} 카테고리를 찾을 수 없어요. `{TICKET_CATEGORY_COMMANDS[ticket_key]}`로 카테고리를 다시 설정하거나 봇 권한을 확인해 주세요.",
            ephemeral=True,
        )
        return

    support_role = await get_ticket_admin_role(guild)
    if support_role is None:
        await interaction.followup.send(
            f"티켓 담당 운영진 역할이 아직 지정되지 않았어요. 먼저 `/티켓관리자역할`에서 담당 역할을 설정해 주세요!",
            ephemeral=True,
        )
        return

    member = interaction.user
    safe_username = re.sub(r"[^0-9a-zA-Z가-힣_-]+", "-", member.name).strip("-_").lower()
    safe_username = safe_username[:70] or f"user-{member.id}"
    prefix = {"report": "신고", "inquiry": "문의", "bug": "버그제보"}[ticket_key]
    channel_name = f"{prefix}-{safe_username}"[:100]

    overwrites: dict[discord.abc.Snowflake, discord.PermissionOverwrite] = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        member: discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            read_message_history=True,
            attach_files=True,
            embed_links=True,
        ),
        support_role: discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            read_message_history=True,
            attach_files=True,
            embed_links=True,
        ),
    }
    bot_member = guild.me
    if bot_member is not None:
        overwrites[bot_member] = discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            read_message_history=True,
            manage_channels=True,
            manage_messages=True,
        )

    try:
        ticket_channel = await guild.create_text_channel(
            name=channel_name,
            category=category,
            overwrites=overwrites,
            topic=f"{ticket_label} 티켓 | 생성자: {member} ({member.id})",
            reason=f"{member} 님이 {ticket_label} 티켓 생성",
        )
    except discord.Forbidden:
        await interaction.followup.send("채널을 만들 권한이 없어요. 봇에 채널 관리 권한을 부여해 주세요.", ephemeral=True)
        return
    except discord.HTTPException as exc:
        print(f"티켓 채널 생성 실패: {exc!r}")
        await interaction.followup.send("티켓 채널을 만들지 못했어요. 잠깐 문제가 생겼어요. 조금만 있다가 다시 눌러 주세요!", ephemeral=True)
        return

    welcome_template = await get_ticket_welcome_message(guild.id)
    try:
        welcome_text = welcome_template.format(
            user=member.mention,
            username=member.name,
            ticket_type=ticket_label,
        )
    except (KeyError, ValueError, IndexError):
        welcome_text = welcome_template

    try:
        await ticket_channel.send(
            welcome_text[:2000],
            view=TicketControlView(),
            allowed_mentions=discord.AllowedMentions(users=[member], roles=False, everyone=False),
        )
    except discord.HTTPException as exc:
        print(f"티켓 안내 메시지 전송 실패: {exc!r}")

    await interaction.followup.send(
        f"✅ {ticket_label} 티켓을 만들었어요: {ticket_channel.mention}",
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


class TicketControlView(discord.ui.View):
    """비공개 티켓 안에서 운영진을 호출하거나 티켓 채널을 삭제합니다."""

    def __init__(self) -> None:
        # 고정 custom_id와 timeout=None을 사용해 봇 재시작 후에도 버튼이 작동합니다.
        super().__init__(timeout=None)

    @discord.ui.button(
        label="관리자 호출",
        style=discord.ButtonStyle.primary,
        emoji="📣",
        custom_id="una:ticket:call_support",
        row=0,
    )
    async def call_support(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.guild is None or not isinstance(interaction.channel, discord.TextChannel):
            await interaction.response.send_message("이 버튼은 티켓 채널에서만 쓸 수 있어요. 해당 티켓으로 가서 눌러 주세요!", ephemeral=True)
            return

        support_role = await get_ticket_admin_role(interaction.guild)
        if support_role is None:
            await interaction.response.send_message(
                "티켓을 담당할 운영진 역할이 아직 설정되지 않았어요. 관리자에게 먼저 역할을 지정해 달라고 해 주세요!",
                ephemeral=True,
            )
            return

        # 역할 자체에는 DM을 보낼 수 없으므로, 해당 역할을 가진 운영진 각각에게 보냅니다.
        recipients = [member for member in support_role.members if not member.bot]
        if not recipients:
            await interaction.response.send_message(
                f"`{support_role.name}` 역할을 가진 운영진을 찾지 못했어요.",
                ephemeral=True,
            )
            return

        if DB is None:
            await interaction.response.send_message("운영진 호출 기록을 확인할 수 없어요. 잠깐 문제가 생겼어요. 조금만 있다가 다시 눌러 주세요!", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)

        # 같은 티켓 채널에서는 1시간에 한 번만 호출할 수 있습니다.
        now = time.time()
        cutoff = now - 60 * 60
        cursor = await DB.execute(
            """
            INSERT INTO ticket_call_cooldowns (channel_id, last_called_at)
            VALUES (?, ?)
            ON CONFLICT(channel_id) DO UPDATE SET last_called_at=excluded.last_called_at
            WHERE ticket_call_cooldowns.last_called_at <= ?
            """,
            (interaction.channel.id, now, cutoff),
        )
        allowed = cursor.rowcount == 1
        await DB.commit()

        if not allowed:
            async with DB.execute(
                "SELECT last_called_at FROM ticket_call_cooldowns WHERE channel_id=?",
                (interaction.channel.id,),
            ) as query:
                row = await query.fetchone()
            last_called_at = float(row["last_called_at"]) if row else now
            remaining = max(1, int(60 * 60 - (now - last_called_at)))
            await interaction.followup.send(
                f"운영진을 다시 호출하려면 **{format_duration(remaining)}** 더 기다려야 해요. 티켓마다 1시간에 한 번씩 호출할 수 있어요.",
                ephemeral=True,
            )
            return

        call_embed = make_embed(
            "📣 우사기 봇 호출",
            "티켓을 확인하고 답변해 주세요.",
            discord.Color.orange(),
        )
        call_embed.add_field(name="서버", value=interaction.guild.name, inline=False)
        call_embed.add_field(
            name="호출한 사람",
            value=f"{interaction.user} ({interaction.user.id})",
            inline=False,
        )
        call_embed.add_field(name="티켓 채널", value=f"#{interaction.channel.name}", inline=False)
        call_embed.add_field(name="티켓 바로가기", value=interaction.channel.jump_url, inline=False)

        sent = 0
        failed = 0
        for member in recipients:
            try:
                await member.send(
                    embed=call_embed,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                sent += 1
            except (discord.Forbidden, discord.HTTPException):
                failed += 1

        if sent == 0:
            # 모든 운영진에게 DM을 보낼 수 없었다면 호출 제한을 소비하지 않습니다.
            await DB.execute(
                "UPDATE ticket_call_cooldowns SET last_called_at=0 WHERE channel_id=? AND last_called_at=?",
                (interaction.channel.id, now),
            )
            await DB.commit()
            await interaction.followup.send(
                "운영진에게 메시지를 보내지 못했어요. 운영진이 서버 멤버의 DM을 받을 수 있는지 확인해 주세요.",
                ephemeral=True,
            )
            return

        result = f"✅ 운영진 **{sent}명**에게 개인 DM을 보냈어요. 이 티켓에서는 1시간 후에 다시 호출할 수 있어요."
        if failed:
            result += f"\nDM을 받을 수 없는 운영진: {failed}명"
        await interaction.followup.send(result, ephemeral=True)

    @discord.ui.button(
        label="티켓 닫기",
        style=discord.ButtonStyle.danger,
        emoji="🔒",
        custom_id="una:ticket:close",
        row=0,
    )
    async def close_ticket(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        channel = interaction.channel
        if interaction.guild is None or not isinstance(channel, discord.TextChannel):
            await interaction.response.send_message("이 버튼은 티켓 채널에서만 쓸 수 있어요. 해당 티켓으로 가서 눌러 주세요!", ephemeral=True)
            return

        # 확인 응답을 먼저 보내고 티켓 채널 자체를 삭제합니다.
        await interaction.response.send_message("🔒 티켓을 마무리할게요. 잠시 후 이 채널이 삭제돼요.", ephemeral=True)
        try:
            await channel.delete(reason=f"티켓 닫기 버튼 사용: {interaction.user} ({interaction.user.id})")
        except discord.Forbidden:
            try:
                await interaction.followup.send("채널을 삭제할 권한이 없어요. 봇의 채널 관리 권한을 확인해 주세요!", ephemeral=True)
            except discord.HTTPException:
                pass
        except discord.HTTPException as exc:
            print(f"티켓 채널 삭제 실패: {exc!r}")
            try:
                await interaction.followup.send("채널을 삭제하지 못했어요. 잠깐 문제가 생겼어요. 조금만 있다가 다시 눌러 주세요!", ephemeral=True)
            except discord.HTTPException:
                pass


class TicketTypeSelect(discord.ui.Select):
    def __init__(self) -> None:
        super().__init__(
            placeholder="📁 만들 티켓 종류를 골라 주세요.",
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(label="신고 티켓", value="report", description="서버에서 있었던 일이나 이용자 관련 문제를 알려 주세요.", emoji="🚨"),
                discord.SelectOption(label="문의 티켓", value="inquiry", description="궁금한 점이나 도움이 필요한 내용을 남겨 주세요.", emoji="📩"),
                discord.SelectOption(label="버그제보 티켓", value="bug", description="봇이나 서버를 이용하다 발견한 문제를 알려 주세요.", emoji="⚙️"),
            ],
            custom_id="una:ticket:type_select",
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await create_ticket_channel(interaction, self.values[0])
        # 패널의 드롭다운이 방금 고른 항목으로 고정되지 않도록 원래 상태로 되돌립니다.
        try:
            if interaction.message is not None:
                await interaction.message.edit(view=TicketPanelView())
        except (discord.Forbidden, discord.NotFound, discord.HTTPException):
            pass


class TicketPanelView(discord.ui.View):
    """임베드 아래에 바로 붙는 티켓 종류 선택 드롭다운 (재시작 후에도 유지)."""

    def __init__(self) -> None:
        super().__init__(timeout=None)
        self.add_item(TicketTypeSelect())


# ============================================================
# 통화방 패널 / 모달
# ============================================================
async def get_owned_voice_room(guild: discord.Guild, owner_id: int) -> discord.VoiceChannel | None:
    """사용자가 만든 통화방이 아직 남아 있으면 반환하고, 사라진 방의 기록은 정리합니다."""
    if DB is None:
        return None
    async with DB.execute(
        "SELECT channel_id FROM voice_rooms WHERE guild_id=? AND owner_id=?",
        (guild.id, owner_id),
    ) as cursor:
        rows = await cursor.fetchall()

    found: discord.VoiceChannel | None = None
    for row in rows:
        channel_id = int(row["channel_id"])
        channel = guild.get_channel(channel_id)
        if channel is None:
            try:
                channel = await guild.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                channel = None
        if isinstance(channel, discord.VoiceChannel):
            found = found or channel
        else:
            await DB.execute("DELETE FROM voice_rooms WHERE channel_id=?", (channel_id,))
    await DB.commit()
    return found


def voice_room_limit_message(channel: discord.VoiceChannel) -> str:
    return (
        f"이미 만든 통화방이 있어요: {channel.mention}\n"
        "통화방은 한 사람당 1개만 만들 수 있어요. 새로 만들려면 먼저 **통화방 삭제** 버튼으로 지워 주세요."
    )


class VoiceRoomModal(discord.ui.Modal, title="통화방 설정"):
    room_name = discord.ui.TextInput(
        label="통화방 이름",
        placeholder="예: 통화방 1",
        min_length=1,
        max_length=100,
        required=True,
    )
    user_limit = discord.ui.TextInput(
        label="인원수 제한 (0은 제한 없음)",
        placeholder="예: 5",
        default="0",
        min_length=1,
        max_length=2,
        required=True,
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("이 기능은 서버 안에서만 쓸 수 있어요. 서버 채널에서 다시 이용해 주세요!", ephemeral=True)
            return

        name = str(self.room_name.value).strip()
        raw_limit = str(self.user_limit.value).strip()
        if not name:
            await interaction.response.send_message("새로 만들 통화방 이름을 적어 주세요!", ephemeral=True)
            return
        if not raw_limit.isdigit():
            await interaction.response.send_message("인원수는 0~99 사이 숫자로 입력해 주세요. 0을 입력하면 인원 제한이 없어져요!", ephemeral=True)
            return
        limit = int(raw_limit)
        if limit < 0 or limit > 99:
            await interaction.response.send_message("인원 제한은 0명부터 99명까지 설정할 수 있어요. 0명은 제한 없음이에요!", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        existing_room = await get_owned_voice_room(interaction.guild, interaction.user.id)
        if existing_room is not None:
            await interaction.followup.send(
                voice_room_limit_message(existing_room),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        settings = await get_guild_settings(interaction.guild.id)
        configured_category_id = settings.get("voice_category_id")
        if not configured_category_id:
            await interaction.followup.send(
                "통화방을 만들 카테고리가 아직 없어요. 먼저 `/통화방생성카테고리`로 지정해 주세요!",
                ephemeral=True,
            )
            return
        category_id = int(configured_category_id)
        category = interaction.guild.get_channel(category_id)
        if category is None:
            try:
                category = await interaction.guild.fetch_channel(category_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                category = None
        if not isinstance(category, discord.CategoryChannel):
            await interaction.followup.send("설정해 둔 통화방 카테고리를 찾지 못했어요. 카테고리가 남아 있는지 확인하고 `/통화방생성카테고리`로 다시 지정해 주세요!", ephemeral=True)
            return

        overwrites = category.overwrites
        owner_overwrite = overwrites.get(interaction.user, discord.PermissionOverwrite())
        owner_overwrite.view_channel = True
        owner_overwrite.connect = True
        owner_overwrite.speak = True
        owner_overwrite.manage_channels = True
        overwrites[interaction.user] = owner_overwrite

        try:
            voice_channel = await interaction.guild.create_voice_channel(
                name=name,
                category=category,
                overwrites=overwrites,
                user_limit=limit,
                reason=f"{interaction.user} 님의 통화방 생성",
            )
        except discord.Forbidden:
            await interaction.followup.send("통화방을 만들지 못했어요. 봇에 채널 관리 권한이 있는지 확인해 주세요!", ephemeral=True)
            return
        except discord.HTTPException as exc:
            print(f"통화방 생성 실패: {exc!r}")
            await interaction.followup.send("통화방을 만들지 못했어요. 잠깐 문제가 생겼어요. 조금만 있다가 다시 눌러 주세요!", ephemeral=True)
            return

        if DB is not None:
            await DB.execute(
                "INSERT OR REPLACE INTO voice_rooms (channel_id, guild_id, owner_id) VALUES (?, ?, ?)",
                (voice_channel.id, interaction.guild.id, interaction.user.id),
            )
            await DB.commit()

        limit_text = "제한 없음" if limit == 0 else f"최대 {limit}명"
        await interaction.followup.send(
            f"✅ 통화방을 만들었어요: {voice_channel.mention} ({limit_text})\n삭제하려면 통화방 패널의 **통화방 삭제** 버튼을 눌러 주세요.",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class VoiceRoomPanelView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(
        label="통화방 만들기",
        style=discord.ButtonStyle.primary,
        emoji="🔊",
        custom_id="una:voice:create_room",
    )
    async def create_voice_room(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.guild is not None:
            existing_room = await get_owned_voice_room(interaction.guild, interaction.user.id)
            if existing_room is not None:
                await interaction.response.send_message(
                    voice_room_limit_message(existing_room),
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return
        await interaction.response.send_modal(VoiceRoomModal())

    @discord.ui.button(
        label="통화방 삭제",
        style=discord.ButtonStyle.danger,
        emoji="🗑️",
        custom_id="una:voice:delete_my_room",
    )
    async def delete_my_voice_room(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.guild is None or DB is None:
            await interaction.response.send_message("이 기능은 서버 안에서만 쓸 수 있어요. 서버 채널에서 다시 이용해 주세요!", ephemeral=True)
            return

        guild = interaction.guild
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with DB.execute(
            "SELECT channel_id FROM voice_rooms WHERE guild_id=? AND owner_id=?",
            (guild.id, interaction.user.id),
        ) as cursor:
            rows = await cursor.fetchall()

        deleted_names: list[str] = []
        no_permission = False
        failed = False
        for row in rows:
            channel_id = int(row["channel_id"])
            channel = guild.get_channel(channel_id)
            if channel is None:
                try:
                    channel = await guild.fetch_channel(channel_id)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    channel = None

            if not isinstance(channel, discord.VoiceChannel):
                # 이미 사라진 통화방은 기록만 정리합니다.
                await DB.execute("DELETE FROM voice_rooms WHERE channel_id=?", (channel_id,))
                continue

            try:
                await channel.delete(reason=f"통화방 생성자 {interaction.user}가 삭제 버튼을 사용함")
            except discord.Forbidden:
                no_permission = True
                continue
            except discord.HTTPException as exc:
                print(f"통화방 삭제 실패: {exc!r}")
                failed = True
                continue

            await DB.execute("DELETE FROM voice_rooms WHERE channel_id=?", (channel_id,))
            deleted_names.append(channel.name)
        await DB.commit()

        if deleted_names:
            result = "🗑️ 통화방을 삭제했어요: " + ", ".join(f"**{name}**" for name in deleted_names)
            if no_permission or failed:
                result += "\n일부 통화방은 삭제하지 못했어요. 봇의 채널 관리 권한을 확인해 주세요."
        elif no_permission:
            result = "통화방을 삭제할 권한이 없어요. 봇의 채널 관리 권한을 확인해 주세요."
        elif failed:
            result = "통화방을 삭제하지 못했어요. 잠시 후 다시 눌러 주세요."
        else:
            result = "삭제할 통화방이 없어요."
        await interaction.followup.send(
            result,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


async def ensure_voice_room_panel(guild: discord.Guild | None = None) -> None:
    """서버별 설정 채널에 통화방 패널을 한 번만 게시하거나 기존 패널을 갱신합니다."""
    if DB is None:
        return

    target_guilds = [guild] if guild is not None else list(bot.guilds)
    for server in target_guilds:
        if server is None or server.id in VOICE_PANEL_READY_GUILDS:
            continue

        settings = await get_guild_settings(server.id)
        configured_channel_id = settings.get("voice_panel_channel_id")
        if not configured_channel_id:
            continue
        channel_id = int(configured_channel_id)
        channel = server.get_channel(channel_id)
        if channel is None:
            try:
                channel = await server.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
                print(f"[{server.name}] 통화방 패널 채널을 찾지 못함 ({channel_id}): {exc!r}")
                continue
        if not isinstance(channel, discord.TextChannel) or channel.guild.id != server.id:
            print(f"[{server.name}] 통화방 패널 위치가 같은 서버의 텍스트 채널이 아님: {channel_id}")
            continue

        panel_key = f"voice_room:{server.id}"
        async with DB.execute(
            "SELECT message_id FROM bot_panels WHERE panel_key=?", (panel_key,)
        ) as cursor:
            row = await cursor.fetchone()

        panel_message = None
        if row is not None:
            try:
                panel_message = await channel.fetch_message(int(row["message_id"]))
            except discord.NotFound:
                panel_message = None
            except (discord.Forbidden, discord.HTTPException) as exc:
                print(f"[{server.name}] 기존 통화방 패널을 확인하지 못함: {exc!r}")
                continue

        embed = make_embed("🔊 통화방 만들기", VOICE_PANEL_DESCRIPTION, discord.Color.blurple())
        try:
            if panel_message is not None:
                await panel_message.edit(embed=embed, view=VoiceRoomPanelView())
            else:
                panel_message = await channel.send(embed=embed, view=VoiceRoomPanelView())
            await DB.execute(
                "INSERT INTO bot_panels (panel_key, message_id) VALUES (?, ?) "
                "ON CONFLICT(panel_key) DO UPDATE SET message_id=excluded.message_id",
                (panel_key, panel_message.id),
            )
            await DB.commit()
            VOICE_PANEL_READY_GUILDS.add(server.id)
            print(f"[{server.name}] 통화방 생성 패널을 확인했어요.")
        except (discord.Forbidden, discord.HTTPException) as exc:
            print(f"[{server.name}] 통화방 패널 설정 실패: {exc!r}")


async def get_discord_username(user_id: int, fallback: str = "알 수 없는 사용자") -> str:
    """서버 별명이 아닌 디스코드 계정 사용자명(username)을 반환합니다."""
    user = bot.get_user(user_id)
    if user is None:
        try:
            user = await bot.fetch_user(user_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return fallback
    return user.name


def get_invite_lock(guild_id: int) -> asyncio.Lock:
    lock = INVITE_LOCKS.get(guild_id)
    if lock is None:
        lock = asyncio.Lock()
        INVITE_LOCKS[guild_id] = lock
    return lock


async def refresh_invite_cache(guild: discord.Guild) -> None:
    """서버 초대 링크의 현재 사용 횟수를 캐시에 저장합니다."""
    async with get_invite_lock(guild.id):
        try:
            invites = await guild.invites()
            INVITE_CACHE[guild.id] = {
                invite.code: int(invite.uses or 0) for invite in invites
            }
        except (discord.Forbidden, discord.HTTPException) as exc:
            print(
                f"[{guild.name}] 초대 링크 목록을 읽지 못했어요. "
                f"서버 관리 권한을 확인해 주세요: {exc!r}"
            )


async def detect_used_invite(guild: discord.Guild) -> discord.Invite | None:
    """이전 캐시와 현재 사용 횟수를 비교해 이번 입장에 쓰인 초대 링크를 찾습니다."""
    async with get_invite_lock(guild.id):
        try:
            invites = await guild.invites()
        except (discord.Forbidden, discord.HTTPException) as exc:
            print(f"[{guild.name}] 입장 초대 링크 확인 실패: {exc!r}")
            return None

        previous = INVITE_CACHE.get(guild.id)
        current = {invite.code: int(invite.uses or 0) for invite in invites}
        pending = INVITE_PENDING.setdefault(guild.id, [])

        if previous is not None:
            increased: list[tuple[int, discord.Invite]] = []
            for invite in invites:
                if invite.code not in previous:
                    continue
                difference = current[invite.code] - previous[invite.code]
                if difference > 0:
                    increased.append((difference, invite))

            # 여러 링크가 동시에 사용됐더라도 모두 같은 초대자가 만든 링크일 때만 집계합니다.
            inviter_ids = {
                invite.inviter.id if invite.inviter is not None else None
                for _difference, invite in increased
            }
            if increased and len(inviter_ids) == 1 and None not in inviter_ids:
                for difference, invite in increased:
                    pending.extend([invite] * difference)

        INVITE_CACHE[guild.id] = current
        return pending.pop(0) if pending else None


async def get_member_log_channel(
    guild: discord.Guild, setting_key: str,
) -> discord.TextChannel | None:
    """서버 설정에 저장된 입장/퇴장 로그 텍스트 채널을 가져옵니다."""
    settings = await get_guild_settings(guild.id)
    channel_id = settings.get(setting_key)
    if not channel_id:
        return None

    channel = guild.get_channel(int(channel_id))
    if channel is None:
        try:
            channel = await guild.fetch_channel(int(channel_id))
        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
            print(f"[{guild.name}] 로그 채널을 찾지 못했어요 ({channel_id}): {exc!r}")
            return None

    if isinstance(channel, discord.TextChannel) and channel.guild.id == guild.id:
        return channel
    return None


def discord_time_text(value: datetime | None) -> str:
    if value is None:
        return "확인할 수 없어요."
    return (
        f"{discord.utils.format_dt(value, style='F')} "
        f"({discord.utils.format_dt(value, style='R')})"
    )


# 입장 로그에 임베드와 함께 보내는 문구예요. (다른 문구는 보내지 않아요)
WELCOME_MESSAGE = "똥들 서버에 오신 걸 환영해요!"


@bot.event
async def on_member_join(member: discord.Member) -> None:
    """멤버 입장 시 초대 기록을 남기고, 설정된 채널에 입장 임베드와 환영 문구만 보냅니다."""
    if DB is None:
        return

    guild = member.guild
    used_invite = await detect_used_invite(guild)
    inviter = used_invite.inviter if used_invite is not None else None
    joined_at = member.joined_at or datetime.now(UTC)

    await DB.execute(
        "INSERT INTO invite_tracking "
        "(guild_id, invitee_id, inviter_id, invite_code, joined_at, is_active) "
        "VALUES (?, ?, ?, ?, ?, 1) "
        "ON CONFLICT(guild_id, invitee_id) DO UPDATE SET "
        "is_active=1, "
        "inviter_id=COALESCE(invite_tracking.inviter_id, excluded.inviter_id), "
        "invite_code=COALESCE(invite_tracking.invite_code, excluded.invite_code)",
        (
            guild.id, member.id,
            inviter.id if inviter is not None else None,
            used_invite.code if used_invite is not None else None,
            joined_at.isoformat(),
        ),
    )
    await DB.commit()

    async with DB.execute(
        "SELECT inviter_id FROM invite_tracking WHERE guild_id=? AND invitee_id=?",
        (guild.id, member.id),
    ) as cursor:
        invite_row = await cursor.fetchone()
    inviter_id = int(invite_row["inviter_id"]) if invite_row and invite_row["inviter_id"] else None
    inviter_text = f"<@{inviter_id}>" if inviter_id else "확인할 수 없어요."

    channel = await get_member_log_channel(guild, "join_log_channel_id")
    if channel is None:
        return

    member_count = guild.member_count if guild.member_count is not None else len(guild.members)
    embed = make_embed(
        f"{member_count}번째 멤버 입장",
        color=discord.Color.green(),
    )
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.add_field(
        name="유저",
        value=f"{member.mention} ({discord.utils.escape_markdown(member.display_name)})",
        inline=False,
    )
    embed.add_field(name="서버에 입장한 시간", value=discord_time_text(joined_at), inline=False)
    embed.add_field(name="계정 생성일", value=discord_time_text(member.created_at), inline=False)
    embed.add_field(name="초대자", value=inviter_text, inline=False)

    try:
        await channel.send(
            content=WELCOME_MESSAGE, embed=embed,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except (discord.Forbidden, discord.HTTPException) as exc:
        print(f"[{guild.name}] 입장 로그 전송 실패: {exc!r}")


@bot.event
async def on_member_remove(member: discord.Member) -> None:
    """멤버 퇴장 시 초대 현황을 갱신하고, 설정된 채널에 퇴장 임베드만 보냅니다."""
    if DB is None:
        return

    guild = member.guild
    await DB.execute(
        "UPDATE invite_tracking SET is_active=0 WHERE guild_id=? AND invitee_id=?",
        (guild.id, member.id),
    )
    await DB.commit()

    async with DB.execute(
        "SELECT inviter_id FROM invite_tracking WHERE guild_id=? AND invitee_id=?",
        (guild.id, member.id),
    ) as cursor:
        invite_row = await cursor.fetchone()
    inviter_id = int(invite_row["inviter_id"]) if invite_row and invite_row["inviter_id"] else None
    inviter_text = f"<@{inviter_id}>" if inviter_id else "확인할 수 없어요."

    channel = await get_member_log_channel(guild, "leave_log_channel_id")
    if channel is None:
        return

    left_at = datetime.now(UTC)
    embed = make_embed("멤버 퇴장", color=discord.Color.red())
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.add_field(
        name="유저",
        value=f"{member.mention} ({discord.utils.escape_markdown(member.display_name)})",
        inline=False,
    )
    embed.add_field(name="서버에 들어온 시간", value=discord_time_text(member.joined_at), inline=False)
    embed.add_field(name="서버에서 나간 시간", value=discord_time_text(left_at), inline=False)
    embed.add_field(name="계정 생성일", value=discord_time_text(member.created_at), inline=False)
    embed.add_field(name="초대자", value=inviter_text, inline=False)

    try:
        await channel.send(
            embed=embed,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except (discord.Forbidden, discord.HTTPException) as exc:
        print(f"[{guild.name}] 퇴장 로그 전송 실패: {exc!r}")


@bot.event
async def on_invite_create(invite: discord.Invite) -> None:
    if invite.guild is None:
        return
    async with get_invite_lock(invite.guild.id):
        INVITE_CACHE.setdefault(invite.guild.id, {})[invite.code] = int(invite.uses or 0)


@bot.event
async def on_invite_delete(invite: discord.Invite) -> None:
    if invite.guild is None:
        return
    async with get_invite_lock(invite.guild.id):
        INVITE_CACHE.setdefault(invite.guild.id, {}).pop(invite.code, None)


@bot.event
async def on_ready() -> None:
    global GUILD_COMMANDS_SYNCED_ON_READY
    print(f"로그인 완료: {bot.user} ({bot.user.id if bot.user else 'unknown'})")
    print("우사기 봇이 실행 중입니다.")
    print(f"서버 설정/게임 데이터 저장 위치: {DB_PATH}")

    # 입장 시 초대한 사람을 확인할 수 있도록 현재 초대 링크 사용 횟수를 불러옵니다.
    for guild in bot.guilds:
        await refresh_invite_cache(guild)

    # 새 명령어가 Discord에 즉시 나타나도록 모든 현재 서버에 서버별로 등록합니다.
    # 먼저 전역 명령어 목록을 각 서버에 복사한 뒤 서버별 동기화를 완료하고,
    # 마지막에 전역 명령어를 비워 같은 명령어가 두 번 보이지 않게 합니다.
    if not GUILD_COMMANDS_SYNCED_ON_READY:
        expected_names = {
            "관리자역할",
            "통화방생성채널",
            "통화방생성카테고리",
            "경고로그채널",
            "경고회수로그채널",
            "출첵채널설정",
            "일반채널설정",
            "자동채널",
            "자동채팅내용",
            "욕설설정",
            "자동경고설정",
            "출석일수보상설정",
            "레벨업채널설정",
            "이벤트개최",
            "이벤트종료",
            "티켓관리자역할",
            "인증채널설정",
            "기본역할지정",
            "인증",
            "역할상점설정",
            "역할상점삭제",
            "역할상점목록",
            "차단해제",
            "블랙리스트",
            "입장로그설정",
            "퇴장로그설정",
            "초대인원",
        }
        registered_names = {command.name for command in bot.tree.get_commands()}
        missing_names = expected_names - registered_names
        if missing_names:
            print(f"설정 명령어 코드 등록 누락: {', '.join(sorted(missing_names))}")
        else:
            print("설정 명령어 코드 등록 확인: /관리자역할, /통화방생성채널, /통화방생성카테고리, /경고로그채널, /경고회수로그채널, /출첵채널설정, /일반채널설정, /욕설설정, /욕설목록, /욕설삭제, /자동경고설정, /입장로그설정, /퇴장로그설정, /초대인원, /출석일수보상설정, /레벨업채널설정, /이벤트개최, /이벤트종료, /티켓관리자역할, /인증채널설정, /기본역할지정, /역할상점설정, /역할상점삭제, /역할상점목록, /차단해제, /블랙리스트 목록")

        all_guilds_synced = bool(bot.guilds)
        for guild in bot.guilds:
            try:
                bot.tree.clear_commands(guild=guild)
                bot.tree.copy_global_to(guild=guild)
                guild_synced = await bot.tree.sync(guild=guild)
                guild_names = {command.name for command in guild_synced}
                missing_in_guild = expected_names - guild_names
                if missing_in_guild:
                    all_guilds_synced = False
                    print(f"[{guild.name}] 명령어 동기화 후 누락: {', '.join(sorted(missing_in_guild))}")
                else:
                    print(f"[{guild.name}] 슬래시 명령어 {len(guild_synced)}개 서버별 등록 완료")
            except discord.HTTPException as exc:
                all_guilds_synced = False
                print(f"[{guild.name}] 서버별 명령어 동기화 실패: {exc}")

        # 모든 서버별 동기화가 성공한 경우에만 Discord의 전역 명령어를 정리합니다.
        # 로컬 명령어 정의는 보관해 두어 실행 중 새로 초대된 서버에도 같은 명령어를 복사할 수 있게 합니다.
        if all_guilds_synced:
            global_command_snapshot = list(bot.tree.get_commands())
            try:
                bot.tree.clear_commands(guild=None)
                removed_global = await bot.tree.sync()
                print(f"전역 명령어 정리 완료: {len(removed_global)}개")
                GUILD_COMMANDS_SYNCED_ON_READY = True
            except discord.HTTPException as exc:
                print(f"전역 명령어 정리 실패: {exc}")
            finally:
                # Discord의 전역 등록은 비우되, 코드 내부 명령어 목록은 복구합니다.
                for command in global_command_snapshot:
                    try:
                        bot.tree.add_command(command)
                    except app_commands.CommandAlreadyRegistered:
                        pass
        elif not bot.guilds:
            print("봇이 참여한 서버가 없어 슬래시 명령어를 서버별로 등록하지 못했습니다.")

    await ensure_voice_room_panel()


@bot.event
async def on_guild_join(guild: discord.Guild) -> None:
    """봇이 실행 중 새 서버에 초대되면 해당 서버에도 슬래시 명령어를 등록합니다."""
    await refresh_invite_cache(guild)
    try:
        bot.tree.clear_commands(guild=guild)
        bot.tree.copy_global_to(guild=guild)
        synced = await bot.tree.sync(guild=guild)
        print(f"[{guild.name}] 새 서버 슬래시 명령어 {len(synced)}개 등록 완료")
    except discord.HTTPException as exc:
        print(f"[{guild.name}] 새 서버 명령어 등록 실패: {exc}")


@bot.event
async def on_app_command_completion(
    interaction: discord.Interaction, command: app_commands.Command,
) -> None:
    if interaction.guild_id is not None and not interaction.user.bot:
        await increment_stat("bot_usage_stats", "uses", interaction.guild_id, interaction.user.id)


@bot.event
async def on_command_completion(ctx: commands.Context) -> None:
    if ctx.guild is not None and not ctx.author.bot:
        await increment_stat("bot_usage_stats", "uses", ctx.guild.id, ctx.author.id)


@bot.event
async def on_command_error(ctx: commands.Context, error: commands.CommandError) -> None:
    if isinstance(error, commands.MissingPermissions):
        await ctx.reply("이 명령어는 관리자만 사용할 수 있어요.", mention_author=False)
    elif isinstance(error, commands.NoPrivateMessage):
        await ctx.reply("이 명령어는 서버 안에서만 사용할 수 있어요. 서버 채널에서 실행해 주세요!", mention_author=False)
    elif isinstance(error, commands.CommandNotFound):
        return
    else:
        print(f"Prefix command error: {repr(error)}")
        await ctx.reply("명령어를 실행하다가 문제가 생겼어요. 잠깐 문제가 생겼어요. 조금만 있다가 다시 눌러 주세요!", mention_author=False)


@bot.tree.error
async def on_app_command_error(
    interaction: discord.Interaction,
    error: app_commands.AppCommandError,
) -> None:
    if isinstance(error, app_commands.MissingPermissions):
        message = "관리자만 사용할 수 있는 명령어예요."
    elif isinstance(error, app_commands.NoPrivateMessage):
        message = "이 명령어는 서버 안에서만 사용할 수 있어요. 서버 채널에서 실행해 주세요!"
    elif isinstance(error, app_commands.CheckFailure):
        message = "`/관리자역할`로 지정된 역할이 있거나 서버 관리자라면 사용할 수 있어요."
    else:
        print(f"Slash command error: {repr(error)}")
        message = "명령어를 실행하다가 문제가 생겼어요. 잠깐 문제가 생겼어요. 조금만 있다가 다시 눌러 주세요!"

    try:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except discord.HTTPException:
        pass


# ============================================================
# 4) 출석체크
# ============================================================
WEEKDAYS_KO = ["월요일", "화요일", "수요일", "목요일", "금요일", "토요일", "일요일"]


async def process_attendance_milestone_rewards(
    member: discord.Member, total_attendance: int, streak: int,
) -> list[str]:
    """서버 공통 출석 보상 규칙을 확인하고 각 유저에게 조건별 1회 지급합니다."""
    assert DB is not None

    async with DB.execute(
        "SELECT * FROM attendance_reward_configs WHERE guild_id=? ORDER BY threshold ASC",
        (member.guild.id,),
    ) as cursor:
        configs = await cursor.fetchall()

    granted: list[str] = []

    for config in configs:
        attendance_type = str(config["attendance_type"])
        threshold = int(config["threshold"])
        current_value = total_attendance if attendance_type == "total" else streak
        if current_value < threshold:
            continue

        reward_type = str(config["reward_type"])
        reward_value = str(config["reward_value"])
        label = "누적 출석" if attendance_type == "total" else "연속 출석"

        # 동일 유저의 중복 출석 처리나 동시 요청으로 보상이 중복 지급되지 않게 직렬화합니다.
        async with ATTENDANCE_REWARD_LOCK:
            async with DB.execute(
                "SELECT 1 FROM attendance_reward_claims "
                "WHERE guild_id=? AND user_id=? AND attendance_type=? AND threshold=?",
                (member.guild.id, member.id, attendance_type, threshold),
            ) as cursor:
                already_claimed = await cursor.fetchone()
            if already_claimed:
                continue

            try:
                if reward_type == "role":
                    role = member.guild.get_role(int(reward_value))
                    if role is None:
                        raise ValueError(f"보상 역할을 찾을 수 없음: {reward_value}")
                    if role.is_default() or role.managed:
                        raise ValueError("기본 역할 또는 연동 역할은 보상으로 지급할 수 없어요.")
                    bot_member = member.guild.me
                    if bot_member is None or not bot_member.guild_permissions.manage_roles or role >= bot_member.top_role:
                        raise ValueError("봇의 역할 관리 권한 또는 역할 순서를 확인해 주세요.")

                    if role not in member.roles:
                        await member.add_roles(
                            role,
                            reason=f"{label} {threshold}일 달성 보상",
                        )

                    await DB.execute(
                        "INSERT OR IGNORE INTO attendance_reward_claims "
                        "(guild_id, user_id, attendance_type, threshold, claimed_at) VALUES (?, ?, ?, ?, ?)",
                        (member.guild.id, member.id, attendance_type, threshold, datetime.now(KST).isoformat()),
                    )
                    await DB.commit()
                    reward_text = f"역할 **{role.name}**"

                elif reward_type == "coins":
                    amount = int(reward_value)
                    await DB.execute("BEGIN IMMEDIATE")
                    async with DB.execute(
                        "INSERT OR IGNORE INTO attendance_reward_claims "
                        "(guild_id, user_id, attendance_type, threshold, claimed_at) VALUES (?, ?, ?, ?, ?)",
                        (member.guild.id, member.id, attendance_type, threshold, datetime.now(KST).isoformat()),
                    ) as claim_cursor:
                        claimed = claim_cursor.rowcount == 1
                    if claimed:
                        await DB.execute(
                            "UPDATE users SET coins=coins+? WHERE guild_id=? AND user_id=?",
                            (amount, member.guild.id, member.id),
                        )
                    await DB.commit()
                    if not claimed:
                        continue
                    reward_text = f"**{amount:,}엔**"

                elif reward_type == "exp":
                    amount = int(reward_value)
                    await DB.execute("BEGIN IMMEDIATE")
                    async with DB.execute(
                        "INSERT OR IGNORE INTO attendance_reward_claims "
                        "(guild_id, user_id, attendance_type, threshold, claimed_at) VALUES (?, ?, ?, ?, ?)",
                        (member.guild.id, member.id, attendance_type, threshold, datetime.now(KST).isoformat()),
                    ) as claim_cursor:
                        claimed = claim_cursor.rowcount == 1

                    if claimed:
                        async with DB.execute(
                            "SELECT level, exp FROM users WHERE guild_id=? AND user_id=?",
                            (member.guild.id, member.id),
                        ) as user_cursor:
                            user_row = await user_cursor.fetchone()
                        old_level = int(user_row["level"])
                        new_level = old_level
                        new_exp = int(user_row["exp"]) + amount
                        while new_exp >= required_exp(new_level):
                            new_exp -= required_exp(new_level)
                            new_level += 1
                        await DB.execute(
                            "UPDATE users SET exp=?, level=? WHERE guild_id=? AND user_id=?",
                            (new_exp, new_level, member.guild.id, member.id),
                        )
                    await DB.commit()
                    if not claimed:
                        continue
                    if new_level > old_level:
                        await announce_level_up(member, old_level, new_level)
                    reward_text = f"**{amount:,} EXP**"

                else:
                    raise ValueError(f"알 수 없는 출석 보상 종류: {reward_type}")

            except Exception as exc:
                # DB 트랜잭션 중 오류가 발생했다면 미완료 작업을 롤백합니다.
                try:
                    await DB.rollback()
                except Exception:
                    pass
                print(
                    f"출석 보상 지급 실패 ({member.id}, {attendance_type}, {threshold}): {exc!r}"
                )
                continue

        granted.append(f"{label} {threshold}일 출석 보상: {reward_text}")

    return granted


@bot.tree.command(
    name="출석일수보상설정",
    description="출석 기록을 기준으로 멤버에게 지급할 보상을 설정해요.",
)
@app_commands.describe(
    attendance_type="누적 출석과 연속 출석 중 어떤 기록을 기준으로 할까요?",
    days="몇 일째 출석했을 때 보상을 지급할까요?",
    reward_type="어떤 보상을 지급할까요? 역할·엔·EXP 중에서 선택해 주세요.",
    role="역할 보상을 선택했다면 지급할 역할을 골라 주세요.",
    amount="엔 또는 EXP를 선택했다면 지급할 수량을 입력해 주세요.",
)
@app_commands.rename(
    attendance_type="출석종류",
    days="출석일수",
    reward_type="보상종류",
    role="역할",
    amount="개수",
)
@app_commands.choices(
    attendance_type=[
        app_commands.Choice(name="누적 출석", value="total"),
        app_commands.Choice(name="연속 출석", value="streak"),
    ],
    reward_type=[
        app_commands.Choice(name="역할", value="role"),
        app_commands.Choice(name="엔", value="coins"),
        app_commands.Choice(name="EXP", value="exp"),
    ],
)
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_set_attendance_milestone_reward(
    interaction: discord.Interaction,
    attendance_type: app_commands.Choice[str],
    days: app_commands.Range[int, 1, 100000],
    reward_type: app_commands.Choice[str],
    role: discord.Role | None = None,
    amount: app_commands.Range[int, 1, 1_000_000_000] | None = None,
) -> None:
    assert DB is not None and interaction.guild is not None

    if reward_type.value == "role":
        if role is None or amount is not None:
            await interaction.response.send_message(
                "역할 보상으로 설정할 때는 역할만 선택해 주세요.", ephemeral=True,
            )
            return
        if role.is_default() or role.managed:
            await interaction.response.send_message(
                "기본 역할이나 디스코드 연동 역할은 보상으로 지급할 수 없어요.", ephemeral=True,
            )
            return
        bot_member = interaction.guild.me
        if bot_member is None or not bot_member.guild_permissions.manage_roles or role >= bot_member.top_role:
            await interaction.response.send_message(
                "봇에 역할 관리 권한이 있는지, 보상 역할이 봇의 최고 역할보다 아래에 있는지 확인해 주세요.",
                ephemeral=True,
            )
            return
        reward_value = str(role.id)
        reward_description = f"역할 {role.mention}"
    else:
        if amount is None or role is not None:
            await interaction.response.send_message(
                "엔이나 EXP를 보상으로 줄 거라면 지급할 수량도 함께 입력해 주세요!", ephemeral=True,
            )
            return
        reward_value = str(amount)
        reward_description = f"{amount:,}{'엔' if reward_type.value == 'coins' else ' EXP'}"

    await DB.execute(
        "INSERT INTO attendance_reward_configs "
        "(guild_id, attendance_type, threshold, reward_type, reward_value) "
        "VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(guild_id, attendance_type, threshold) DO UPDATE SET "
        "reward_type=excluded.reward_type, reward_value=excluded.reward_value",
        (
            interaction.guild.id,
            attendance_type.value,
            days,
            reward_type.value,
            reward_value,
        ),
    )
    await DB.commit()

    kind_text = "누적 출석" if attendance_type.value == "total" else "연속 출석"
    await interaction.response.send_message(
        f"✅ {kind_text} {days}일 보상을 등록했어요.\n"
        f"보상은 **{reward_description}**이에요.\n\n"
        "앞으로 이 조건을 달성한 멤버에게 자동으로 지급돼요.",
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def run_attendance(member: discord.Member) -> tuple[discord.Embed | None, str | None]:
    assert DB is not None
    row = await ensure_user(member.guild.id, member.id)
    now = datetime.now(UTC)
    now_ts = now.timestamp()

    last_ts = row["last_attendance"]
    if last_ts is not None:
        remaining = ATTENDANCE_COOLDOWN_SECONDS - (now_ts - float(last_ts))
        if remaining > 0:
            return None, f"아직 출석 쿨타임이 남아 있어요. **{format_duration(remaining)}** 뒤에 다시 출석할 수 있으니 조금만 기다려 주세요!"

    today_kst = now.astimezone(KST).date()
    old_streak = int(row["streak"])
    new_streak = old_streak

    if last_ts is None:
        new_streak = 1
    else:
        previous_day = datetime.fromtimestamp(float(last_ts), KST).date()
        if previous_day == today_kst:
            # 같은 날짜에 12시간이 지나 다시 출석한 경우 연속 일수는 증가시키지 않는다.
            new_streak = max(1, old_streak)
        elif previous_day == today_kst - timedelta(days=1):
            new_streak = old_streak + 1
        else:
            new_streak = 1

    total = int(row["total_attendance"]) + 1
    attendance_reward = await boosted_coin_amount(member.guild.id, member.id, ATTENDANCE_COINS)
    async with DB.execute(
        """
        UPDATE users
        SET coins=coins+?, total_attendance=?, streak=?, last_attendance=?
        WHERE guild_id=? AND user_id=?
          AND (last_attendance IS NULL OR last_attendance <= ?)
        """,
        (
            attendance_reward, total, new_streak, now_ts,
            member.guild.id, member.id,
            now_ts - ATTENDANCE_COOLDOWN_SECONDS,
        ),
    ) as cursor:
        updated = cursor.rowcount == 1
    await DB.commit()
    if not updated:
        latest = await ensure_user(member.guild.id, member.id)
        last = latest["last_attendance"]
        remaining = ATTENDANCE_COOLDOWN_SECONDS - (now_ts - float(last or now_ts))
        return None, f"아직 출석 쿨타임이 남아 있어요. **{format_duration(remaining)}** 뒤에 다시 출석할 수 있으니 조금만 기다려 주세요!"
    attendance_exp_reward, _ = await award_exp(member, ATTENDANCE_EXP)
    milestone_rewards = await process_attendance_milestone_rewards(member, total, new_streak)

    date_text = f"{today_kst.month}월 {today_kst.day}일 {WEEKDAYS_KO[today_kst.weekday()]}"
    embed = make_embed("✅ 출석 체크", color=discord.Color.green())
    embed.description = (
        f"✅ **{date_text}** 출석 도장 찍었어요! 오늘도 와 줘서 고마워요.\n"
        f"📅 누적 출석: **{total}회**\n"
        f"🔥 연속 출석: **{new_streak}회**\n\n"
        f"🪙 엔 **+{attendance_reward:,}**" + (" (2배 적용)\n" if attendance_reward > ATTENDANCE_COINS else "\n") +
        f"✨ EXP **+{attendance_exp_reward:,}**" + (" (2배 적용)" if attendance_exp_reward > ATTENDANCE_EXP else "")
    )
    if milestone_rewards:
        embed.add_field(name="🎁 출석 달성 추가 보상", value="\n".join(milestone_rewards)[:1024], inline=False)
    embed.set_author(name=member.display_name, icon_url=member.display_avatar.url)
    embed.set_thumbnail(url=member.display_avatar.url)
    return embed, None


@bot.tree.command(name="출석체크", description="출석 도장을 찍고 엔과 EXP를 받아 가요! 12시간마다 한 번씩 참여할 수 있어요.")
async def slash_attendance(interaction: discord.Interaction) -> None:
    if not isinstance(interaction.user, discord.Member) or interaction.guild is None:
        await interaction.response.send_message("이 기능은 서버 안에서만 쓸 수 있어요. 서버 채널에서 다시 이용해 주세요!", ephemeral=True)
        return
    embed, error = await run_attendance(interaction.user)
    if error:
        await interaction.response.send_message(error, ephemeral=False)
    else:
        await interaction.response.send_message(
            embed=embed,
            ephemeral=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )


@bot.command(name="우나")
@commands.guild_only()
async def prefix_una_attendance(ctx: commands.Context) -> None:
    """!우나: 공개 채널에 출석 결과를 표시합니다."""
    if not isinstance(ctx.author, discord.Member):
        await ctx.send("이 기능은 서버 안에서만 쓸 수 있어요. 서버 채널에서 다시 이용해 주세요!")
        return
    embed, error = await run_attendance(ctx.author)
    if error:
        await ctx.send(error, allowed_mentions=discord.AllowedMentions.none())
    else:
        await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())


# ============================================================
# 5) 상점 UI
# ============================================================
async def purchase_exp(interaction: discord.Interaction, price: int, amount: int) -> None:
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message("서버 안에서만 이용할 수 있어요. 서버 채널에서 다시 실행해 주세요!", ephemeral=True)
        return

    member = interaction.user

    if not await try_spend_coins(interaction.guild.id, member.id, price):
        await interaction.response.send_message(
            f"앗, 엔이 조금 모자라요. 이 상품은 **{price:,}엔**이 필요해요!",
            ephemeral=True,
        )
        return

    await add_exp(member, amount)
    row = await ensure_user(interaction.guild.id, member.id)

    embed = make_embed(
        "✨ EXP를 구매했어요!",
        f"✨ **{amount:,} EXP**를 구매했어요.\n"
        f"현재 레벨: **Lv. {row['level']}**\n"
        f"남은 EXP: **{row['exp']:,}**\n"
        f"남은 엔: **{row['coins']:,}엔**",
        discord.Color.green(),
    )

    await interaction.response.send_message(embed=embed, ephemeral=True)


async def purchase_exp_boost(interaction: discord.Interaction) -> None:
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message("서버 안에서만 이용할 수 있어요. 서버 채널에서 다시 실행해 주세요!", ephemeral=True)
        return

    guild_id, user_id = interaction.guild.id, interaction.user.id

    remaining = await exp_boost_remaining(guild_id, user_id)
    if remaining > 0:
        await interaction.response.send_message(
            embed=make_embed(
                "✨ EXP 2배 적용 중",
                f"EXP 2배 효과가 이미 켜져 있어요!\n**{format_duration(remaining)}** 동안 더 적용돼요. 이번 구매로 엔은 빠져나가지 않았어요.",
                discord.Color.gold(),
            ),
            ephemeral=True,
        )
        return

    if not await try_spend_coins(guild_id, user_id, EXP_BOOST_PRICE):
        row = await ensure_user(guild_id, user_id)
        await interaction.response.send_message(
            f"EXP 2배를 이용하려면 **{EXP_BOOST_PRICE:,}엔**이 필요해요. 지금 잔액은 **{int(row['coins']):,}엔**이에요.",
            ephemeral=True,
        )
        return

    activated, remaining = await activate_exp_boost(guild_id, user_id)
    if not activated:
        # 동시에 여러 번 눌러 효과가 이미 시작된 경우 차감한 엔을 돌려줍니다.
        await add_coins(guild_id, user_id, EXP_BOOST_PRICE)
        embed = make_embed(
            "✨ EXP 2배 적용 중",
            f"EXP 2배 효과가 이미 적용 중이에요!\n남은 시간: **{format_duration(remaining)}**\n엔은 환불했어요.",
            discord.Color.gold(),
        )
    else:
        row = await ensure_user(guild_id, user_id)
        embed = make_embed(
            "✨ EXP 2배를 구매했어요!",
            f"**{EXP_BOOST_PRICE:,}엔**을 사용했어요.\n"
            f"앞으로 **{format_duration(EXP_BOOST_SECONDS)}** 동안 채팅·음성·출석으로 받는 EXP가 2배가 돼요!\n"
            f"(EXP 구매에는 적용되지 않아요.)\n"
            f"남은 엔: **{int(row['coins']):,}엔**",
            discord.Color.green(),
        )
    await interaction.response.send_message(embed=embed, ephemeral=True)


class ExpShopView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

        for index, (price, amount, label) in enumerate(EXP_SHOP_ITEMS):
            button = discord.ui.Button(
                label=f"{label} · {price:,}엔",
                style=discord.ButtonStyle.success,
                custom_id=f"una:exp_shop:buy:{amount}",
                row=min(index, 3),
            )

            async def callback(
                interaction: discord.Interaction,
                p: int = price,
                a: int = amount,
            ) -> None:
                await purchase_exp(interaction, p, a)

            button.callback = callback
            self.add_item(button)

        boost_button = discord.ui.Button(
            label=f"EXP 2배 · {EXP_BOOST_PRICE:,}엔",
            style=discord.ButtonStyle.primary,
            custom_id="una:exp_shop:boost",
            row=4,
        )
        boost_button.callback = purchase_exp_boost
        self.add_item(boost_button)

        close_button = discord.ui.Button(
            label="닫기",
            style=discord.ButtonStyle.secondary,
            custom_id="una:exp_shop:close",
            row=4,
        )

        async def close_callback(interaction: discord.Interaction) -> None:
            await interaction.response.edit_message(
                content="EXP 상점 창을 닫았어요.",
                embed=None,
                view=None,
            )

        close_button.callback = close_callback
        self.add_item(close_button)


async def get_role_shop_items(guild_id: int) -> list[tuple[int, int, str]]:
    """해당 서버의 역할 상점 상품을 가격순으로 가져옵니다."""
    assert DB is not None
    async with DB.execute(
        "SELECT role_id, price FROM role_shop_items WHERE guild_id=? ORDER BY price ASC, role_id ASC",
        (guild_id,),
    ) as cursor:
        rows = await cursor.fetchall()
    return [(int(row["role_id"]), int(row["price"]), "") for row in rows]


async def purchase_role(interaction: discord.Interaction, role_id: int) -> None:
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message("서버 안에서만 이용할 수 있어요. 서버 채널에서 다시 실행해 주세요!", ephemeral=True)
        return

    assert DB is not None
    async with DB.execute(
        "SELECT price FROM role_shop_items WHERE guild_id=? AND role_id=?",
        (interaction.guild.id, role_id),
    ) as cursor:
        item = await cursor.fetchone()
    if item is None:
        await interaction.response.send_message(
            "아쉽지만 이 역할은 더 이상 판매하지 않아요. 상점을 새로 열어 최신 목록을 확인해 주세요!",
            ephemeral=True,
        )
        return

    member = interaction.user
    role = interaction.guild.get_role(role_id)
    if role is None or role.is_default() or role.managed:
        await interaction.response.send_message(
            "서버에서 해당 역할을 찾지 못했어요. 역할이 삭제된 건 아닌지 확인해 주세요!",
            ephemeral=True,
        )
        return

    bot_member = interaction.guild.get_member(bot.user.id) if bot.user else None
    if bot_member is None or role >= bot_member.top_role:
        await interaction.response.send_message(
            "이 역할은 봇보다 위에 있어서 지급할 수 없어요. 관리자에게 역할 순서를 조정해 달라고 해 주세요!",
            ephemeral=True,
        )
        return

    if role in member.roles:
        await interaction.response.send_message("이 역할은 이미 가지고 있어요! 다른 상품도 구경해 보세요.", ephemeral=True)
        return

    price = int(item["price"])
    if not await try_spend_coins(interaction.guild.id, member.id, price):
        await interaction.response.send_message(
            f"앗, 엔이 조금 모자라요. 이 상품은 **{price:,}엔**이 필요해요!",
            ephemeral=True,
        )
        return

    try:
        await member.add_roles(role, reason="역할 상점 구매")
    except (discord.Forbidden, discord.HTTPException):
        # 역할 지급에 실패하면 엔을 돌려줍니다.
        await add_coins(interaction.guild.id, member.id, price)
        await interaction.response.send_message(
            "역할을 지급하지 못해서 사용한 엔은 다시 돌려드렸어요. 봇 권한과 역할 순서를 확인해 주세요!",
            ephemeral=True,
        )
        return

    row = await ensure_user(interaction.guild.id, member.id)
    embed = make_embed(
        "🎉 역할을 구매했어요! 장착도 완료했어요.",
        f"**{role.name}** 역할이 지급됐어요!\n남은 엔: **{int(row['coins']):,}엔**",
        discord.Color.green(),
    )
    await interaction.response.send_message(embed=embed, ephemeral=True)


class RoleShopView(discord.ui.View):
    def __init__(self, items: list[tuple[int, int, str]]) -> None:
        super().__init__(timeout=180)

        # Discord 컴포넌트 제한(행당 5개, 총 25개)에 맞춰 최대 24개 역할을 표시합니다.
        for index, (role_id, price, label) in enumerate(items[:24]):
            button = discord.ui.Button(
                label=f"{label[:42]} · {price:,}엔",
                style=discord.ButtonStyle.primary,
                custom_id=f"una:role_shop:buy:{role_id}",
                row=index // 5,
            )

            async def callback(
                interaction: discord.Interaction,
                selected_role_id: int = role_id,
            ) -> None:
                await purchase_role(interaction, selected_role_id)

            button.callback = callback
            self.add_item(button)

        close_button = discord.ui.Button(
            label="닫기",
            style=discord.ButtonStyle.secondary,
            custom_id="una:role_shop:close",
            row=4,
        )

        async def close_callback(interaction: discord.Interaction) -> None:
            await interaction.response.edit_message(
                content="역할 상점 창을 닫았어요.",
                embed=None,
                view=None,
            )

        close_button.callback = close_callback
        self.add_item(close_button)


class LowShopView(discord.ui.View):
    """로우 상점: 라멘으로 15분 동안 획득 엔을 2배로 만들 수 있습니다."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(
        label="라멘먹기",
        style=discord.ButtonStyle.success,
        custom_id="una:low_shop:ramen",
        row=0,
    )
    async def eat_ramen(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("서버 안에서만 이용할 수 있어요. 서버 채널에서 다시 실행해 주세요!", ephemeral=True)
            return

        remaining = await money_boost_remaining(interaction.guild.id, interaction.user.id)
        if remaining > 0:
            embed = make_embed(
                "🍜 라멘 효과 적용 중",
                f"엔 2배 효과가 이미 적용 중이에요!\n남은 시간: **{format_duration(remaining)}**\n추가 엔은 차감되지 않았어요.",
                discord.Color.gold(),
            )
            await interaction.response.edit_message(embed=embed, view=self)
            return

        ramen_price = 500
        if not await try_spend_coins(interaction.guild.id, interaction.user.id, ramen_price):
            row = await ensure_user(interaction.guild.id, interaction.user.id)
            await interaction.response.send_message(
                f"라멘 가격은 **{ramen_price:,}엔**이에요. 현재 엔: **{int(row['coins']):,}엔**",
                ephemeral=True,
            )
            return

        activated, remaining = await activate_ramen_boost(interaction.guild.id, interaction.user.id)
        if not activated:
            # 동시에 여러 번 눌러 효과가 이미 시작된 경우 차감한 엔을 돌려줍니다.
            await add_coins(interaction.guild.id, interaction.user.id, ramen_price)
            embed = make_embed(
                "🍜 라멘 효과 적용 중",
                f"엔 2배 효과가 이미 적용 중이에요!\n남은 시간: **{format_duration(remaining)}**\n엔은 환불했어요.",
                discord.Color.gold(),
            )
        else:
            row = await ensure_user(interaction.guild.id, interaction.user.id)
            embed = make_embed(
                "🍜 라멘을 먹었어요!",
                f"**{ramen_price:,}엔**을 사용했어요.\n앞으로 15분 동안 엔을 2배로 받을 수 있어요!\n남은 엔: **{int(row['coins']):,}엔**",
                discord.Color.green(),
            )
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(
        label="닫기",
        style=discord.ButtonStyle.secondary,
        custom_id="una:low_shop:close",
        row=0,
    )
    async def close(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.edit_message(content="로우 상점 창을 닫았어요.", embed=None, view=None)


class ShopRootView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="역할 상점", style=discord.ButtonStyle.primary, custom_id="una:shop:roles", row=0)
    async def role_shop(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("서버 안에서만 이용할 수 있어요. 서버 채널에서 다시 실행해 주세요!", ephemeral=True)
            return
        configured_items = await get_role_shop_items(interaction.guild.id)
        visible_items: list[tuple[int, int, str]] = []
        for role_id, price, _ in configured_items:
            role = interaction.guild.get_role(role_id)
            if role is not None and not role.is_default() and not role.managed:
                visible_items.append((role_id, price, role.name))
        if not visible_items:
            await interaction.response.send_message(
                "아직 판매 중인 역할이 없어요. 상점에 상품이 등록되면 여기에서 보여 드릴게요!",
                ephemeral=True,
            )
            return
        listing = "\n".join(
            f"• **{label}** — **{price:,}엔**"
            for _, price, label in visible_items[:24]
        )
        embed = make_embed("역할 상점", f"원하는 역할을 선택해 주세요. 가격도 함께 확인할 수 있어요.\n\n{listing}")
        await interaction.response.send_message(
            embed=embed,
            view=RoleShopView(visible_items),
            ephemeral=True,
        )

    @discord.ui.button(label="EXP 상점", style=discord.ButtonStyle.success, custom_id="una:shop:exp", row=0)
    async def exp_shop(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        embed = make_embed(
            "EXP 상점",
            "엔으로 EXP를 구매할 수 있어요.\n\n"
            "✨ 100 EXP — **1,000엔**\n"
            "✨ 500 EXP — **5,000엔**\n"
            "✨ 1,000 EXP — **10,000엔**\n"
            "✨ 10,000 EXP — **100,000엔**\n"
            "✨ 100,000 EXP — **1,000,000엔**\n\n"
            f"⚡ EXP 2배 ({format_duration(EXP_BOOST_SECONDS)}) — **{EXP_BOOST_PRICE:,}엔**\n"
            "채팅·음성·출석으로 받는 EXP가 2배가 돼요. (EXP 구매에는 적용되지 않아요.)",
        )
        await interaction.response.send_message(embed=embed, view=ExpShopView(), ephemeral=True)

    @discord.ui.button(label="로우", style=discord.ButtonStyle.primary, custom_id="una:shop:low", row=0)
    async def low_shop(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        embed = make_embed(
            "🍜 로우 상점",
            "라멘은 **500엔**이에요. 먹으면 15분 동안 엔을 2배로 받을 수 있어요.\n이미 효과가 적용 중이면 남은 시간을 알려 드릴게요.",
        )
        await interaction.response.send_message(embed=embed, view=LowShopView(), ephemeral=True)

    @discord.ui.button(label="닫기", style=discord.ButtonStyle.secondary, custom_id="una:shop:close", row=0)
    async def close(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.edit_message(content="상점 창을 닫았어요.", embed=None, view=None)


@bot.tree.command(name="상점", description="모아 둔 엔으로 마음에 드는 역할이나 EXP를 구매해 보세요.")
@app_commands.guild_only()
async def slash_shop(interaction: discord.Interaction) -> None:
    embed = make_embed("🛒 우사기 마켓", "어떤 상점을 둘러볼까요?\n\n🍜 로우 상점에서 라멘을 먹으면 15분 동안 받는 엔이 2배가 돼요.")
    await interaction.response.send_message(embed=embed, view=ShopRootView(), ephemeral=True)


@bot.tree.command(name="역할상점설정", description="역할 상점에 상품을 추가해요. 이미 등록된 역할이면 가격만 새로 바뀌어요.")
@app_commands.describe(role="상점에 올릴 역할을 선택해 주세요.", price="역할 가격을 엔으로 입력해 주세요.")
@app_commands.rename(role="역할", price="가격")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_role_shop_set(
    interaction: discord.Interaction,
    role: discord.Role,
    price: app_commands.Range[int, 1, 1_000_000_000],
) -> None:
    assert DB is not None and interaction.guild is not None
    if role.is_default() or role.managed:
        await interaction.response.send_message(
            "@everyone이나 디스코드 연동 역할, 봇이 관리하는 역할은 상점에서 판매할 수 없어요.",
            ephemeral=True,
        )
        return
    bot_member = interaction.guild.get_member(bot.user.id) if bot.user else None
    if bot_member is None or role >= bot_member.top_role:
        await interaction.response.send_message(
            "봇의 최고 역할보다 아래에 있는 역할만 상점에 올릴 수 있어요. 역할 순서를 확인해 주세요!",
            ephemeral=True,
        )
        return
    async with DB.execute(
        "SELECT COUNT(*) FROM role_shop_items WHERE guild_id=?",
        (interaction.guild.id,),
    ) as cursor:
        count_row = await cursor.fetchone()
    async with DB.execute(
        "SELECT 1 FROM role_shop_items WHERE guild_id=? AND role_id=?",
        (interaction.guild.id, role.id),
    ) as cursor:
        existing = await cursor.fetchone()
    if not existing and count_row and int(count_row[0]) >= 24:
        await interaction.response.send_message(
            "역할 상점에는 상품을 최대 24개까지 등록할 수 있어요. 기존 상품을 정리한 뒤 다시 등록해 주세요!",
            ephemeral=True,
        )
        return
    await DB.execute(
        "INSERT INTO role_shop_items (guild_id, role_id, price) VALUES (?, ?, ?) "
        "ON CONFLICT(guild_id, role_id) DO UPDATE SET price=excluded.price",
        (interaction.guild.id, role.id, price),
    )
    await DB.commit()
    await interaction.response.send_message(
        f"✅ **{role.name}** 역할을 상점에 등록했어요. 가격은 **{price:,}엔**이에요.\n"
        "이미 등록된 역할이라면 새 가격으로 바뀌었어요.",
        ephemeral=True,
    )


@bot.tree.command(name="역할상점삭제", description="역할 상점에서 더 이상 판매하지 않을 역할을 내려요.")
@app_commands.describe(role="상점에서 내릴 역할을 선택해 주세요.")
@app_commands.rename(role="역할")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_role_shop_remove(
    interaction: discord.Interaction,
    role: discord.Role,
) -> None:
    assert DB is not None and interaction.guild is not None
    cursor = await DB.execute(
        "DELETE FROM role_shop_items WHERE guild_id=? AND role_id=?",
        (interaction.guild.id, role.id),
    )
    await DB.commit()
    if cursor.rowcount:
        message = f"**{role.name}** 역할을 역할 상점에서 제거했어요."
    else:
        message = "이 역할은 현재 역할 상점에 등록되어 있지 않아요."
    await interaction.response.send_message(message, ephemeral=True)


@bot.tree.command(name="역할상점목록", description="지금 역할 상점에서 판매 중인 상품과 가격을 한눈에 확인해요.")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_role_shop_list(interaction: discord.Interaction) -> None:
    assert interaction.guild is not None
    items = await get_role_shop_items(interaction.guild.id)
    lines = []
    for role_id, price, _ in items:
        role = interaction.guild.get_role(role_id)
        lines.append(f"• {role.name if role else f'삭제된 역할 ({role_id})'} — **{price:,}엔**")
    description = "\n".join(lines) if lines else "등록된 역할이 아직 없어요. `/역할상점설정`으로 먼저 추가해 주세요."
    await interaction.response.send_message(
        embed=make_embed("역할 상점 설정 목록", description),
        ephemeral=True,
    )



# ============================================================
# 6) 경고 및 처벌
# ============================================================
AUTOMOD_SYSTEM_ACTOR = "시스템 자동 모더레이션"
AUTOMOD_BEHAVIORS = {
    "repeat_message": "도배",
    "attendance_channel": "명령어채널 규칙 위반",
    "general_channel": "일반채널 규칙 위반",
    "profanity": "욕설 사용",
}
REPEAT_MESSAGE_THRESHOLD = 5
REPEAT_MESSAGE_WINDOW_SECONDS = 180
REPEAT_MESSAGE_TRACKER: dict[tuple[int, int, int, str], dict[str, object]] = {}


async def create_warning_records(
    guild: discord.Guild,
    member: discord.Member,
    amount: int,
    reason: str,
    moderator_name: str,
    moderator_id: int | None = None,
) -> tuple[int, list[aiosqlite.Row], datetime]:
    """경고 이력을 기록하고 활성 경고 수 및 이력을 반환합니다."""
    assert DB is not None
    await ensure_user(guild.id, member.id)
    issued_at = datetime.now(KST)
    async with DB.execute(
        "SELECT COALESCE(MAX(warning_number), 0) FROM warning_history "
        "WHERE guild_id=? AND user_id=?",
        (guild.id, member.id),
    ) as cursor:
        last_row = await cursor.fetchone()
    first_number = (int(last_row[0] or 0) if last_row else 0) + 1
    created_at = f"{issued_at.year}/{issued_at.month}/{issued_at.day} {issued_at:%H:%M:%S}"
    await DB.executemany(
        "INSERT INTO warning_history "
        "(guild_id, user_id, warning_number, reason, created_at, is_active, moderator_id, moderator_name) "
        "VALUES (?, ?, ?, ?, ?, 1, ?, ?)",
        [
            (guild.id, member.id, first_number + offset, reason, created_at, moderator_id, moderator_name)
            for offset in range(amount)
        ],
    )
    total = await get_active_warning_count(guild.id, member.id)
    await DB.execute(
        "UPDATE users SET warnings=? WHERE guild_id=? AND user_id=?",
        (total, guild.id, member.id),
    )
    await DB.commit()
    async with DB.execute(
        "SELECT warning_number, reason, created_at, moderator_name "
        "FROM warning_history WHERE guild_id=? AND user_id=? AND is_active=1 "
        "ORDER BY warning_number ASC",
        (guild.id, member.id),
    ) as cursor:
        records = await cursor.fetchall()
    return total, records, issued_at


async def get_automod_warning_amount(guild_id: int, behavior: str) -> int:
    """행동별 자동 경고 횟수를 반환합니다. 예전 처벌 형식 설정은 1회 경고로 처리합니다."""
    assert DB is not None
    async with DB.execute(
        "SELECT action_json FROM automod_rules WHERE guild_id=? AND behavior=?",
        (guild_id, behavior),
    ) as cursor:
        row = await cursor.fetchone()
    if row is None:
        return 1
    try:
        rule = json.loads(str(row["action_json"]))
        amount = int(rule.get("amount", 1)) if isinstance(rule, dict) else 1
    except (TypeError, ValueError, json.JSONDecodeError, AttributeError):
        amount = 1
    return max(1, min(100, amount))


async def get_automod_bad_words(guild_id: int) -> list[str]:
    assert DB is not None
    async with DB.execute(
        "SELECT word FROM automod_bad_words WHERE guild_id=? ORDER BY LENGTH(word) DESC, word ASC",
        (guild_id,),
    ) as cursor:
        rows = await cursor.fetchall()
    return [str(row["word"]) for row in rows if str(row["word"]).strip()]


def contains_automod_word(content: str, words: list[str]) -> bool:
    """메시지에 서버에서 등록한 필터 단어가 포함되어 있는지 확인합니다."""
    return any(
        bool(re.search(re.escape(word), content, flags=re.IGNORECASE))
        for word in words
        if word
    )


def repeated_message_reached(message: discord.Message) -> bool:
    """같은 사용자가 같은 채널에 동일 메시지를 3분 안에 5회 보내면 한 번 감지합니다."""
    content = re.sub(r"\s+", " ", message.content).strip().casefold()
    if not content:
        return False
    now = time.time()
    key = (message.guild.id, message.channel.id, message.author.id, content)
    state = REPEAT_MESSAGE_TRACKER.get(key)
    if (
        not isinstance(state, dict)
        or now - float(state.get("last_at", 0)) > REPEAT_MESSAGE_WINDOW_SECONDS
    ):
        REPEAT_MESSAGE_TRACKER[key] = {
            "count": 1, "last_at": now, "warned": False,
        }
        return False

    state["count"] = int(state.get("count", 1)) + 1
    state["last_at"] = now
    if int(state["count"]) >= REPEAT_MESSAGE_THRESHOLD and not bool(state.get("warned")):
        state["warned"] = True
        return True

    if len(REPEAT_MESSAGE_TRACKER) > 10000:
        for old_key, old_state in list(REPEAT_MESSAGE_TRACKER.items()):
            if now - float(old_state.get("last_at", 0)) > REPEAT_MESSAGE_WINDOW_SECONDS * 2:
                REPEAT_MESSAGE_TRACKER.pop(old_key, None)
    return False


async def issue_automatic_warning(
    guild: discord.Guild,
    member: discord.Member,
    behavior: str,
    reason: str,
) -> str:
    """행동별로 설정된 횟수만큼 경고를 기록하고 기존 누적 처벌 설정을 적용합니다."""
    amount = await get_automod_warning_amount(guild.id, behavior)
    total, warning_records, issued_at = await create_warning_records(
        guild, member, amount, reason, AUTOMOD_SYSTEM_ACTOR, None,
    )

    # 행동별 처벌을 따로 지정하지 않고, 기존 /처벌설정의 누적 경고 기준만 적용합니다.
    settings = await get_guild_settings(guild.id)
    threshold, threshold_action = current_punishment(total, settings["punishments"])
    if threshold_action is None:
        punishment_text = f"자동 경고 {amount}회 적용 (추가 처벌 없음)"
        result_text = punishment_text
    else:
        punishment_text = f"누적 {threshold}회 기준: {punishment_label(threshold_action)}"
        result_text = await apply_punishment(
            member, threshold_action, reason, amount, total, issued_at, warning_records,
        )

    await send_warning_log(
        guild, member, amount, total, reason, punishment_text, AUTOMOD_SYSTEM_ACTOR,
    )
    return result_text


def current_punishment(warnings: int, settings: dict) -> tuple[int | None, dict | None]:
    if warnings <= 0 or not isinstance(settings, dict):
        return None, None
    applicable: list[int] = []
    for key, value in settings.items():
        try:
            threshold = int(key)
        except (TypeError, ValueError):
            continue
        if threshold <= warnings and isinstance(value, dict):
            applicable.append(threshold)
    if not applicable:
        return None, None
    threshold = max(applicable)
    return threshold, settings[str(threshold)]


def punishment_label(action: dict) -> str:
    action_type = action.get("type")
    if action_type == "warning":
        return "경고만"
    if action_type == "dm":
        return "DM 경고"
    if action_type == "timeout":
        seconds = int(action.get("seconds", 0))
        return f"타임아웃 {format_duration(seconds)}"
    if action_type == "ban":
        return "영구 서버 밴"
    return "설정되지 않은 처벌"


async def apply_punishment(
    member: discord.Member,
    action: dict,
    reason: str,
    amount: int,
    current_total: int,
    issued_at: datetime,
    warning_records: list[aiosqlite.Row],
) -> str:
    try:
        action_type = action.get("type")
        if action_type == "dm":
            try:
                history_lines = [
                    f"{record['created_at'].split(' ', 1)[0]} 경고 {index} : 사유 : {record['reason']} : 처리자 : {record['moderator_name']}"
                    for index, record in enumerate(warning_records, start=1)
                ]
                history_text = "\n".join(history_lines) if history_lines else "기록 없음"

                # 임베드 필드는 1,024자 제한이므로 최근 기록을 중심으로 표시합니다.
                if len(history_text) > 1000:
                    kept_lines: list[str] = []
                    used = 0
                    for line in reversed(history_lines):
                        if used + len(line) + 1 > 950:
                            break
                        kept_lines.append(line)
                        used += len(line) + 1
                    history_text = "오래된 기록은 일부 생략했어요.\n" + "\n".join(reversed(kept_lines))

                issued_text = (
                    f"{issued_at.year}/{issued_at.month}/{issued_at.day} "
                    f"{issued_at:%H:%M}"
                )
                embed = discord.Embed(
                    title="⚠️ 경고가 부여됐어요",
                    description=f"{member.display_name}님, '{member.guild.name}'에서 경고를 {amount}회 받았어요.",
                    color=discord.Color.orange(),
                )
                embed.add_field(name="사유", value=reason[:1024] or "-", inline=False)
                embed.add_field(name="일시", value=issued_text, inline=False)
                embed.add_field(name="현재 누적 경고", value=f"{current_total}회", inline=True)
                embed.add_field(name="이번에 받은 경고", value=f"{amount}회", inline=True)
                embed.add_field(name="경고 내역", value=history_text, inline=False)
                await member.send(embed=embed)
                return "DM으로 경고 내용을 전달했어요."
            except discord.Forbidden:
                return "DM을 보내지 못했어요. 상대방이 DM을 받지 않도록 설정했을 수 있어요."
        if action_type == "timeout":
            seconds = int(action.get("seconds", 0))
            if seconds < 1 or seconds > 28 * 24 * 60 * 60:
                return "설정된 타임아웃 시간이 올바르지 않아요. 1초부터 28일 사이로 설정해 주세요."
            await member.timeout(timedelta(seconds=seconds), reason=reason)
            return f"{format_duration(seconds)} 동안 타임아웃 처리했어요."
        if action_type == "ban":
            await member.guild.ban(member, reason=reason, delete_message_seconds=0)
            return "서버에서 차단했어요."
        return "적용할 처벌 설정을 찾지 못했어요. `/처벌설정`을 다시 확인해 주세요."
    except discord.Forbidden:
        return "처벌을 적용하지 못했어요. 봇의 권한과 역할 순서를 확인해 주세요."
    except discord.HTTPException as exc:
        return "처벌을 적용하다가 문제가 생겼어요. 잠깐 문제가 생겼어요. 조금만 있다가 다시 눌러 주세요!"


async def send_deleted_message_log(
    message: discord.Message,
    original_content: str,
    deletion_reason: str,
) -> None:
    """자동 모더레이션으로 삭제된 메시지를 지정된 로그 채널에 임베드로 기록합니다."""
    if message.guild is None:
        return
    settings = await get_guild_settings(message.guild.id)
    configured_channel_id = settings.get("chat_log_channel_id")
    if not configured_channel_id:
        return

    log_channel = message.guild.get_channel(int(configured_channel_id))
    if log_channel is None:
        try:
            log_channel = await message.guild.fetch_channel(int(configured_channel_id))
        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
            print(f"채팅 로그 채널을 찾지 못함: {configured_channel_id} ({exc!r})")
            return
    if not isinstance(log_channel, discord.TextChannel) or log_channel.guild.id != message.guild.id:
        return

    author_label = getattr(message.author, "display_name", str(message.author))
    embed = make_embed("🗑️ 자동 삭제 메시지 로그", color=discord.Color.orange())
    if getattr(message.author, "display_avatar", None):
        embed.set_thumbnail(url=message.author.display_avatar.url)
    embed.add_field(
        name="작성자",
        value=f"{discord.utils.escape_markdown(author_label)} ({message.author.mention})\n`{message.author.id}`",
        inline=False,
    )
    embed.add_field(
        name="채널",
        value=f"{message.channel.mention} (`{message.channel.id}`)",
        inline=True,
    )
    embed.add_field(name="삭제 사유", value=deletion_reason[:1024], inline=True)

    safe_content = discord.utils.escape_mentions(original_content.strip()) or "(내용 없음)"
    # 메시지 원문은 필드 제한(1,024자)에 맞춰 분할해 기록합니다.
    chunks = [safe_content[i:i + 500] for i in range(0, len(safe_content), 500)] or ["(내용 없음)"]
    for index, chunk in enumerate(chunks[:4], 1):
        field_name = "삭제된 메시지" if index == 1 else f"삭제된 메시지 (계속 {index})"
        embed.add_field(name=field_name, value=chunk, inline=False)

    if message.attachments:
        attachment_text = "\n".join(
            f"[{discord.utils.escape_markdown(attachment.filename)}]({attachment.url})"
            for attachment in message.attachments
        )
        embed.add_field(name="첨부 파일", value=attachment_text[:1024], inline=False)

    created_timestamp = int(message.created_at.timestamp())
    embed.add_field(name="작성 시각", value=f"<t:{created_timestamp}:F>", inline=True)
    embed.add_field(name="메시지 ID", value=f"`{message.id}`", inline=True)
    embed.add_field(name="메시지 링크", value=message.jump_url, inline=False)
    try:
        await log_channel.send(
            embed=embed,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except (discord.Forbidden, discord.HTTPException) as exc:
        print(f"삭제 메시지 로그 전송 실패: {exc!r}")


async def send_warning_log(
    guild: discord.Guild,
    member: discord.Member,
    amount: int,
    total: int,
    reason: str,
    punishment_text: str,
    moderator_name: str,
) -> None:
    settings = await get_guild_settings(guild.id)
    configured_channel_id = settings.get("warning_log_channel_id")
    if not configured_channel_id:
        return
    channel_id = int(configured_channel_id)
    channel = guild.get_channel(channel_id)
    if channel is None:
        try:
            channel = await guild.fetch_channel(channel_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
            print(f"경고 로그 채널을 찾지 못함: {channel_id} ({exc!r})")
            return
    if not isinstance(channel, discord.TextChannel) or channel.guild.id != guild.id:
        print(f"경고 로그 채널이 같은 서버의 텍스트 채널이 아닙니다: {channel_id}")
        return
    embed = make_embed("⚠️ 경고 로그", color=discord.Color.orange())
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.add_field(name="유저", value=f"{member.mention}\n{member} (`{member.id}`)", inline=False)
    embed.add_field(name="이번에 받은 경고", value=f"{amount}회", inline=True)
    embed.add_field(name="누적 경고", value=f"{total}회", inline=True)
    embed.add_field(name="사유", value=reason[:1024], inline=False)
    embed.add_field(name="경고 처리자", value=moderator_name[:256] or "알 수 없음", inline=False)
    embed.add_field(name="현재 처벌", value=punishment_text, inline=False)
    await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())


async def send_warning_remove_log(
    guild: discord.Guild,
    member: discord.Member,
    removed: int,
    old_total: int,
    new_total: int,
    moderator: discord.abc.User,
) -> None:
    settings = await get_guild_settings(guild.id)
    channel_id = settings.get("warning_remove_log_channel_id")
    if not channel_id:
        return
    channel = guild.get_channel(int(channel_id))
    if channel is None:
        try:
            channel = await guild.fetch_channel(int(channel_id))
        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
            print(f"경고 회수 로그 채널을 찾지 못함: {channel_id} ({exc!r})")
            return
    if not isinstance(channel, discord.TextChannel) or channel.guild.id != guild.id:
        return

    embed = make_embed("🧹 경고 회수 로그", color=discord.Color.green())
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.add_field(name="대상 유저", value=f"{member.mention}\n{member} (`{member.id}`)", inline=False)
    embed.add_field(name="회수한 경고", value=f"{removed}회", inline=True)
    embed.add_field(name="회수 전 경고", value=f"{old_total}회", inline=True)
    embed.add_field(name="회수 후 경고", value=f"{new_total}회", inline=True)
    embed.add_field(name="처리 관리자", value=f"{moderator.mention} (`{moderator.id}`)", inline=False)
    try:
        await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
    except (discord.Forbidden, discord.HTTPException) as exc:
        print(f"경고 회수 로그 전송 실패: {exc!r}")


async def send_all_warning_clear_log(
    guild: discord.Guild, affected_users: int, removed_total: int, moderator: discord.abc.User,
) -> None:
    settings = await get_guild_settings(guild.id)
    channel_id = settings.get("warning_remove_log_channel_id")
    if not channel_id:
        return
    channel = guild.get_channel(int(channel_id))
    if channel is None:
        try:
            channel = await guild.fetch_channel(int(channel_id))
        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
            print(f"경고 회수 로그 채널을 찾지 못함: {channel_id} ({exc!r})")
            return
    if not isinstance(channel, discord.TextChannel) or channel.guild.id != guild.id:
        return

    embed = make_embed("🧹 전체 경고 회수 로그", color=discord.Color.green())
    embed.add_field(name="경고가 회수된 유저", value=f"{affected_users:,}명", inline=True)
    embed.add_field(name="회수된 경고 합계", value=f"{removed_total:,}회", inline=True)
    embed.add_field(name="처리 관리자", value=f"{moderator.mention} (`{moderator.id}`)", inline=False)
    try:
        await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
    except (discord.Forbidden, discord.HTTPException) as exc:
        print(f"전체 경고 회수 로그 전송 실패: {exc!r}")


@bot.tree.command(name="관리자역할", description="지정한 역할을 가진 멤버가 봇 관리 명령어를 사용할 수 있게 해요.")
@app_commands.default_permissions(administrator=True)
@app_commands.describe(role="봇 관리 권한을 부여할 역할을 선택해 주세요.")
@app_commands.rename(role="역할")
@app_commands.checks.has_permissions(administrator=True)
@app_commands.guild_only()
async def slash_set_admin_role(interaction: discord.Interaction, role: discord.Role) -> None:
    assert DB is not None and interaction.guild is not None
    await get_guild_settings(interaction.guild.id)
    await DB.execute(
        "UPDATE guild_settings SET admin_role_id=? WHERE guild_id=?",
        (role.id, interaction.guild.id),
    )
    await DB.commit()
    await interaction.response.send_message(
        f"✅ 관리자 역할을 {role.mention}(으)로 설정했어요. 이 역할 보유자는 봇 관리 명령어를 사용할 수 있어요.",
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def remove_existing_voice_panel(guild: discord.Guild) -> None:
    """설정된 패널 채널을 바꾸기 전에 이전 패널 메시지를 정리합니다."""
    assert DB is not None
    settings = await get_guild_settings(guild.id)
    old_channel_id = settings.get("voice_panel_channel_id")
    panel_key = f"voice_room:{guild.id}"
    async with DB.execute(
        "SELECT panel_key, message_id FROM bot_panels WHERE panel_key IN (?, 'voice_room') "
        "ORDER BY CASE WHEN panel_key=? THEN 0 ELSE 1 END LIMIT 1",
        (panel_key, panel_key),
    ) as cursor:
        row = await cursor.fetchone()
    if row is not None:
        old_channel = guild.get_channel(int(old_channel_id)) if old_channel_id else None
        if old_channel is None and old_channel_id:
            try:
                old_channel = await guild.fetch_channel(int(old_channel_id))
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                old_channel = None
        if isinstance(old_channel, discord.TextChannel):
            try:
                old_message = await old_channel.fetch_message(int(row["message_id"]))
                await old_message.delete()
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass
        await DB.execute("DELETE FROM bot_panels WHERE panel_key=?", (str(row["panel_key"]),))
        await DB.commit()


@bot.tree.command(name="통화방생성채널", description="통화방 만들기 버튼을 보여줄 채널을 지정해요.")
@app_commands.describe(channel="통화방 만들기 버튼을 올릴 채널을 선택해 주세요.")
@app_commands.rename(channel="채널")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_set_voice_panel_channel(
    interaction: discord.Interaction,
    channel: discord.TextChannel,
) -> None:
    assert DB is not None and interaction.guild is not None
    await interaction.response.defer(ephemeral=True, thinking=True)
    await remove_existing_voice_panel(interaction.guild)
    await get_guild_settings(interaction.guild.id)
    await DB.execute(
        "UPDATE guild_settings SET voice_panel_channel_id=? WHERE guild_id=?",
        (channel.id, interaction.guild.id),
    )
    await DB.commit()
    VOICE_PANEL_READY_GUILDS.discard(interaction.guild.id)
    await ensure_voice_room_panel(interaction.guild)
    await interaction.followup.send(
        f"✅ 통화방 생성 임베드 채널을 {channel.mention}(으)로 설정했어요.",
        ephemeral=True,
    )


@bot.tree.command(name="통화방생성카테고리", description="새 통화방이 생성될 카테고리를 지정해요.")
@app_commands.describe(category="통화방을 모아둘 카테고리를 골라 주세요.")
@app_commands.rename(category="카테고리")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_set_voice_category(
    interaction: discord.Interaction,
    category: discord.CategoryChannel,
) -> None:
    assert DB is not None and interaction.guild is not None
    await get_guild_settings(interaction.guild.id)
    await DB.execute(
        "UPDATE guild_settings SET voice_category_id=? WHERE guild_id=?",
        (category.id, interaction.guild.id),
    )
    await DB.commit()
    await interaction.response.send_message(
        f"✅ 새 통화방을 {category.name} 카테고리에 생성하도록 설정했어요.",
        ephemeral=True,
    )


@bot.tree.command(name="출첵채널설정", description="출석체크를 진행할 채널을 지정해요. 이 채널에서는 `!우나`와 `/출석체크`만 사용할 수 있어요.")
@app_commands.describe(channel="출석체크 전용으로 사용할 채널을 선택해 주세요.")
@app_commands.rename(channel="채널")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_set_attendance_channel(
    interaction: discord.Interaction,
    channel: discord.TextChannel,
) -> None:
    assert DB is not None and interaction.guild is not None
    await get_guild_settings(interaction.guild.id)
    await DB.execute(
        "UPDATE guild_settings SET attendance_channel_id=? WHERE guild_id=?",
        (channel.id, interaction.guild.id),
    )
    await DB.commit()
    await interaction.response.send_message(
        f"✅ 출석체크 전용 채널을 {channel.mention}(으)로 설정했어요. 이곳에서는 `!우나`와 `/출석체크`만 허용돼요.",
        ephemeral=True,
    )


@bot.tree.command(name="일반채널설정", description="일반 채팅 채널을 등록해요. 여러 채널을 등록할 수 있고, 해당 채널에서는 명령어 사용이 제한돼요.")
@app_commands.describe(channel="일반 채팅 채널을 선택해 주세요.")
@app_commands.rename(channel="채널")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_set_general_channel(
    interaction: discord.Interaction,
    channel: discord.TextChannel,
) -> None:
    assert DB is not None and interaction.guild is not None
    settings = await get_guild_settings(interaction.guild.id)
    configured_ids = {
        int(value) for value in settings.get("general_channel_ids", [])
    }
    if channel.id in configured_ids:
        await interaction.response.send_message(
            f"ℹ️ {channel.mention} 채널은 이미 일반 채널로 등록되어 있어요."
            f" 현재 등록된 채널: {len(configured_ids)}개",
            ephemeral=True,
        )
        return

    configured_ids.add(channel.id)
    await DB.execute(
        "UPDATE guild_settings SET general_channel_ids=? WHERE guild_id=?",
        (json.dumps(sorted(configured_ids)), interaction.guild.id),
    )
    await DB.commit()
    mentions = " ".join(
        f"<#{channel_id}>" for channel_id in sorted(configured_ids)
    )
    await interaction.response.send_message(
        f"✅ {channel.mention} 채널을 일반 채널로 추가했어요.\n"
        f"이제 등록된 {len(configured_ids)}개 채널에서 접두사 명령어를 사용할 수 없어요.\n"
        f"**등록된 채널:** {mentions}",
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.tree.command(name="자동채널", description="자동 메시지를 보낼 채널을 등록해요. 서버에 여러 채널을 설정할 수 있어요.")
@app_commands.describe(channel="자동 메시지를 보낼 텍스트 채널을 선택해 주세요.")
@app_commands.rename(channel="채널")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_add_auto_chat_channel(
    interaction: discord.Interaction,
    channel: discord.TextChannel,
) -> None:
    assert DB is not None and interaction.guild is not None
    if channel.guild.id != interaction.guild.id:
        await interaction.response.send_message("다른 서버의 채널은 등록할 수 없어요. 이 서버에 있는 채널을 선택해 주세요!", ephemeral=True)
        return

    await DB.execute(
        "INSERT OR IGNORE INTO auto_chat_settings "
        "(guild_id, channel_id, content, interval_seconds, next_send_at, updated_at) "
        "VALUES (?, ?, '', 3600, NULL, ?)",
        (interaction.guild.id, channel.id, datetime.now(UTC).isoformat()),
    )
    await DB.commit()

    async with DB.execute(
        "SELECT content, interval_seconds FROM auto_chat_settings WHERE guild_id=? AND channel_id=?",
        (interaction.guild.id, channel.id),
    ) as cursor:
        row = await cursor.fetchone()

    if row is not None and str(row["content"] or "").strip():
        status = (
            f"이미 등록된 채널이에요. 현재 자동 메시지는 "
            f"**{format_duration(int(row['interval_seconds']))}**마다 전송돼요."
        )
    else:
        status = "이제 이 채널에서 `/자동채팅내용`을 실행해 메시지와 발송 주기를 설정해 주세요."

    async with DB.execute(
        "SELECT COUNT(*) FROM auto_chat_settings WHERE guild_id=?",
        (interaction.guild.id,),
    ) as cursor:
        count_row = await cursor.fetchone()
    channel_count = int(count_row[0] or 0) if count_row else 0

    await interaction.response.send_message(
        f"✅ {channel.mention} 채널을 자동 채팅 채널로 등록했어요.\n{status}\n"
        f"현재 등록된 채널: **{channel_count}개**",
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.tree.command(name="자동채팅내용", description="현재 채널에 자동으로 올릴 메시지와 반복 주기를 설정해요.")
@app_commands.describe(
    content="자동으로 보낼 메시지 내용이에요.",
    interval="발송 주기예요. 예: 30분, 2시간, 1일",
)
@app_commands.rename(content="채팅", interval="주기")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_set_auto_chat_content(
    interaction: discord.Interaction,
    content: str,
    interval: str,
) -> None:
    assert DB is not None and interaction.guild is not None
    channel = interaction.channel
    if not isinstance(channel, discord.TextChannel):
        await interaction.response.send_message(
            "자동 메시지를 보낼 일반 텍스트 채널에서 이 명령어를 실행해 주세요!",
            ephemeral=True,
        )
        return

    message_content = content.strip()
    if not message_content:
        await interaction.response.send_message("정해진 시간마다 보낼 메시지를 적어 주세요!", ephemeral=True)
        return
    if len(message_content) > 3900:
        await interaction.response.send_message(
            "임베드에 담을 내용은 3,900자 이내로 작성해 주세요!",
            ephemeral=True,
        )
        return

    interval_seconds = parse_event_duration(interval)
    if interval_seconds is None:
        await interaction.response.send_message(
            "주기를 이해하지 못했어요. `30분`, `2시간`, `1일`처럼 알아보기 쉽게 입력해 주세요!",
            ephemeral=True,
        )
        return
    if interval_seconds < 60:
        await interaction.response.send_message(
            "자동 메시지는 최소 1분 간격으로 보낼 수 있어요. 주기를 조금 늘려 주세요!",
            ephemeral=True,
        )
        return
    if interval_seconds > 365 * 24 * 60 * 60:
        await interaction.response.send_message(
            "발송 주기는 최대 365일까지 설정할 수 있어요. 기간을 다시 확인해 주세요!",
            ephemeral=True,
        )
        return

    async with DB.execute(
        "SELECT 1 FROM auto_chat_settings WHERE guild_id=? AND channel_id=?",
        (interaction.guild.id, channel.id),
    ) as cursor:
        registered = await cursor.fetchone()
    if registered is None:
        await interaction.response.send_message(
            f"{channel.mention} 채널은 아직 등록되지 않았어요. 먼저 `/자동채널`에서 이 채널을 추가해 주세요.",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return

    next_send_at = time.time() + interval_seconds
    await DB.execute(
        "UPDATE auto_chat_settings SET content=?, interval_seconds=?, next_send_at=?, updated_at=? "
        "WHERE guild_id=? AND channel_id=?",
        (
            message_content,
            interval_seconds,
            next_send_at,
            datetime.now(UTC).isoformat(),
            interaction.guild.id,
            channel.id,
        ),
    )
    await DB.commit()

    preview = make_embed("🐰 우사기 자동 채팅", message_content, discord.Color.from_rgb(90, 160, 210))
    preview.set_footer(text=f"자동 발송 · {format_duration(interval_seconds)}마다")
    await interaction.response.send_message(
        f"✅ {channel.mention} 채널의 자동 메시지를 설정했어요.\n"
        f"첫 메시지는 **{format_duration(interval_seconds)} 후** 전송되고, 이후 같은 주기로 반복돼요.",
        embed=preview,
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.tree.command(name="욕설설정", description="등록한 단어가 포함된 메시지를 자동으로 삭제하고 경고를 부여해요.")
@app_commands.describe(word="감지해 즉시 삭제할 단어를 입력해 주세요.")
@app_commands.rename(word="단어")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_add_automod_bad_word(
    interaction: discord.Interaction,
    word: str,
) -> None:
    assert DB is not None and interaction.guild is not None
    cleaned = word.strip()
    if not cleaned or len(cleaned) > 50:
        await interaction.response.send_message("단어는 1~50자 사이로 입력해 주세요!", ephemeral=True)
        return
    await DB.execute(
        "INSERT OR IGNORE INTO automod_bad_words (guild_id, word, added_by, created_at) VALUES (?, ?, ?, ?)",
        (interaction.guild.id, cleaned, interaction.user.id, datetime.now(KST).isoformat()),
    )
    await DB.commit()
    await interaction.response.send_message(
        f"✅ `{discord.utils.escape_markdown(cleaned)}` 단어를 자동 필터에 등록했어요. 이후 해당 단어가 포함된 메시지는 즉시 삭제되고 자동 경고돼요.",
        ephemeral=True,
    )


@bot.tree.command(name="욕설목록", description="이 서버의 자동 필터에 어떤 단어가 등록돼 있는지 확인해요.")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_list_automod_bad_words(interaction: discord.Interaction) -> None:
    """서버에 등록된 욕설 필터 단어를 관리자에게만 비공개로 보여 줍니다."""
    assert interaction.guild is not None
    words = await get_automod_bad_words(interaction.guild.id)
    if not words:
        await interaction.response.send_message(
            "아직 등록된 필터 단어가 없어요. `/욕설설정`으로 관리할 단어를 추가해 보세요!",
            ephemeral=True,
        )
        return

    # 임베드 설명 길이 제한을 넘지 않도록 페이지별로 나눕니다.
    lines = [f"{index}. `{discord.utils.escape_markdown(word)}`" for index, word in enumerate(words, 1)]
    pages: list[list[str]] = []
    current_page: list[str] = []
    current_length = 0
    for line in lines:
        added_length = len(line) + 1
        if current_page and current_length + added_length > 3800:
            pages.append(current_page)
            current_page = []
            current_length = 0
        current_page.append(line)
        current_length += added_length
    if current_page:
        pages.append(current_page)

    for page_index, page_lines in enumerate(pages, 1):
        embed = make_embed(
            "🚫 등록된 욕설 필터 목록",
            "\n".join(page_lines),
            discord.Color.orange(),
        )
        embed.set_footer(text=f"총 {len(words)}개 · {page_index}/{len(pages)}페이지")
        if page_index == 1:
            await interaction.response.send_message(embed=embed, ephemeral=True)
        else:
            await interaction.followup.send(embed=embed, ephemeral=True)


@bot.tree.command(name="욕설삭제", description="자동 필터에서 더 이상 사용하지 않을 단어를 삭제해요.")
@app_commands.describe(word="자동 필터에서 삭제할 단어를 정확히 입력해 주세요.")
@app_commands.rename(word="단어")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_remove_automod_bad_word(
    interaction: discord.Interaction,
    word: str,
) -> None:
    """선택한 서버의 자동 필터 단어 한 개를 삭제합니다."""
    assert DB is not None and interaction.guild is not None
    cleaned = word.strip()
    if not cleaned or len(cleaned) > 50:
        await interaction.response.send_message(
            "삭제할 단어를 1~50자 사이로 입력해 주세요!",
            ephemeral=True,
        )
        return

    cursor = await DB.execute(
        "DELETE FROM automod_bad_words WHERE guild_id=? AND word=?",
        (interaction.guild.id, cleaned),
    )
    await DB.commit()

    if cursor.rowcount < 1:
        await interaction.response.send_message(
            f"`{discord.utils.escape_markdown(cleaned)}` 단어는 자동 필터 목록에 등록되어 있지 않아요. `/욕설목록`에서 등록된 단어를 확인해 주세요.",
            ephemeral=True,
        )
        return

    await interaction.response.send_message(
        f"✅ `{discord.utils.escape_markdown(cleaned)}` 단어를 자동 필터 목록에서 삭제했어요. 이제 이 단어만으로는 자동 삭제 및 경고가 발생하지 않아요.",
        ephemeral=True,
    )


@bot.tree.command(name="자동경고설정", description="자동으로 감지한 행동별로 경고를 몇 회 부여할지 정해요.")
@app_commands.describe(
    behavior="경고 횟수를 설정할 자동 감지 행동을 선택해 주세요.",
    warning="해당 행동이 감지될 때 부여할 경고 횟수를 입력해 주세요. (1~100회)",
)
@app_commands.rename(behavior="행동", warning="경고")
@app_commands.choices(
    behavior=[
        app_commands.Choice(name="도배", value="repeat_message"),
        app_commands.Choice(name="명령어채널 규칙 위반", value="attendance_channel"),
        app_commands.Choice(name="일반채널 규칙 위반", value="general_channel"),
        app_commands.Choice(name="욕설 사용", value="profanity"),
    ],
)
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_set_automod_rule(
    interaction: discord.Interaction,
    behavior: app_commands.Choice[str],
    warning: app_commands.Range[int, 1, 100],
) -> None:
    assert DB is not None and interaction.guild is not None
    rule = {"type": "warning", "amount": int(warning)}
    await DB.execute(
        "INSERT INTO automod_rules (guild_id, behavior, action_json) VALUES (?, ?, ?) "
        "ON CONFLICT(guild_id, behavior) DO UPDATE SET action_json=excluded.action_json",
        (interaction.guild.id, behavior.value, json.dumps(rule, ensure_ascii=False)),
    )
    await DB.commit()
    await interaction.response.send_message(
        f"✅ **{behavior.name}** 행동이 감지되면 경고 **{warning}회**를 부여할게요. "
        "이후 처벌은 기존 `/처벌설정`의 누적 경고 기준에 따라 적용돼요.",
        ephemeral=True,
    )


@bot.tree.command(name="채팅로그", description="자동 필터가 삭제한 메시지 기록을 모아둘 채널을 지정해요.")
@app_commands.describe(channel="삭제된 메시지 로그를 임베드로 보낼 채널을 선택해 주세요.")
@app_commands.rename(channel="채널")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_set_chat_log_channel(
    interaction: discord.Interaction,
    channel: discord.TextChannel,
) -> None:
    assert DB is not None and interaction.guild is not None
    await get_guild_settings(interaction.guild.id)
    await DB.execute(
        "UPDATE guild_settings SET chat_log_channel_id=? WHERE guild_id=?",
        (channel.id, interaction.guild.id),
    )
    await DB.commit()
    await interaction.response.send_message(
        f"✅ 삭제된 메시지 로그를 {channel.mention}(으)로 보내도록 설정했어요.",
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.tree.command(name="경고로그채널", description="새 경고가 등록될 때 기록을 보낼 채널을 지정해요.")
@app_commands.describe(channel="경고 기록을 올릴 채널을 선택해 주세요.")
@app_commands.rename(channel="채널")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_set_warning_log_channel(
    interaction: discord.Interaction,
    channel: discord.TextChannel,
) -> None:
    assert DB is not None and interaction.guild is not None
    await get_guild_settings(interaction.guild.id)
    await DB.execute(
        "UPDATE guild_settings SET warning_log_channel_id=? WHERE guild_id=?",
        (channel.id, interaction.guild.id),
    )
    await DB.commit()
    await interaction.response.send_message(
        f"✅ 경고 로그 채널을 {channel.mention}(으)로 설정했어요.", ephemeral=True
    )


@bot.tree.command(name="경고회수로그채널", description="경고를 회수했을 때 기록을 남길 채널을 지정해요.")
@app_commands.describe(channel="경고 회수 기록을 올릴 채널을 선택해 주세요.")
@app_commands.rename(channel="채널")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_set_warning_remove_log_channel(
    interaction: discord.Interaction,
    channel: discord.TextChannel,
) -> None:
    assert DB is not None and interaction.guild is not None
    await get_guild_settings(interaction.guild.id)
    await DB.execute(
        "UPDATE guild_settings SET warning_remove_log_channel_id=? WHERE guild_id=?",
        (channel.id, interaction.guild.id),
    )
    await DB.commit()
    await interaction.response.send_message(
        f"✅ 경고 회수 로그 채널을 {channel.mention}(으)로 설정했어요.", ephemeral=True
    )


@bot.tree.command(name="입장로그설정", description="새 멤버가 들어왔을 때 입장 로그를 보낼 채널을 정해요.")
@app_commands.describe(channel="입장 로그를 올릴 채널을 선택해 주세요.")
@app_commands.rename(channel="채널")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_set_join_log_channel(
    interaction: discord.Interaction,
    channel: discord.TextChannel,
) -> None:
    assert DB is not None and interaction.guild is not None
    await get_guild_settings(interaction.guild.id)
    await DB.execute(
        "UPDATE guild_settings SET join_log_channel_id=? WHERE guild_id=?",
        (channel.id, interaction.guild.id),
    )
    await DB.commit()
    await interaction.response.send_message(
        f"✅ 입장 로그를 {channel.mention}(으)로 보내도록 설정했어요.", ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.tree.command(name="퇴장로그설정", description="멤버가 서버를 떠났을 때 퇴장 기록을 남길 채널을 정해요.")
@app_commands.describe(channel="퇴장 로그를 올릴 채널을 선택해 주세요.")
@app_commands.rename(channel="채널")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_set_leave_log_channel(
    interaction: discord.Interaction,
    channel: discord.TextChannel,
) -> None:
    assert DB is not None and interaction.guild is not None
    await get_guild_settings(interaction.guild.id)
    await DB.execute(
        "UPDATE guild_settings SET leave_log_channel_id=? WHERE guild_id=?",
        (channel.id, interaction.guild.id),
    )
    await DB.commit()
    await interaction.response.send_message(
        f"✅ 퇴장 로그를 {channel.mention}(으)로 보내도록 설정했어요.", ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.tree.command(name="초대인원", description="선택한 멤버가 지금까지 몇 명을 초대했는지 확인해요.")
@app_commands.describe(member="초대한 사람을 선택해 주세요.")
@app_commands.rename(member="유저이름")
@app_commands.guild_only()
async def slash_invite_count(
    interaction: discord.Interaction,
    member: discord.Member,
) -> None:
    assert DB is not None and interaction.guild is not None
    async with DB.execute(
        "SELECT COUNT(*) AS total, COALESCE(SUM(is_active), 0) AS active "
        "FROM invite_tracking WHERE guild_id=? AND inviter_id=?",
        (interaction.guild.id, member.id),
    ) as cursor:
        row = await cursor.fetchone()

    total_invites = int(row["total"] or 0) if row else 0
    active_invites = int(row["active"] or 0) if row else 0
    departed_invites = max(0, total_invites - active_invites)

    embed = make_embed(
        f"📨 {member.display_name}님의 초대 현황",
        f"{member.mention}님이 초대한 인원이에요.",
        discord.Color.blurple(),
    )
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.add_field(name="총 초대 인원", value=f"**{total_invites:,}명**", inline=True)
    embed.add_field(name="현재 서버에 있는 인원", value=f"**{active_invites:,}명**", inline=True)
    embed.add_field(name="서버를 나간 인원", value=f"**{departed_invites:,}명**", inline=True)
    embed.set_footer(text="초대 인원은 봇이 기록을 모으기 시작한 시점부터 계산돼요.")
    await interaction.response.send_message(
        embed=embed, allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.tree.command(name="기본역할지정", description="인증을 마친 멤버에게 자동으로 지급할 기본 역할을 정해요.")
@app_commands.describe(role="인증 완료 후 지급할 역할을 선택해 주세요.")
@app_commands.rename(role="역할")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_set_default_verification_role(
    interaction: discord.Interaction,
    role: discord.Role,
) -> None:
    assert DB is not None and interaction.guild is not None

    if role.is_default() or role.managed:
        await interaction.response.send_message(
            "@everyone 역할이나 봇/연동 관리 역할은 기본 역할로 지정할 수 없어요.",
            ephemeral=True,
        )
        return

    bot_member = interaction.guild.me
    if bot_member is None or not bot_member.guild_permissions.manage_roles or role >= bot_member.top_role:
        await interaction.response.send_message(
            "봇의 역할 관리 권한을 확인하고, 지급할 역할보다 봇의 역할을 위로 올려 주세요.",
            ephemeral=True,
        )
        return

    await get_guild_settings(interaction.guild.id)
    await DB.execute(
        "UPDATE guild_settings SET default_role_id=? WHERE guild_id=?",
        (role.id, interaction.guild.id),
    )
    await DB.commit()

    await interaction.response.send_message(
        f"✅ 인증 완료 시 지급할 기본 역할을 {role.mention}(으)로 설정했어요.",
        ephemeral=True,
    )


@bot.tree.command(name="인증채널설정", description="멤버들이 인증을 진행할 채널을 지정해요.")
@app_commands.describe(channel="인증 버튼을 사용할 채널을 선택해 주세요.")
@app_commands.rename(channel="채널")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_set_verification_channel(
    interaction: discord.Interaction,
    channel: discord.TextChannel,
) -> None:
    assert DB is not None and interaction.guild is not None

    settings = await get_guild_settings(interaction.guild.id)

    # 과거 방식으로 게시했던 공개 인증 패널이 기록되어 있으면 기존 채널에서 제거합니다.
    panel_key = f"verification:{interaction.guild.id}"
    async with DB.execute(
        "SELECT message_id FROM bot_panels WHERE panel_key=?", (panel_key,)
    ) as cursor:
        panel_row = await cursor.fetchone()

    if panel_row is not None:
        old_channel_id = settings.get("verification_channel_id")
        old_channel = interaction.guild.get_channel(int(old_channel_id)) if old_channel_id else None
        if old_channel is None and old_channel_id:
            try:
                old_channel = await interaction.guild.fetch_channel(int(old_channel_id))
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                old_channel = None

        if isinstance(old_channel, discord.TextChannel):
            try:
                old_message = await old_channel.fetch_message(int(panel_row["message_id"]))
                await old_message.delete()
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass

        await DB.execute("DELETE FROM bot_panels WHERE panel_key=?", (panel_key,))

    await DB.execute(
        "UPDATE guild_settings SET verification_channel_id=? WHERE guild_id=?",
        (channel.id, interaction.guild.id),
    )
    await DB.commit()

    await interaction.response.send_message(
        f"✅ 인증 채널을 {channel.mention}(으)로 설정했어요. 이제 해당 채널에서 `/인증`을 입력하면 본인에게만 인증 버튼이 전송돼요.",
        ephemeral=True,
    )


@bot.tree.command(name="인증", description="인증 버튼을 눌러 서버 역할을 받을 수 있어요.")
@app_commands.guild_only()
async def slash_verification(interaction: discord.Interaction) -> None:
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message(
            "이 기능은 서버 안에서만 쓸 수 있어요. 서버 채널에서 다시 이용해 주세요!", ephemeral=True
        )
        return

    settings = await get_guild_settings(interaction.guild.id)
    configured_channel_id = settings.get("verification_channel_id")
    if not configured_channel_id:
        await interaction.response.send_message(
            "인증 채널이 아직 설정되지 않았어요. 서버 관리자에게 먼저 설정해 달라고 해 주세요!",
            ephemeral=True,
        )
        return

    if interaction.channel_id != int(configured_channel_id):
        await interaction.response.send_message(
            f"인증은 <#{int(configured_channel_id)}> 채널에서만 진행할 수 있어요.",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return

    if interaction.user.bot:
        await interaction.response.send_message(
            "봇 계정은 인증 대상이 아니에요!", ephemeral=True
        )
        return

    role_id = settings.get("default_role_id")
    if not role_id:
        await interaction.response.send_message(
            "인증 역할이 아직 준비되지 않았어요. 서버 관리자에게 설정을 부탁해 주세요!",
            ephemeral=True,
        )
        return

    role = interaction.guild.get_role(int(role_id))
    if role is None:
        await interaction.response.send_message(
            "설정된 인증 역할을 찾지 못했어요. 관리자에게 역할이 삭제되거나 변경되지 않았는지 확인해 달라고 해 주세요!",
            ephemeral=True,
        )
        return

    if role in interaction.user.roles:
        await interaction.response.send_message(
            "이미 인증을 마친 상태예요. 역할도 잘 적용되어 있어요!", ephemeral=True
        )
        return

    embed = make_embed(
        "🔐 사용자 인증",
        "아래 버튼을 눌러 인증을 마쳐 주세요.\n인증 버튼은 본인에게만 보여요.",
        discord.Color.green(),
    )
    await interaction.response.send_message(
        embed=embed,
        view=VerificationButtonView(interaction.user.id),
        ephemeral=True,
    )

@bot.tree.command(name="레벨업채널설정", description="멤버의 레벨이 올랐을 때 축하 알림을 보낼 채널을 지정해요.")
@app_commands.describe(channel="레벨업 메시지를 보낼 채널을 선택해 주세요.")
@app_commands.rename(channel="채널이름")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_set_levelup_channel(
    interaction: discord.Interaction,
    channel: discord.TextChannel,
) -> None:
    assert DB is not None and interaction.guild is not None
    await get_guild_settings(interaction.guild.id)
    await DB.execute(
        "UPDATE guild_settings SET levelup_channel_id=? WHERE guild_id=?",
        (channel.id, interaction.guild.id),
    )
    await DB.commit()
    await interaction.response.send_message(
        f"✅ 레벨업 알림 채널을 {channel.mention}(으)로 설정했어요. 다음 레벨업부터 적용돼요.",
        ephemeral=True,
    )


@bot.tree.command(name="경고부여", description="멤버에게 경고를 주고, 사유와 처리 내역을 함께 기록해요.")
@app_commands.describe(user="경고를 받을 멤버를 선택해 주세요.", amount="경고를 몇 회 부여할까요?", reason="경고 사유를 입력해 주세요.")
@app_commands.rename(user="유저", amount="횟수", reason="사유")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_give_warning(
    interaction: discord.Interaction,
    user: discord.Member,
    amount: app_commands.Range[int, 1, 100],
    reason: str,
) -> None:
    assert DB is not None and interaction.guild is not None
    if not reason.strip() or len(reason) > 500:
        await interaction.response.send_message("경고 사유는 1~500자 사이로 작성해 주세요!", ephemeral=True)
        return
    total, warning_records, issued_at = await create_warning_records(
        interaction.guild,
        user,
        amount,
        reason,
        str(interaction.user),
        interaction.user.id,
    )

    settings = await get_guild_settings(interaction.guild.id)
    threshold, action = current_punishment(total, settings["punishments"])
    if action is None:
        punishment_text = "설정된 처벌 없음"
        result_text = punishment_text
    else:
        punishment_text = f"누적 {threshold}회 기준: {punishment_label(action)}"
        result_text = await apply_punishment(
            user, action, reason, amount, total, issued_at, warning_records
        )

    await send_warning_log(
        interaction.guild, user, amount, total, reason, punishment_text, str(interaction.user),
    )
    await interaction.response.send_message(
        f"{user.mention}님에게 경고 {amount}회를 부여했어요. 현재 누적 경고는 **{total}회**예요.\n처리 결과: {result_text}",
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.tree.command(name="처벌설정", description="경고가 일정 횟수 쌓였을 때 적용할 처벌을 설정해요.")
@app_commands.describe(
    threshold="누적 경고가 몇 회일 때 이 처벌을 적용할까요?",
    action_type="적용할 처벌을 입력해 주세요. DM, 타임아웃, 밴 중에서 선택할 수 있어요.",
    duration_value="타임아웃 시간을 숫자로 입력해 주세요. 단위는 아래에서 골라요. 예: 10",
    duration_unit="타임아웃 시간 단위를 선택해 주세요.",
)
@app_commands.rename(
    threshold="경고횟수",
    action_type="처벌",
    duration_value="시간",
    duration_unit="단위",
)
@app_commands.choices(duration_unit=[
    app_commands.Choice(name="분", value="minutes"),
    app_commands.Choice(name="시간", value="hours"),
    app_commands.Choice(name="일", value="days"),
])
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_set_punishment(
    interaction: discord.Interaction,
    threshold: app_commands.Range[int, 1, 10000],
    action_type: str,
    duration_value: int | None = None,
    duration_unit: str | None = None,
) -> None:
    assert DB is not None and interaction.guild is not None
    normalized = re.sub(r"\s+", "", action_type).casefold()
    if normalized in {"dm", "디엠", "dm경고"}:
        if duration_value is not None or duration_unit is not None:
            await interaction.response.send_message(
                "DM 경고는 별도 시간이 필요하지 않아요. 시간과 단위는 비워 두셔도 돼요!",
                ephemeral=True,
            )
            return
        action = {"type": "dm"}
    elif normalized in {"타임아웃", "timeout"}:
        if duration_value is None or duration_unit is None:
            await interaction.response.send_message(
                "타임아웃을 설정하려면 시간과 단위를 함께 입력해 주세요. 예를 들어 `10분`, `2시간`, `1일`처럼 적으면 돼요!",
                ephemeral=True,
            )
            return
        unit_seconds = {"minutes": 60, "hours": 60 * 60, "days": 24 * 60 * 60}
        multiplier = unit_seconds.get(duration_unit)
        if multiplier is None:
            await interaction.response.send_message(
                "시간 단위는 분, 시간, 일 중에서 골라 주세요!",
                ephemeral=True,
            )
            return
        duration_seconds = int(duration_value) * multiplier
        if not 1 <= duration_seconds <= 28 * 24 * 60 * 60:
            await interaction.response.send_message(
                "타임아웃은 최대 28일까지 설정할 수 있어요. 시간을 다시 확인해 주세요.",
                ephemeral=True,
            )
            return
        action = {"type": "timeout", "seconds": duration_seconds}
    elif normalized in {"밴", "서버밴", "영구밴", "ban"}:
        if duration_value is not None or duration_unit is not None:
            await interaction.response.send_message(
                "밴은 기간을 정하지 않는 처벌이에요. 시간과 단위는 비워 두셔도 돼요!",
                ephemeral=True,
            )
            return
        action = {"type": "ban"}
    else:
        await interaction.response.send_message(
            "처벌 방식은 **DM**, **타임아웃**, **밴** 중에서 골라 주세요.\n"
            "타임아웃을 골랐다면 적용할 시간과 단위도 꼭 입력해 주세요.",
            ephemeral=True,
        )
        return

    settings = await get_guild_settings(interaction.guild.id)
    # 예전 버전의 고정 선택지 문자열은 제외하고 새로 설정한 항목만 유지합니다.
    punishments = {
        key: value
        for key, value in settings["punishments"].items()
        if isinstance(value, dict)
    }
    punishments[str(threshold)] = action
    await DB.execute(
        "UPDATE guild_settings SET punishments=? WHERE guild_id=?",
        (json.dumps(punishments, ensure_ascii=False), interaction.guild.id),
    )
    await DB.commit()
    await interaction.response.send_message(
        f"경고가 {threshold}회 쌓이면 **{punishment_label(action)}** 처벌을 적용할게요.",
        ephemeral=True,
    )


@bot.tree.command(name="차단해제", description="차단된 계정을 이름으로 찾아 밴을 해제해요.")
@app_commands.describe(username="차단 목록에 표시된 Discord 사용자명 또는 글로벌 표시 이름을 입력해 주세요.")
@app_commands.rename(username="유저닉네임")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_unban_member(
    interaction: discord.Interaction,
    username: str,
) -> None:
    """서버의 차단 목록에서 Discord 사용자명 또는 표시 이름으로 유저를 찾아 차단을 해제합니다."""
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message(
            "이 명령어는 서버 안에서만 사용할 수 있어요. 서버 채널에서 실행해 주세요!",
            ephemeral=True,
        )
        return

    query = username.strip()
    if not query:
        await interaction.response.send_message(
            "검색할 유저 이름을 입력해 주세요.",
            ephemeral=True,
        )
        return

    mention_match = re.fullmatch(r"<@!?(\d+)>", query)
    if mention_match:
        query = mention_match.group(1)

    try:
        ban_entries = [entry async for entry in guild.bans(limit=None)]
    except discord.Forbidden:
        await interaction.response.send_message(
            "차단 목록을 확인할 권한이 없어요. 봇에 **멤버 차단하기** 권한이 있는지 확인해 주세요.",
            ephemeral=True,
        )
        return
    except discord.HTTPException:
        await interaction.response.send_message(
            "차단 목록을 불러오지 못했어요. 잠깐 문제가 생겼어요. 조금만 있다가 다시 눌러 주세요!",
            ephemeral=True,
        )
        return

    normalized_query = query.casefold()

    def matches_exact(entry) -> bool:
        user = entry.user
        if query.isdigit() and str(user.id) == query:
            return True
        names = {user.name.casefold()}
        if user.global_name:
            names.add(user.global_name.casefold())
        return normalized_query in names

    exact_matches = [entry for entry in ban_entries if matches_exact(entry)]
    if len(exact_matches) == 1:
        selected_entry = exact_matches[0]
    else:
        partial_matches = [] if exact_matches else [
            entry
            for entry in ban_entries
            if normalized_query in entry.user.name.casefold()
            or (
                entry.user.global_name
                and normalized_query in entry.user.global_name.casefold()
            )
        ]
        candidates = exact_matches or partial_matches

        if not candidates:
            await interaction.response.send_message(
                f"**{discord.utils.escape_markdown(query)}** 이름과 일치하는 차단 유저를 찾지 못했어요.\n"
                "차단 목록에 표시되는 Discord 사용자명이나 글로벌 표시 이름으로 다시 검색해 주세요.",
                ephemeral=True,
            )
            return
        if len(candidates) > 1:
            lines = []
            for entry in candidates[:15]:
                user = entry.user
                display = user.global_name or user.name
                lines.append(
                    f"• **{discord.utils.escape_markdown(display)}** "
                    f"(`{discord.utils.escape_markdown(user.name)}`) · ID `{user.id}`"
                )
            suffix = "\n일치하는 유저가 많아 일부만 표시했어요." if len(candidates) > 15 else ""
            await interaction.response.send_message(
                "같은 이름이거나 비슷한 이름의 차단 유저가 여러 명 있어요.\n"
                + "\n".join(lines)
                + suffix
                + "\n정확한 Discord 사용자명으로 다시 입력해 주세요.",
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        selected_entry = candidates[0]

    try:
        await guild.unban(
            selected_entry.user,
            reason=f"/차단해제 사용: {interaction.user} ({interaction.user.id})",
        )
    except discord.Forbidden:
        await interaction.response.send_message(
            "차단을 해제할 권한이 없어요. 봇의 **멤버 차단하기** 권한을 확인해 주세요.",
            ephemeral=True,
        )
        return
    except discord.HTTPException:
        await interaction.response.send_message(
            "차단을 해제하는 중 문제가 생겼어요. 잠깐 문제가 생겼어요. 조금만 있다가 다시 눌러 주세요!",
            ephemeral=True,
        )
        return

    user = selected_entry.user
    display_name = user.global_name or user.name
    await interaction.response.send_message(
        f"**{discord.utils.escape_markdown(display_name)}**님의 서버 차단을 해제했어요. (`{user.id}`)",
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


blacklist_group = app_commands.Group(
    name="블랙리스트",
    description="현재 서버에서 밴된 계정들을 확인해요.",
)


@blacklist_group.command(name="목록", description="현재 서버의 차단 목록을 확인해요.")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_blacklist_list(interaction: discord.Interaction) -> None:
    """현재 서버의 Discord 차단 목록을 확인합니다."""
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message(
            "이 명령어는 서버 안에서만 사용할 수 있어요. 서버 채널에서 실행해 주세요!",
            ephemeral=True,
        )
        return

    try:
        ban_entries = [entry async for entry in guild.bans(limit=None)]
    except discord.Forbidden:
        await interaction.response.send_message(
            "차단 목록을 확인할 권한이 없어요. 봇에 **멤버 차단하기** 권한이 있는지 확인해 주세요.",
            ephemeral=True,
        )
        return
    except discord.HTTPException:
        await interaction.response.send_message(
            "차단 목록을 불러오지 못했어요. 잠깐 문제가 생겼어요. 조금만 있다가 다시 눌러 주세요!",
            ephemeral=True,
        )
        return

    if not ban_entries:
        await interaction.response.send_message(
            "현재 서버에서 차단된 유저가 없어요.",
            ephemeral=True,
        )
        return

    ban_entries.sort(key=lambda entry: (entry.user.global_name or entry.user.name).casefold())
    page_size = 25
    page_count = (len(ban_entries) + page_size - 1) // page_size

    for page_index, start_index in enumerate(range(0, len(ban_entries), page_size), start=1):
        page_entries = ban_entries[start_index:start_index + page_size]
        lines = []
        for index, entry in enumerate(page_entries, start=start_index + 1):
            user = entry.user
            display_name = discord.utils.escape_markdown(user.global_name or user.name)
            username_text = discord.utils.escape_markdown(user.name)
            if user.global_name and user.global_name != user.name:
                name_text = f"**{display_name}** (`{username_text}`)"
            else:
                name_text = f"**{display_name}**"
            lines.append(f"{index}. {name_text} · ID `{user.id}`")

        embed = discord.Embed(
            title=f"{guild.name} 서버 차단 목록 ({page_index}/{page_count})",
            description="\n".join(lines),
            color=discord.Color.orange(),
        )
        embed.set_footer(
            text=f"총 {len(ban_entries)}명 · 차단을 풀려면 /차단해제 유저닉네임 을 입력해 주세요."
        )
        if page_index == 1:
            await interaction.response.send_message(
                embed=embed,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        else:
            await interaction.followup.send(
                embed=embed,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )


bot.tree.add_command(blacklist_group)


@bot.tree.command(name="경고회수", description="멤버의 경고를 지정한 횟수만큼 회수해요.")
@app_commands.describe(user="경고를 회수할 멤버를 선택해 주세요.", amount="경고를 몇 회 회수할까요?")
@app_commands.rename(user="유저", amount="횟수")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_remove_warning(
    interaction: discord.Interaction,
    user: discord.Member,
    amount: app_commands.Range[int, 1, 10000],
) -> None:
    assert DB is not None and interaction.guild is not None
    await ensure_user(interaction.guild.id, user.id)
    # DB에 저장된 숫자(users.warnings) 대신 회수되지 않은 기록을 기준으로 처리합니다.
    old_total = await get_active_warning_count(interaction.guild.id, user.id)
    removed = min(old_total, amount)
    if removed > 0:
        # 경고 회수는 가장 최근에 부여된 유효 경고부터 회수 처리합니다.
        await DB.execute(
            """
            UPDATE warning_history SET is_active=0
            WHERE rowid IN (
                SELECT rowid FROM warning_history
                WHERE guild_id=? AND user_id=? AND is_active=1
                ORDER BY warning_number DESC LIMIT ?
            )
            """,
            (interaction.guild.id, user.id, removed),
        )
    new_total = await get_active_warning_count(interaction.guild.id, user.id)
    await DB.execute(
        "UPDATE users SET warnings=? WHERE guild_id=? AND user_id=?",
        (new_total, interaction.guild.id, user.id),
    )
    await DB.commit()
    if removed > 0:
        await send_warning_remove_log(
            interaction.guild, user, removed, old_total, new_total, interaction.user,
        )
    await interaction.response.send_message(
        f"{user.mention}님의 경고를 회수했어요. 현재 누적 경고는 **{new_total}회**예요.",
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.tree.command(name="전체경고회수", description="이 서버의 모든 멤버에게 쌓인 경고를 한꺼번에 회수해요.")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_clear_all_warnings(interaction: discord.Interaction) -> None:
    assert DB is not None and interaction.guild is not None
    async with DB.execute(
        "SELECT COUNT(*) AS user_count, COALESCE(SUM(warnings), 0) AS warning_total "
        "FROM users WHERE guild_id=? AND warnings>0",
        (interaction.guild.id,),
    ) as cursor:
        summary = await cursor.fetchone()
    affected_users = int(summary["user_count"] or 0)
    removed_total = int(summary["warning_total"] or 0)
    await DB.execute(
        "UPDATE users SET warnings=0 WHERE guild_id=?",
        (interaction.guild.id,),
    )
    await DB.execute(
        "UPDATE warning_history SET is_active=0 WHERE guild_id=?",
        (interaction.guild.id,),
    )
    await DB.commit()
    if removed_total > 0:
        await send_all_warning_clear_log(
            interaction.guild, affected_users, removed_total, interaction.user,
        )
    await interaction.response.send_message("이 서버의 모든 멤버에게서 경고를 회수했어요.", ephemeral=True)


# ============================================================
# 6-2) 뮤트 / 뮤트해제 / 타임아웃해제
# ============================================================
MUTE_ROLE_NAME = "뮤트"   # 뮤트에 쓰는 역할 이름이에요. 없으면 /뮤트를 처음 쓸 때 자동으로 만들어요.
# 뮤트 역할에 막아 두는 권한: 채팅·스레드·반응·음성 발언·화면 공유
MUTE_BLOCKED_PERMISSIONS = {
    "send_messages": False,
    "send_messages_in_threads": False,
    "create_public_threads": False,
    "create_private_threads": False,
    "add_reactions": False,
    "speak": False,
    "stream": False,
}
_MUTE_TABLE_READY = False


async def ensure_mute_table() -> None:
    """뮤트된 멤버를 기록해 두는 표예요. 뮤트 중에 나갔다가 다시 들어와도 뮤트가 이어지게 해요."""
    global _MUTE_TABLE_READY
    assert DB is not None
    if _MUTE_TABLE_READY:
        return
    await DB.execute(
        """
        CREATE TABLE IF NOT EXISTS muted_members (
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            moderator_id INTEGER NOT NULL,
            muted_at TEXT NOT NULL,
            PRIMARY KEY (guild_id, user_id)
        )
        """
    )
    await DB.commit()
    _MUTE_TABLE_READY = True


def find_mute_role(guild: discord.Guild) -> discord.Role | None:
    return discord.utils.get(guild.roles, name=MUTE_ROLE_NAME)


async def apply_mute_overwrites(
    guild: discord.Guild, role: discord.Role, channels: list | None = None,
) -> tuple[int, int]:
    """채널마다 뮤트 역할의 발언 권한을 막아요. 이미 막혀 있는 채널은 건너뛰어요. (적용한 수, 실패한 수)를 돌려줘요."""
    changed = 0
    failed = 0
    for channel in (guild.channels if channels is None else channels):
        overwrite = channel.overwrites_for(role)
        if all(getattr(overwrite, name) is False for name in MUTE_BLOCKED_PERMISSIONS):
            continue
        for name, value in MUTE_BLOCKED_PERMISSIONS.items():
            setattr(overwrite, name, value)
        try:
            await channel.set_permissions(role, overwrite=overwrite, reason="뮤트 역할 권한 설정")
            changed += 1
        except (discord.Forbidden, discord.HTTPException):
            failed += 1
    return changed, failed


def mute_refusal(guild: discord.Guild, moderator: discord.Member, target: discord.Member) -> str | None:
    """뮤트할 수 없는 대상이면 이유를, 괜찮으면 None을 돌려줘요."""
    if target.id == moderator.id:
        return "자기 자신은 뮤트할 수 없어요."
    if bot.user is not None and target.id == bot.user.id:
        return "우사기는 뮤트할 수 없어요."
    if target.id == guild.owner_id:
        return "서버 주인은 뮤트할 수 없어요."
    if target.guild_permissions.administrator:
        return "관리자 권한이 있는 멤버는 채널 권한 제한을 받지 않아서 뮤트할 수 없어요."
    if moderator.id != guild.owner_id and target.top_role.position >= moderator.top_role.position:
        return "나와 같거나 더 높은 역할을 가진 멤버는 뮤트할 수 없어요."
    if guild.me.top_role.position <= target.top_role.position:
        return "봇의 역할이 대상 멤버의 역할보다 높아야 뮤트할 수 있어요. 서버 설정에서 역할 순서를 확인해 주세요."
    return None


@bot.tree.command(name="뮤트", description="멤버를 뮤트해서 채팅과 음성 채널에서 말하지 못하게 해요. /뮤트해제로 풀 수 있어요.")
@app_commands.describe(user="뮤트할 멤버를 선택해 주세요.")
@app_commands.rename(user="유저")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_mute(interaction: discord.Interaction, user: discord.Member) -> None:
    assert DB is not None and interaction.guild is not None and isinstance(interaction.user, discord.Member)
    guild = interaction.guild
    problem = mute_refusal(guild, interaction.user, user)
    if problem is not None:
        await interaction.response.send_message(problem, ephemeral=True)
        return
    me = guild.me
    if not me.guild_permissions.manage_roles or not me.guild_permissions.manage_channels:
        await interaction.response.send_message(
            "뮤트를 하려면 봇에게 '역할 관리'와 '채널 관리' 권한이 필요해요.", ephemeral=True,
        )
        return
    role = find_mute_role(guild)
    if role is not None and role in user.roles:
        await interaction.response.send_message(f"{user.mention}님은 이미 뮤트 상태예요.", ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())
        return
    await interaction.response.defer(ephemeral=True)
    if role is None:
        try:
            role = await guild.create_role(
                name=MUTE_ROLE_NAME, permissions=discord.Permissions.none(),
                color=discord.Color.dark_grey(), reason="/뮤트 명령어에서 사용할 역할",
            )
        except (discord.Forbidden, discord.HTTPException):
            await interaction.followup.send("'뮤트' 역할을 만들지 못했어요. 봇의 권한을 확인해 주세요.", ephemeral=True)
            return
    if role.position >= me.top_role.position:
        await interaction.followup.send(
            f"봇의 역할이 '{MUTE_ROLE_NAME}' 역할보다 높아야 해요. 서버 설정에서 역할 순서를 확인해 주세요.", ephemeral=True,
        )
        return
    _changed, failed = await apply_mute_overwrites(guild, role)
    try:
        await user.add_roles(role, reason=f"{interaction.user} 님이 /뮤트를 사용했어요.")
    except (discord.Forbidden, discord.HTTPException):
        await interaction.followup.send("뮤트 역할을 주지 못했어요. 봇의 권한과 역할 순서를 확인해 주세요.", ephemeral=True)
        return
    await ensure_mute_table()
    await DB.execute(
        "INSERT OR REPLACE INTO muted_members (guild_id, user_id, moderator_id, muted_at) VALUES (?, ?, ?, ?)",
        (guild.id, user.id, interaction.user.id, datetime.now(timezone.utc).isoformat()),
    )
    await DB.commit()
    text = f"🔇 {user.mention}님을 뮤트했어요. 이제 채팅과 음성 채널에서 말할 수 없어요.\n풀려면 `/뮤트해제`를 사용해 주세요."
    # 음성 채널에 들어가 있으면 바로 한 번 연결을 끊어서 뮤트가 곧바로 적용되게 해요.
    if user.voice is not None and user.voice.channel is not None:
        try:
            await user.move_to(None, reason=f"{interaction.user} 님이 /뮤트를 사용했어요.")
            text += "\n🔌 음성 채널 연결도 한 번 끊었어요."
        except (discord.Forbidden, discord.HTTPException):
            text += "\n⚠️ 음성 채널에서 내보내지 못했어요. 봇에게 '멤버 이동' 권한이 있는지 확인해 주세요."
    if failed:
        text += f"\n⚠️ 일부 채널 {failed}개에는 권한을 적용하지 못했어요. 봇의 '채널 관리' 권한을 확인해 주세요."
    await interaction.followup.send(text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="뮤트해제", description="뮤트된 멤버가 다시 말할 수 있게 해요.")
@app_commands.describe(user="뮤트를 풀 멤버를 선택해 주세요.")
@app_commands.rename(user="유저")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_unmute(interaction: discord.Interaction, user: discord.Member) -> None:
    assert DB is not None and interaction.guild is not None
    guild = interaction.guild
    await ensure_mute_table()
    role = find_mute_role(guild)
    if role is None or role not in user.roles:
        await DB.execute("DELETE FROM muted_members WHERE guild_id=? AND user_id=?", (guild.id, user.id))
        await DB.commit()
        await interaction.response.send_message(
            f"{user.mention}님은 뮤트 상태가 아니에요.", ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return
    try:
        await user.remove_roles(role, reason=f"{interaction.user} 님이 /뮤트해제를 사용했어요.")
    except (discord.Forbidden, discord.HTTPException):
        await interaction.response.send_message(
            "뮤트를 풀지 못했어요. 봇의 권한과 역할 순서를 확인해 주세요.", ephemeral=True,
        )
        return
    await DB.execute("DELETE FROM muted_members WHERE guild_id=? AND user_id=?", (guild.id, user.id))
    await DB.commit()
    await interaction.response.send_message(
        f"🔊 {user.mention}님의 뮤트를 풀었어요. 이제 다시 말할 수 있어요.", ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.tree.command(name="타임아웃해제", description="타임아웃 중인 멤버의 타임아웃을 풀어요.")
@app_commands.describe(user="타임아웃을 풀 멤버를 선택해 주세요.")
@app_commands.rename(user="유저")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_remove_timeout(interaction: discord.Interaction, user: discord.Member) -> None:
    if not user.is_timed_out():
        await interaction.response.send_message(
            f"{user.mention}님은 타임아웃 중이 아니에요.", ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return
    try:
        await user.timeout(None, reason=f"{interaction.user} 님이 /타임아웃해제를 사용했어요.")
    except (discord.Forbidden, discord.HTTPException):
        await interaction.response.send_message(
            "타임아웃을 해제하지 못했어요. 봇에 멤버 타임아웃 권한이 있는지, 봇 역할이 대상보다 위에 있는지 확인해 주세요!",
            ephemeral=True,
        )
        return
    await interaction.response.send_message(
        f"✅ {user.mention}님의 타임아웃을 해제했어요.", ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.listen("on_member_join")
async def reapply_mute_on_join(member: discord.Member) -> None:
    """뮤트 중에 서버를 나갔다가 다시 들어오면 뮤트 역할을 다시 줘요."""
    if DB is None or member.bot:
        return
    await ensure_mute_table()
    async with DB.execute(
        "SELECT 1 FROM muted_members WHERE guild_id=? AND user_id=?", (member.guild.id, member.id),
    ) as cursor:
        muted = await cursor.fetchone()
    role = find_mute_role(member.guild)
    if muted is None or role is None:
        return
    try:
        await member.add_roles(role, reason="뮤트 중이던 멤버가 다시 들어왔어요.")
    except (discord.Forbidden, discord.HTTPException) as exc:
        print(f"뮤트 역할 다시 주기 실패 ({member.id}): {exc!r}")


@bot.listen("on_guild_channel_create")
async def mute_overwrite_for_new_channel(channel: discord.abc.GuildChannel) -> None:
    """새로 만든 채널에서도 뮤트가 적용되도록 뮤트 역할의 권한을 막아 둬요."""
    role = find_mute_role(channel.guild)
    if role is None:
        return
    await apply_mute_overwrites(channel.guild, role, [channel])


# ============================================================
# 7) 내 정보, EXP 지급, 레벨업 문구
# ============================================================
@bot.tree.command(name="내정보", description="지금까지 모은 엔과 EXP, 레벨, 출석 기록을 확인해요.")
@app_commands.guild_only()
async def slash_my_info(interaction: discord.Interaction) -> None:
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message("이 기능은 서버 안에서만 쓸 수 있어요. 서버 채널에서 다시 이용해 주세요!", ephemeral=True)
        return
    row = await ensure_user(interaction.guild.id, interaction.user.id)
    level = int(row["level"])
    exp = int(row["exp"])
    need = required_exp(level)
    roles = [role.mention for role in interaction.user.roles if role != interaction.guild.default_role]
    role_text = " ".join(roles) if roles else "보유 역할 없음"

    embed = make_embed(f"{interaction.user.display_name}님의 정보", color=discord.Color.blurple())
    embed.set_thumbnail(url=interaction.user.display_avatar.url)
    embed.add_field(name="🪙 보유 엔", value=f"{int(row['coins']):,}", inline=True)
    embed.add_field(name="✨ 보유 EXP", value=f"{exp:,} / {need:,}", inline=True)
    embed.add_field(name="🏅 레벨", value=f"Lv. {level}", inline=True)
    embed.add_field(name="📈 다음 레벨까지", value=f"{max(0, need - exp):,} EXP", inline=True)
    embed.add_field(name="📅 누적 출석", value=f"{int(row['total_attendance']):,}회", inline=True)
    embed.add_field(name="🔥 연속 출석", value=f"{int(row['streak']):,}회", inline=True)
    embed.add_field(name="역할", value=role_text[:1024], inline=False)
    embed.set_footer(text=f"경고 누적: {int(row['warnings'])}회")
    await interaction.response.send_message(embed=embed, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="exp지급", description="멤버에게 EXP를 추가로 지급해요.")
@app_commands.describe(user="EXP를 받을 멤버를 골라 주세요.", amount="지급할 EXP를 입력해 주세요.")
@app_commands.rename(user="유저", amount="개수")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_give_exp(
    interaction: discord.Interaction,
    user: discord.Member,
    amount: app_commands.Range[int, 1, 1_000_000],
) -> None:
    old_level, new_level, current_exp, next_need = await add_exp(user, amount)
    await interaction.response.send_message(
        f"{user.mention}님에게 **{amount:,} EXP**를 지급했어요.\n"
        f"레벨: **Lv. {old_level} → Lv. {new_level}**\n"
        f"현재 EXP: **{current_exp:,}/{next_need:,}**",
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


def _format_hours(seconds: int) -> str:
    return f"{seconds / 3600:g}시간"


@bot.tree.command(
    name="exp설정",
    description="채팅·음성 채널 활동으로 받는 EXP를 설정해요. 아무것도 입력하지 않으면 현재 설정을 보여줘요.",
)
@app_commands.describe(
    chat_exp="채팅 한 번당 지급할 EXP를 입력해 주세요. 0이면 지급하지 않아요.",
    voice_hours="음성 채널에 이 시간만큼 있을 때마다 EXP를 지급해요. (시간 단위, 예: 1 또는 0.5)",
    voice_exp="음성 채널에서 위 시간마다 지급할 EXP를 입력해 주세요. 0이면 지급하지 않아요.",
)
@app_commands.rename(chat_exp="채팅exp", voice_hours="음성시간", voice_exp="음성exp")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_exp_settings(
    interaction: discord.Interaction,
    chat_exp: app_commands.Range[int, 0, 100_000] | None = None,
    voice_hours: app_commands.Range[float, 0.1, 168.0] | None = None,
    voice_exp: app_commands.Range[int, 0, 1_000_000] | None = None,
) -> None:
    assert DB is not None and interaction.guild is not None
    guild_id = interaction.guild.id
    await get_guild_settings(guild_id)

    updates: list[str] = []
    params: list[int] = []
    if chat_exp is not None:
        updates.append("chat_exp_amount=?")
        params.append(int(chat_exp))
    if voice_hours is not None:
        updates.append("voice_exp_interval_seconds=?")
        params.append(max(1, int(round(float(voice_hours) * 3600))))
    if voice_exp is not None:
        updates.append("voice_exp_amount=?")
        params.append(int(voice_exp))
    if updates:
        await DB.execute(
            f"UPDATE guild_settings SET {', '.join(updates)} WHERE guild_id=?",
            (*params, guild_id),
        )
        await DB.commit()

    settings = await get_guild_settings(guild_id)
    chat_amount = settings["chat_exp_amount"]
    interval = settings["voice_exp_interval_seconds"]
    voice_amount = settings["voice_exp_amount"]

    chat_text = f"채팅 한 번당 **{chat_amount:,} EXP**" if chat_amount > 0 else "지급 안 함"
    if interval > 0 and voice_amount > 0:
        voice_text = f"**{_format_hours(interval)}**마다 **{voice_amount:,} EXP**"
    else:
        voice_text = "지급 안 함"
        if interval > 0 or voice_amount > 0:
            voice_text += "\n(`음성시간`과 `음성exp`를 둘 다 0보다 크게 설정해야 지급돼요.)"

    title = "✅ EXP 설정을 저장했어요" if updates else "⚙️ 현재 EXP 설정"
    embed = make_embed(title, color=discord.Color.green() if updates else discord.Color.blurple())
    embed.add_field(name="💬 채팅", value=chat_text, inline=False)
    embed.add_field(name="🎙️ 음성 채널", value=voice_text, inline=False)
    bonus_text = " · ".join(
        f"{name} +{bonus}" for name, bonus in reversed(list(ROLE_EXP_BONUS.items()))
    )
    embed.add_field(
        name="🎖️ 역할별 추가 EXP (채팅·음성)",
        value=bonus_text + "\n채팅·음성 보상이 켜져 있을 때 기본 EXP에 더해져요.",
        inline=False,
    )
    await interaction.response.send_message(embed=embed, ephemeral=True)


VOICE_EXP_TICK_SECONDS = 60


async def process_voice_exp(guild: discord.Guild, elapsed: float) -> None:
    """음성 채널에 있는 멤버의 체류 시간을 모으고, 설정한 시간이 찰 때마다 EXP를 지급합니다."""
    assert DB is not None
    settings = await get_guild_settings(guild.id)
    interval = int(settings.get("voice_exp_interval_seconds") or 0)
    amount = int(settings.get("voice_exp_amount") or 0)
    if interval <= 0 or amount <= 0:
        return

    afk_id = guild.afk_channel.id if guild.afk_channel else None
    members: dict[int, discord.Member] = {}
    for channel in (*guild.voice_channels, *guild.stage_channels):
        if afk_id is not None and channel.id == afk_id:
            continue
        for member in channel.members:
            if not member.bot:
                members[member.id] = member
    if not members:
        return

    for user_id in members:
        await DB.execute(
            "INSERT INTO voice_time (guild_id, user_id, seconds) VALUES (?, ?, ?) "
            "ON CONFLICT(guild_id, user_id) DO UPDATE SET seconds=seconds+excluded.seconds",
            (guild.id, user_id, elapsed),
        )
    await DB.commit()

    for user_id, member in members.items():
        async with DB.execute(
            "SELECT seconds FROM voice_time WHERE guild_id=? AND user_id=?",
            (guild.id, user_id),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            continue
        rounds = int(float(row["seconds"]) // interval)
        if rounds < 1:
            continue
        # 중복 지급을 막기 위해 시간을 먼저 차감한 뒤 EXP를 지급합니다.
        await DB.execute(
            "UPDATE voice_time SET seconds=seconds-? WHERE guild_id=? AND user_id=?",
            (rounds * interval, guild.id, user_id),
        )
        await DB.commit()
        try:
            await award_exp(member, (amount + role_exp_bonus(member)) * rounds)
        except Exception as exc:
            print(f"음성 EXP 지급 실패 (guild={guild.id}, user={user_id}): {exc!r}")


async def voice_exp_worker() -> None:
    await bot.wait_until_ready()
    last_tick = time.time()
    while not bot.is_closed():
        await asyncio.sleep(VOICE_EXP_TICK_SECONDS)
        now = time.time()
        # 봇이 잠시 멈췄다 돌아와도 한 번에 너무 많은 시간이 쌓이지 않게 제한합니다.
        elapsed = max(0.0, min(now - last_tick, VOICE_EXP_TICK_SECONDS * 3))
        last_tick = now
        if DB is None:
            continue
        for guild in list(bot.guilds):
            try:
                await process_voice_exp(guild, elapsed)
            except Exception as exc:
                print(f"음성 EXP 처리 실패 (guild={guild.id}): {exc!r}")


@bot.tree.command(name="레벨설정", description="멤버의 레벨을 원하는 값으로 변경해요.")
@app_commands.describe(user="레벨을 바꿀 멤버를 선택해 주세요.", level="변경할 레벨을 입력해 주세요. (0~1,000,000)")
@app_commands.rename(user="유저", level="레벨")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_set_level(
    interaction: discord.Interaction,
    user: discord.Member,
    level: app_commands.Range[int, 0, 1_000_000],
) -> None:
    assert DB is not None and interaction.guild is not None
    row = await ensure_user(interaction.guild.id, user.id)
    old_level = int(row["level"])
    old_exp = int(row["exp"])
    new_exp = min(old_exp, required_exp(level) - 1)

    await DB.execute(
        "UPDATE users SET level=?, exp=? WHERE guild_id=? AND user_id=?",
        (level, new_exp, interaction.guild.id, user.id),
    )
    await DB.commit()

    # 자동 레벨업과 같은 공통 함수를 사용해 레벨 표시가 중복되지 않게 합니다.
    nickname_updated = await update_level_nickname(
        user, level, f"관리자 레벨 설정: Lv. {old_level} -> Lv. {level}"
    )

    exp_note = f"EXP: **{new_exp:,} / {required_exp(level):,}**"
    if new_exp != old_exp:
        exp_note += " (새 레벨의 최대 진행 범위에 맞춰 조정됨)"
    nickname_note = "" if nickname_updated else "\n참고: 봇에 닉네임 변경 권한이 없어 서버 별명은 바꾸지 못했어요."
    await interaction.response.send_message(
        f"{user.mention}님의 레벨을 **Lv. {old_level} → Lv. {level}**(으)로 변경했어요.\n{exp_note}{nickname_note}",
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.tree.command(name="돈지급", description="멤버에게 엔을 지급해요.")
@app_commands.describe(user="엔을 받을 멤버를 선택해 주세요.", amount="지급할 엔을 입력해 주세요.")
@app_commands.rename(user="유저", amount="개수")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_give_money(
    interaction: discord.Interaction,
    user: discord.Member,
    amount: app_commands.Range[int, 1, 1_000_000_000],
) -> None:
    assert interaction.guild is not None
    await add_coins(interaction.guild.id, user.id, amount)
    row = await ensure_user(interaction.guild.id, user.id)
    await interaction.response.send_message(
        f"{user.mention}님에게 **{amount:,}엔**을 지급했어요.\n"
        f"현재 보유 엔: **{int(row['coins']):,}엔**",
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.tree.command(name="돈차감", description="멤버의 엔을 차감해요.")
@app_commands.describe(user="엔을 차감할 멤버를 선택해 주세요.", amount="차감할 엔을 입력해 주세요.")
@app_commands.rename(user="유저", amount="개수")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_take_money(
    interaction: discord.Interaction,
    user: discord.Member,
    amount: app_commands.Range[int, 1, 1_000_000_000],
) -> None:
    assert interaction.guild is not None and DB is not None
    guild_id = interaction.guild.id
    before = int((await ensure_user(guild_id, user.id))["coins"])
    # 보유 엔보다 많이 차감하려 하면 0엔까지만 차감해요. (마이너스 잔액 방지)
    await DB.execute(
        "UPDATE users SET coins = MAX(0, coins - ?) WHERE guild_id=? AND user_id=?",
        (amount, guild_id, user.id),
    )
    await DB.commit()
    after = int((await ensure_user(guild_id, user.id))["coins"])
    deducted = before - after
    note = "" if deducted == amount else f"\n(보유 엔이 부족해서 **{deducted:,}엔**만 차감했어요.)"
    await interaction.response.send_message(
        f"{user.mention}님에게서 **{deducted:,}엔**을 차감했어요.{note}\n"
        f"현재 보유 엔: **{after:,}엔**",
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.tree.command(name="송금하기", description="내 엔을 다른 멤버에게 송금해요.")
@app_commands.describe(user="엔을 받을 멤버를 선택해 주세요.", amount="보낼 엔을 입력해 주세요.")
@app_commands.rename(user="유저", amount="엔")
@app_commands.guild_only()
async def slash_transfer_coins(
    interaction: discord.Interaction,
    user: discord.Member,
    amount: app_commands.Range[int, 1, 1_000_000_000],
) -> None:
    """같은 서버의 다른 멤버에게 엔을 원자적으로 송금합니다."""
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message(
            "이 기능은 서버 안에서만 쓸 수 있어요. 서버 채널에서 이용해 주세요!", ephemeral=True
        )
        return

    sender = interaction.user
    if user.id == sender.id:
        await interaction.response.send_message(
            "내 지갑으로는 송금할 수 없어요. 다른 멤버를 선택해 주세요!", ephemeral=True
        )
        return
    if user.bot:
        await interaction.response.send_message(
            "봇에게는 엔을 보낼 수 없어요. 다른 멤버를 선택해 주세요!", ephemeral=True
        )
        return

    assert DB is not None
    guild_id = interaction.guild.id
    await ensure_user(guild_id, sender.id)
    await ensure_user(guild_id, user.id)

    # 한 번의 UPDATE로 송금자 차감과 수신자 지급을 함께 처리합니다.
    # 잔액이 부족하면 두 계정 모두 변경되지 않습니다.
    async with DB.execute(
        """
        UPDATE users
        SET coins = CASE
            WHEN user_id = ? THEN coins - ?
            WHEN user_id = ? THEN coins + ?
            ELSE coins
        END
        WHERE guild_id = ?
          AND user_id IN (?, ?)
          AND EXISTS (
              SELECT 1 FROM users AS sender_row
              WHERE sender_row.guild_id = ?
                AND sender_row.user_id = ?
                AND sender_row.coins >= ?
          )
        """,
        (
            sender.id, amount,
            user.id, amount,
            guild_id, sender.id, user.id,
            guild_id, sender.id, amount,
        ),
    ) as cursor:
        transferred = cursor.rowcount == 2
    await DB.commit()

    if not transferred:
        sender_row = await ensure_user(guild_id, sender.id)
        await interaction.response.send_message(
            f"잔액이 조금 부족해요. 지금 가지고 있는 엔은 **{int(sender_row['coins']):,}엔**이에요.",
            ephemeral=True,
        )
        return

    async with DB.execute(
        "SELECT coins FROM users WHERE guild_id=? AND user_id=?",
        (guild_id, sender.id),
    ) as cursor:
        sender_balance_row = await cursor.fetchone()
    async with DB.execute(
        "SELECT coins FROM users WHERE guild_id=? AND user_id=?",
        (guild_id, user.id),
    ) as cursor:
        recipient_balance_row = await cursor.fetchone()

    sender_balance = int(sender_balance_row["coins"]) if sender_balance_row else 0
    recipient_balance = int(recipient_balance_row["coins"]) if recipient_balance_row else 0

    embed = make_embed(
        "💸 송금 완료!",
        f"{user.mention}님에게 **{amount:,}엔**을 보냈어요.",
        discord.Color.green(),
    )
    embed.add_field(name="내 잔액", value=f"**{sender_balance:,}엔**", inline=True)
    embed.add_field(name="상대방 잔액", value=f"**{recipient_balance:,}엔**", inline=True)
    await interaction.response.send_message(
        embed=embed,
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )

    # 수신자에게도 개인 알림을 보냅니다. DM이 막혀 있어도 송금은 정상 완료됩니다.
    try:
        notice = make_embed(
            "💌 엔이 도착했어요!",
            f"{sender.display_name}님이 **{amount:,}엔**을 보냈어요.\n"
            f"현재 보유 엔: **{recipient_balance:,}엔**",
            discord.Color.gold(),
        )
        await user.send(embed=notice, allowed_mentions=discord.AllowedMentions.none())
    except (discord.Forbidden, discord.HTTPException):
        pass


# ------------------------------------------------------------
# 이벤트 개최 / 참여
# ------------------------------------------------------------
def parse_event_duration(value: str) -> int | None:
    """'2시간 30분', '21시간 후', '1일' 형식의 종료 시간을 초로 변환합니다."""
    text = value.strip().replace(" ", "")
    matches = re.findall(r"(\d+)(일|시간|분|초)", text)
    if not matches:
        return None
    consumed = "".join(number + unit for number, unit in matches)
    if consumed != text.removesuffix("후"):
        return None
    seconds = sum(
        int(number) * {"일": 86400, "시간": 3600, "분": 60, "초": 1}[unit]
        for number, unit in matches
    )
    return seconds if seconds > 0 else None


CURRENCY_LABELS = {"coins": "엔", "exp": "EXP"}


async def get_event_participants(event_id: int) -> list[int]:
    assert DB is not None
    async with DB.execute(
        "SELECT user_id FROM event_participants WHERE event_id=? ORDER BY joined_at",
        (event_id,),
    ) as cursor:
        rows = await cursor.fetchall()
    return [int(row["user_id"]) for row in rows]


async def spend_event_currency(guild_id: int, user_id: int, amount: int, currency_type: str) -> tuple[bool, int]:
    """이벤트 참가비를 차감하고 (성공 여부, 현재 보유량)을 반환합니다."""
    assert DB is not None
    row = await ensure_user(guild_id, user_id)
    if amount <= 0:
        return True, int(row["coins"] if currency_type == "coins" else row["exp"])
    column = "coins" if currency_type == "coins" else "exp"
    async with DB.execute(
        f"UPDATE users SET {column}={column}-? WHERE guild_id=? AND user_id=? AND {column}>=?",
        (amount, guild_id, user_id, amount),
    ) as cursor:
        success = cursor.rowcount == 1
    await DB.commit()
    latest = await ensure_user(guild_id, user_id)
    return success, int(latest[column])


async def refund_event_currency(
    guild_id: int, user: discord.Member, amount: int, currency_type: str,
) -> None:
    """참여 취소 시 차감했던 재화를 같은 종류로 돌려줍니다."""
    if amount <= 0:
        return
    if currency_type == "coins":
        await add_coins(guild_id, user.id, amount)
    else:
        await add_exp(user, amount)


async def build_event_embed(event_id: int) -> discord.Embed | None:
    assert DB is not None
    async with DB.execute(
        "SELECT * FROM events WHERE event_id=?", (event_id,)
    ) as cursor:
        event = await cursor.fetchone()
    if event is None:
        return None
    participants = await get_event_participants(event_id)
    end_timestamp = int(float(event["ends_at"]))
    reward_type = str(event["reward_type"] or "coins")
    fee_type = str(event["entry_fee_type"] or "coins")
    try:
        reward_text = f"{int(event['prize']):,} {CURRENCY_LABELS.get(reward_type, '엔')}"
    except (TypeError, ValueError):
        # 업데이트 전 버전에서 만든 문자형 보상 이벤트도 표시할 수 있게 유지합니다.
        reward_text = str(event["prize"])
    fee_amount = int(event["entry_fee"])
    fee_text = "무료" if fee_amount == 0 else f"{fee_amount:,} {CURRENCY_LABELS.get(fee_type, '엔')}"
    embed = discord.Embed(
        color=discord.Color.blurple(),
        timestamp=datetime.now(UTC),
    )
    embed.add_field(name="🏆 보상", value=reward_text, inline=False)
    embed.add_field(name="🎟️ 당첨자 수", value=f"{int(event['winner_count'])}명", inline=True)
    embed.add_field(name="🎪 개최자", value=f"<@{int(event['host_id'])}>", inline=True)
    embed.add_field(name="👥 참여 현황", value=f"{len(participants)}명 참여 중", inline=True)
    embed.add_field(name="🪙 참가비", value=fee_text, inline=True)
    embed.add_field(name="⏱️ 종료까지", value=f"<t:{end_timestamp}:R>", inline=False)
    embed.set_footer(text="참가하고 싶다면 아래 버튼을 눌러 주세요. 행운을 빌어요!")
    return embed


class EventParticipantsView(discord.ui.View):
    def __init__(self, event_id: int):
        super().__init__(timeout=60)
        self.event_id = event_id

    @discord.ui.button(label="닫기", style=discord.ButtonStyle.secondary)
    async def close(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="참여자 목록을 닫았어요.", embed=None, view=None)


class EventView(discord.ui.View):
    def __init__(self, event_id: int):
        super().__init__(timeout=None)
        self.event_id = event_id
        self.join.custom_id = f"una:event:{event_id}:join"
        self.cancel.custom_id = f"una:event:{event_id}:cancel"
        self.show_participants.custom_id = f"una:event:{event_id}:participants"

    async def get_event(self):
        assert DB is not None
        async with DB.execute(
            "SELECT * FROM events WHERE event_id=?", (self.event_id,)
        ) as cursor:
            return await cursor.fetchone()

    @discord.ui.button(label="참여하기", style=discord.ButtonStyle.primary, emoji="🎉")
    async def join(self, interaction: discord.Interaction, button: discord.ui.Button):
        assert DB is not None
        event = await self.get_event()
        if event is None or not int(event["active"]):
            await interaction.response.send_message("이 이벤트는 이미 마감됐어요.", ephemeral=True)
            return
        if time.time() >= float(event["ends_at"]):
            await interaction.response.send_message("앗, 참여 시간이 끝났어요. 다음 이벤트가 열리면 그때 꼭 함께해요!", ephemeral=True)
            return
        user = interaction.user
        if user.bot or interaction.guild is None:
            await interaction.response.send_message("봇은 이벤트에 참여할 수 없어요.", ephemeral=True)
            return
        async with DB.execute(
            "SELECT 1 FROM event_participants WHERE event_id=? AND user_id=?",
            (self.event_id, user.id),
        ) as cursor:
            already_joined = await cursor.fetchone()
        if already_joined:
            await interaction.response.send_message("이미 참가 신청을 마쳤어요! 이제 결과가 나올 때까지 조금만 기다려 주세요.", ephemeral=True)
            return

        fee = int(event["entry_fee"])
        fee_type = str(event["entry_fee_type"] or "coins")
        if fee > 0:
            success, balance = await spend_event_currency(interaction.guild.id, user.id, fee, fee_type)
            if not success:
                fee_label = CURRENCY_LABELS.get(fee_type, "엔")
                await interaction.response.send_message(
                    f"참가비가 부족해요.\n필요한 참가비: **{fee:,} {fee_label}**\n현재 보유량: **{balance:,} {fee_label}**",
                    ephemeral=True,
                )
                return

        await DB.execute(
            "INSERT INTO event_participants (event_id, user_id, joined_at) VALUES (?, ?, ?)",
            (self.event_id, user.id, time.time()),
        )
        await DB.commit()
        embed = await build_event_embed(self.event_id)
        await interaction.response.edit_message(embed=embed, view=self)
        await interaction.followup.send("🎉 참가 신청 완료! 좋은 결과가 있기를 바랄게요 🍀", ephemeral=True)

    @discord.ui.button(label="참여취소", style=discord.ButtonStyle.danger, emoji="❌")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        assert DB is not None
        event = await self.get_event()
        if event is None or not int(event["active"]):
            await interaction.response.send_message("이 이벤트는 이미 마감됐어요.", ephemeral=True)
            return
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("서버 안에서만 쓸 수 있어요. 서버 채널에서 다시 실행해 주세요!", ephemeral=True)
            return
        async with DB.execute(
            "DELETE FROM event_participants WHERE event_id=? AND user_id=?",
            (self.event_id, interaction.user.id),
        ) as cursor:
            removed = cursor.rowcount == 1
        if not removed:
            await interaction.response.send_message("아직 이 이벤트에 참가하지 않았어요. 먼저 참가 버튼을 눌러 주세요!", ephemeral=True)
            return
        await DB.commit()
        fee = int(event["entry_fee"])
        fee_type = str(event["entry_fee_type"] or "coins")
        if fee > 0:
            await refund_event_currency(interaction.guild.id, interaction.user, fee, fee_type)
        embed = await build_event_embed(self.event_id)
        await interaction.response.edit_message(embed=embed, view=self)
        await interaction.followup.send(
            "참가 신청을 취소했어요." + (" 참가비는 돌려 드렸어요." if fee > 0 else ""),
            ephemeral=True,
        )

    @discord.ui.button(label="참여자 보기", style=discord.ButtonStyle.secondary, emoji="👥")
    async def show_participants(self, interaction: discord.Interaction, button: discord.ui.Button):
        assert DB is not None
        ids = await get_event_participants(self.event_id)
        if not ids:
            description = "아직 참여자가 없어요."
        else:
            description = "\n".join(f"{index}. <@{user_id}>" for index, user_id in enumerate(ids, 1))
            if len(description) > 3900:
                description = description[:3800] + "\n... 목록이 길어서 일부만 보여 드려요."
        embed = discord.Embed(title="👥 이벤트 참여자", description=description, color=discord.Color.blurple())
        await interaction.response.send_message(embed=embed, view=EventParticipantsView(self.event_id), ephemeral=True)


async def award_event_exp(guild: discord.Guild, user_id: int, amount: int) -> None:
    """서버에서 나간 당첨자에게도 EXP를 지급하고, 접속 중이면 레벨업을 알립니다."""
    assert DB is not None
    row = await ensure_user(guild.id, user_id)
    old_level = int(row["level"])
    current_level = old_level
    current_exp = int(row["exp"]) + amount
    while current_exp >= required_exp(current_level):
        current_exp -= required_exp(current_level)
        current_level += 1
    await DB.execute(
        "UPDATE users SET exp=?, level=? WHERE guild_id=? AND user_id=?",
        (current_exp, current_level, guild.id, user_id),
    )
    await DB.commit()
    if current_level > old_level:
        member = guild.get_member(user_id)
        if member is None:
            try:
                member = await guild.fetch_member(user_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                member = None
        if member is not None:
            await announce_level_up(member, old_level, current_level)


async def finish_event(event_id: int) -> None:
    """만료 이벤트를 원자적으로 한 번만 종료하고 원본 메시지에 결과를 반영합니다."""
    assert DB is not None

    async with DB.execute(
        "SELECT * FROM events WHERE event_id=?", (event_id,)
    ) as cursor:
        event = await cursor.fetchone()

    if event is None or not int(event["active"]):
        return

    # 채널에 접근할 수 없으면 이벤트를 종료 처리하지 않고 다음 주기에 다시 시도합니다.
    channel = bot.get_channel(int(event["channel_id"]))
    if channel is None:
        try:
            channel = await bot.fetch_channel(int(event["channel_id"]))
        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
            print(f"이벤트 채널 조회 실패 (event={event_id}): {exc!r}")
            return

    if not isinstance(channel, discord.TextChannel):
        print(f"이벤트 채널이 텍스트 채널이 아닙니다 (event={event_id}).")
        return

    # 여러 worker/봇 프로세스가 동시에 호출해도 한 곳만 active=1을 0으로 바꿀 수 있습니다.
    async with DB.execute(
        "UPDATE events SET active=0 WHERE event_id=? AND active=1 AND ends_at<=?",
        (event_id, time.time()),
    ) as cursor:
        claimed = cursor.rowcount == 1
    await DB.commit()

    if not claimed:
        return

    ids = await get_event_participants(event_id)
    winners = random.sample(ids, min(len(ids), int(event["winner_count"]))) if ids else []
    reward_type = str(event["reward_type"] or "coins")
    reward_label = CURRENCY_LABELS.get(reward_type, "엔")

    try:
        reward_amount: int | None = int(event["prize"])
    except (TypeError, ValueError):
        # 업데이트 전 버전의 문자형 보상은 텍스트 그대로 발표하고 자동 지급은 건너뜁니다.
        reward_amount = None

    paid_count = 0
    for user_id in winners:
        if reward_amount is None:
            continue
        try:
            if reward_type == "exp":
                await award_event_exp(channel.guild, user_id, reward_amount)
            else:
                await add_coins(channel.guild.id, user_id, reward_amount)
            paid_count += 1
        except Exception as exc:
            print(f"이벤트 보상 지급 실패 (event={event_id}, user={user_id}): {exc!r}")

    if winners:
        winner_text = "\n".join(f"🏆 <@{user_id}>" for user_id in winners)
        reward_display = (
            f"{reward_amount:,} {reward_label} (1인당)"
            if reward_amount is not None else str(event["prize"])
        )
        description = (
            f"🎉 이벤트가 끝났어요! 당첨된 분들, 축하해요!\n\n**당첨자**\n{winner_text}\n\n"
            f"**보상:** {reward_display}"
        )
        if reward_amount is not None and paid_count < len(winners):
            description += f"\n⚠️ {len(winners) - paid_count}명은 보상을 지급하지 못했어요. 운영진이 확인해 주세요."
    else:
        description = "이벤트가 끝났어요. 참여한 사람이 없어서 당첨자를 뽑지 못했어요."

    result = discord.Embed(
        title="🎊 이벤트 결과",
        description=description,
        color=discord.Color.gold(),
    )

    # 결과 메시지를 새로 게시하지 않습니다. 종료 공지 원본만 수정합니다.
    # 원본이 삭제되었거나 접근 불가여도 새 결과 메시지를 만들어 반복 게시하지 않습니다.
    try:
        message_id = int(event["message_id"])
        if message_id <= 0:
            print(f"이벤트 원본 메시지 ID가 없어 결과를 수정하지 못했습니다 (event={event_id}).")
            return
        original_message = await channel.fetch_message(message_id)
        await original_message.edit(
            embed=result,
            view=None,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except discord.NotFound:
        print(f"이벤트 원본 메시지가 삭제되어 결과를 게시하지 않았습니다 (event={event_id}).")
    except (discord.Forbidden, discord.HTTPException) as exc:
        print(f"이벤트 원본 메시지 수정 실패 (event={event_id}): {exc!r}")

async def event_expiry_worker() -> None:
    await bot.wait_until_ready()
    while not bot.is_closed():
        if DB is not None:
            async with DB.execute(
                "SELECT event_id FROM events WHERE active=1 AND ends_at<=?",
                (time.time(),),
            ) as cursor:
                expired = await cursor.fetchall()
            for row in expired:
                await finish_event(int(row["event_id"]))
        await asyncio.sleep(10)


async def auto_chat_worker() -> None:
    """등록된 채널마다 저장된 주기에 맞춰 자동 임베드 메시지를 전송합니다."""
    await bot.wait_until_ready()
    while not bot.is_closed():
        if DB is not None:
            now = time.time()
            async with DB.execute(
                "SELECT guild_id, channel_id, content, interval_seconds "
                "FROM auto_chat_settings "
                "WHERE content<>'' AND next_send_at IS NOT NULL AND next_send_at<=?",
                (now,),
            ) as cursor:
                due_rows = await cursor.fetchall()

            for row in due_rows:
                guild_id = int(row["guild_id"])
                channel_id = int(row["channel_id"])
                interval_seconds = max(60, int(row["interval_seconds"] or 3600))
                content = str(row["content"] or "").strip()
                guild = bot.get_guild(guild_id)
                channel = guild.get_channel(channel_id) if guild else None
                if guild is not None and channel is None:
                    try:
                        channel = await guild.fetch_channel(channel_id)
                    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                        channel = None

                sent = False
                if isinstance(channel, discord.TextChannel) and channel.guild.id == guild_id and content:
                    embed = make_embed(
                        "🐰 우사기 자동 채팅",
                        content,
                        discord.Color.from_rgb(90, 160, 210),
                    )
                    embed.set_footer(text=f"자동 발송 · {format_duration(interval_seconds)}마다")
                    try:
                        await channel.send(
                            embed=embed,
                            allowed_mentions=discord.AllowedMentions.none(),
                        )
                        sent = True
                    except (discord.Forbidden, discord.HTTPException) as exc:
                        print(f"자동 채팅 전송 실패 (guild={guild_id}, channel={channel_id}): {exc!r}")

                # 성공하면 설정 주기 뒤에 다시 보내고, 실패하면 과도한 재시도를 막기 위해 최대 5분 뒤 재시도합니다.
                retry_delay = interval_seconds if sent else min(interval_seconds, 300)
                await DB.execute(
                    "UPDATE auto_chat_settings SET next_send_at=? WHERE guild_id=? AND channel_id=?",
                    (time.time() + retry_delay, guild_id, channel_id),
                )
            if due_rows:
                await DB.commit()
        await asyncio.sleep(5)


@bot.tree.command(name="이벤트개최", description="보상과 참가비를 정하고 서버 멤버들과 이벤트를 열어요.")
@app_commands.describe(
    prize="당첨자 한 명에게 지급할 보상 수량을 입력해 주세요.",
    reward_type="당첨자에게 어떤 보상을 줄지 선택해 주세요.",
    winner_count="당첨자는 몇 명으로 할까요?",
    host="이벤트를 여는 사람을 선택해 주세요.",
    remaining_time="이벤트가 언제 끝날지 입력해 주세요. 예: 2시간 30분, 1일",
    entry_fee="참가비를 입력해 주세요. 무료로 진행하려면 0을 입력하면 돼요.",
    entry_fee_type="참가비로 사용할 재화를 선택해 주세요.",
)
@app_commands.rename(
    prize="보상",
    reward_type="보상종류",
    winner_count="당첨자수",
    host="개최자",
    remaining_time="종료까지남은시간",
    entry_fee="참가비",
    entry_fee_type="참가비종류",
)
@app_commands.choices(
    reward_type=[
        app_commands.Choice(name="엔", value="coins"),
        app_commands.Choice(name="EXP", value="exp"),
    ],
    entry_fee_type=[
        app_commands.Choice(name="엔", value="coins"),
        app_commands.Choice(name="EXP", value="exp"),
    ],
)
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_create_event(
    interaction: discord.Interaction,
    prize: app_commands.Range[int, 1, 1_000_000_000],
    reward_type: app_commands.Choice[str],
    winner_count: app_commands.Range[int, 1, 100],
    host: discord.Member,
    remaining_time: str,
    entry_fee: app_commands.Range[int, 0, 1_000_000_000],
    entry_fee_type: app_commands.Choice[str],
) -> None:
    assert DB is not None and interaction.guild is not None
    duration = parse_event_duration(remaining_time)
    if duration is None:
        await interaction.response.send_message(
            "종료 시간은 `2시간 30분`, `1일`, `45분`처럼 입력해 주세요.",
            ephemeral=True,
        )
        return
    if duration > 365 * 86400:
        await interaction.response.send_message("이벤트 기간은 1년 이내로 설정해 주세요.", ephemeral=True)
        return
    if not isinstance(interaction.channel, discord.TextChannel):
        await interaction.response.send_message("텍스트 채널에서만 이벤트를 개최할 수 있어요.", ephemeral=True)
        return

    ends_at = time.time() + duration
    cursor = await DB.execute(
        """INSERT INTO events
           (guild_id, channel_id, message_id, prize, winner_count, host_id, ends_at,
            entry_fee, active, reward_type, entry_fee_type)
           VALUES (?, ?, 0, ?, ?, ?, ?, ?, 1, ?, ?)""",
        (
            interaction.guild.id, interaction.channel.id, prize, winner_count, host.id,
            ends_at, entry_fee, reward_type.value, entry_fee_type.value,
        ),
    )
    event_id = int(cursor.lastrowid)
    await DB.commit()
    embed = await build_event_embed(event_id)
    await interaction.response.send_message(embed=embed, view=EventView(event_id))
    message = await interaction.original_response()
    await DB.execute("UPDATE events SET message_id=? WHERE event_id=?", (message.id, event_id))
    await DB.commit()


def _event_choice_label(event) -> str:
    """이벤트 선택 목록에 보여줄 한 줄 설명이에요."""
    reward_label = CURRENCY_LABELS.get(str(event["reward_type"] or "coins"), "엔")
    try:
        reward_text = f"{int(event['prize']):,}{reward_label}"
    except (TypeError, ValueError):
        reward_text = str(event["prize"])
    return f"#{int(event['event_id'])} · 보상 {reward_text} · 당첨 {int(event['winner_count'])}명"


async def _active_events_in_guild(guild_id: int):
    assert DB is not None
    async with DB.execute(
        "SELECT * FROM events WHERE guild_id=? AND active=1 ORDER BY event_id",
        (guild_id,),
    ) as cursor:
        return await cursor.fetchall()


@bot.tree.command(name="이벤트종료", description="진행 중인 이벤트를 조기 마감하고 당첨자를 추첨해요.")
@app_commands.describe(event="마감할 이벤트를 골라 주세요. 진행 중인 이벤트가 하나뿐이면 비워 둬도 돼요.")
@app_commands.rename(event="이벤트")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_end_event(
    interaction: discord.Interaction,
    event: int | None = None,
) -> None:
    assert DB is not None and interaction.guild is not None
    events = await _active_events_in_guild(interaction.guild.id)
    if not events:
        await interaction.response.send_message("지금은 진행 중인 이벤트가 없어요. 새 이벤트가 열리면 알려드릴게요!", ephemeral=True)
        return

    target = None
    if event is not None:
        target = next((row for row in events if int(row["event_id"]) == event), None)
        if target is None:
            await interaction.response.send_message(
                "해당 이벤트를 찾지 못했어요. 진행 중인 이벤트 목록에서 다시 선택해 주세요!",
                ephemeral=True,
            )
            return
    elif len(events) == 1:
        target = events[0]
    else:
        # 여러 개가 진행 중이면 이 채널의 이벤트를 우선하고, 그래도 하나로 정해지지 않으면 직접 고르게 해요.
        in_channel = [row for row in events if int(row["channel_id"]) == interaction.channel_id]
        if len(in_channel) == 1:
            target = in_channel[0]
    if target is None:
        listing = "\n".join(f"• {_event_choice_label(row)}" for row in events[:10])
        await interaction.response.send_message(
            f"진행 중인 이벤트가 여러 개예요. 마감할 이벤트를 `이벤트` 항목에서 골라 주세요.\n\n{listing}",
            ephemeral=True,
        )
        return

    event_id = int(target["event_id"])
    await interaction.response.defer(ephemeral=True, thinking=True)
    # 종료 시각을 지금으로 당긴 뒤 자동 종료와 똑같은 절차로 마감해요. (중복 지급 방지)
    await DB.execute(
        "UPDATE events SET ends_at=? WHERE event_id=? AND active=1",
        (time.time() - 1, event_id),
    )
    await DB.commit()
    await finish_event(event_id)

    async with DB.execute("SELECT active FROM events WHERE event_id=?", (event_id,)) as cursor:
        row = await cursor.fetchone()
    if row is not None and not int(row["active"]):
        link = f"https://discord.com/channels/{interaction.guild.id}/{int(target['channel_id'])}/{int(target['message_id'])}"
        await interaction.followup.send(
            f"✅ 이벤트를 마감했어요! (#{event_id}) 결과는 [이벤트 메시지]({link})에서 확인해 주세요.",
            ephemeral=True,
        )
    else:
        await interaction.followup.send(
            "이벤트를 바로 마감하지 못했어요. 이벤트가 열린 채널에 봇이 접근할 수 있는지 확인해 주세요. "
            "잠시 뒤 자동으로 다시 시도할 거예요.",
            ephemeral=True,
        )


@slash_end_event.autocomplete("event")
async def slash_end_event_autocomplete(
    interaction: discord.Interaction, current: str,
) -> list[app_commands.Choice[int]]:
    if interaction.guild is None or DB is None:
        return []
    keyword = current.strip().lstrip("#")
    choices: list[app_commands.Choice[int]] = []
    for row in await _active_events_in_guild(interaction.guild.id):
        label = _event_choice_label(row)
        if keyword and keyword not in label:
            continue
        choices.append(app_commands.Choice(name=label[:100], value=int(row["event_id"])))
    return choices[:25]


# ============================================================
# 티켓 패널 설정 (관리자 전용)
# ============================================================
@bot.tree.command(name="티켓패널", description="멤버들이 신고, 문의, 버그 제보를 남길 수 있는 티켓 패널을 게시해요.")
@app_commands.describe(channel="티켓 패널을 올릴 채널을 선택해 주세요. 비워 두면 이 채널에 올릴게요.")
@app_commands.rename(channel="채널")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_ticket_panel(
    interaction: discord.Interaction,
    channel: discord.TextChannel | None = None,
) -> None:
    target = channel or interaction.channel
    if not isinstance(target, discord.TextChannel):
        await interaction.response.send_message("티켓 패널을 게시할 텍스트 채널을 먼저 지정해 주세요!", ephemeral=True)
        return

    embed = discord.Embed(
        title="🎫 무엇을 도와드릴까요?",
        description="**티켓 만들기**를 누르고 신고, 문의, 버그 제보 중 필요한 항목을 골라 주세요. 운영진이 확인하고 답변드릴게요!",
        color=discord.Color.blurple(),
    )
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        await target.send(embed=embed, view=TicketPanelView())
    except discord.Forbidden:
        await interaction.followup.send("봇이 해당 채널에 메시지를 보낼 수 없어요. 채널의 메시지 전송 권한을 확인해 주세요!", ephemeral=True)
        return
    except discord.HTTPException as exc:
        print(f"티켓 패널 전송 실패: {exc!r}")
        await interaction.followup.send("티켓 패널을 게시하지 못했어요. 봇에 메시지 전송과 임베드 링크 권한이 있는지 확인해 주세요!", ephemeral=True)
        return

    await interaction.followup.send(f"✅ {target.mention}에 티켓 패널을 올렸어요.", ephemeral=True)


@bot.tree.command(name="티켓관리자역할", description="티켓을 확인하고 호출 알림을 받을 운영진 역할을 지정해요.")
@app_commands.describe(role="티켓을 담당할 운영진 역할을 선택해 주세요.")
@app_commands.rename(role="역할")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_set_ticket_admin_role(
    interaction: discord.Interaction,
    role: discord.Role,
) -> None:
    assert DB is not None and interaction.guild is not None
    await get_guild_settings(interaction.guild.id)
    await DB.execute(
        "UPDATE guild_settings SET ticket_admin_role_id=? WHERE guild_id=?",
        (role.id, interaction.guild.id),
    )
    await DB.commit()
    await interaction.response.send_message(
        f"✅ {role.mention} 역할을 티켓 관리자로 지정했어요. 새로 열리는 티켓부터 이 역할로 관리하고, 운영진 호출도 이 역할에 전달돼요.",
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.tree.command(name="티켓메시지", description="새 티켓이 열렸을 때 처음 표시할 안내 문구를 설정해요.")
@app_commands.describe(message="티켓에 표시할 문구를 입력해 주세요. `{user}`, `{username}`, `{ticket_type}`을 사용할 수 있어요.")
@app_commands.rename(message="내용")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_set_ticket_message(interaction: discord.Interaction, message: str) -> None:
    assert DB is not None and interaction.guild is not None
    message = message.strip()
    if not message or len(message) > 1800:
        await interaction.response.send_message("안내 문구는 1~1,800자 사이로 작성해 주세요!", ephemeral=True)
        return
    await DB.execute(
        "INSERT INTO ticket_settings (guild_id, welcome_message) VALUES (?, ?) "
        "ON CONFLICT(guild_id) DO UPDATE SET welcome_message=excluded.welcome_message",
        (interaction.guild.id, message),
    )
    await DB.commit()
    await interaction.response.send_message(
        "✅ 안내 문구를 저장했어요. 다음에 만들어지는 티켓부터 적용할게요.",
        ephemeral=True,
    )


async def save_ticket_category(
    interaction: discord.Interaction,
    ticket_key: str,
    category: discord.CategoryChannel,
) -> None:
    """티켓 종류별 채널 생성 카테고리를 서버 설정에 저장합니다."""
    assert DB is not None and interaction.guild is not None
    column = TICKET_CATEGORY_COLUMNS[ticket_key]  # 코드 안의 고정 값만 사용합니다.
    ticket_label = TICKET_TYPES[ticket_key]
    await get_guild_settings(interaction.guild.id)
    await DB.execute(
        f"UPDATE guild_settings SET {column}=? WHERE guild_id=?",
        (category.id, interaction.guild.id),
    )
    await DB.commit()
    await interaction.response.send_message(
        f"✅ {ticket_label} 티켓은 이제 {category.name} 카테고리에 만들어져요.",
        ephemeral=True,
    )


@bot.tree.command(name="신고채널생성", description="신고 티켓을 만들 카테고리를 지정해요.")
@app_commands.describe(category="신고 티켓을 모아둘 카테고리를 선택해 주세요.")
@app_commands.rename(category="카테고리")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_set_report_category(
    interaction: discord.Interaction,
    category: discord.CategoryChannel,
) -> None:
    await save_ticket_category(interaction, "report", category)


@bot.tree.command(name="문의채널생성", description="문의 티켓을 만들 카테고리를 지정해요.")
@app_commands.describe(category="문의 티켓을 모아둘 카테고리를 선택해 주세요.")
@app_commands.rename(category="카테고리")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_set_inquiry_category(
    interaction: discord.Interaction,
    category: discord.CategoryChannel,
) -> None:
    await save_ticket_category(interaction, "inquiry", category)


@bot.tree.command(name="버그제보채널생성", description="버그 제보 티켓을 만들 카테고리를 지정해요.")
@app_commands.describe(category="버그 제보 티켓을 모아둘 카테고리를 선택해 주세요.")
@app_commands.rename(category="카테고리")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_set_bug_category(
    interaction: discord.Interaction,
    category: discord.CategoryChannel,
) -> None:
    await save_ticket_category(interaction, "bug", category)


# ============================================================
# 채팅 청소 (관리자 전용)
# ============================================================
CLEAN_RANGE_DAYS = 7


@bot.tree.command(name="청소", description="이 채널에서 최근 7일 동안 올라온 메시지를 지정한 개수만큼 삭제해요.")
@app_commands.describe(amount="삭제할 메시지 수를 입력해 주세요. (1~500개)")
@app_commands.rename(amount="개수")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_clean(
    interaction: discord.Interaction,
    amount: app_commands.Range[int, 1, 500],
) -> None:
    channel = interaction.channel
    if interaction.guild is None or not isinstance(channel, (discord.TextChannel, discord.Thread)):
        await interaction.response.send_message("텍스트 채널 안에서만 사용할 수 있어요.", ephemeral=True)
        return

    permissions = channel.permissions_for(interaction.guild.me)
    if not (permissions.manage_messages and permissions.read_message_history):
        await interaction.response.send_message(
            "봇에게 이 채널의 `메시지 관리`와 `메시지 기록 보기` 권한이 필요해요.",
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    cutoff = datetime.now(UTC) - timedelta(days=CLEAN_RANGE_DAYS)
    try:
        # after를 쓰면 기본이 오래된 순이라서, 최신 메시지부터 지우도록 oldest_first=False를 명시합니다.
        deleted = await channel.purge(
            limit=amount,
            after=cutoff,
            oldest_first=False,
            check=lambda message: not message.pinned,
            reason=f"/청소 사용: {interaction.user} ({interaction.user.id})",
        )
    except discord.Forbidden:
        await interaction.followup.send("메시지를 삭제할 권한이 없어요. 봇에 메시지 관리 권한이 있는지 확인해 주세요!", ephemeral=True)
        return
    except discord.HTTPException as exc:
        print(f"청소 실패: {exc!r}")
        await interaction.followup.send("메시지를 삭제하다가 문제가 생겼어요. 잠시 뒤 다시 시도해 주세요!", ephemeral=True)
        return

    await interaction.followup.send(
        f"🧹 최근 {CLEAN_RANGE_DAYS}일 이내 메시지 **{len(deleted)}개**를 지웠어요. (고정된 메시지는 건너뛰어요)",
        ephemeral=True,
    )


# ============================================================
# 8) 돈 벌기: 제초하기
# ============================================================
async def do_work(member: discord.Member) -> str:
    assert DB is not None
    row = await ensure_user(member.guild.id, member.id)
    now = time.time()
    last_work = row["last_work"]
    if last_work is not None:
        remaining = WORK_COOLDOWN_SECONDS - (now - float(last_work))
        if remaining > 0:
            return f"아직 제초할 시간이 아니에요. **{format_duration(remaining)}** 후에 다시 시도해 주세요."

    base_earned = random.randint(WORK_MIN_COINS, WORK_MAX_COINS)
    earned = await boosted_coin_amount(member.guild.id, member.id, base_earned)
    async with DB.execute(
        """UPDATE users SET coins=coins+?, last_work=?
           WHERE guild_id=? AND user_id=?
             AND (last_work IS NULL OR last_work <= ?)""",
        (earned, now, member.guild.id, member.id, now - WORK_COOLDOWN_SECONDS),
    ) as cursor:
        updated_ok = cursor.rowcount == 1
    await DB.commit()
    if not updated_ok:
        latest = await ensure_user(member.guild.id, member.id)
        remaining = WORK_COOLDOWN_SECONDS - (now - float(latest["last_work"] or now))
        return f"아직 제초하기엔 너무 힘들어요. **{format_duration(remaining)}** 후에 다시 시도해 주세요."
    updated = await ensure_user(member.guild.id, member.id)
    return f"🌿 제초 완료! **{earned:,}엔**을 벌었어요.\n현재 엔: **{int(updated['coins']):,}엔**"


@bot.tree.command(name="제초하기", description="30분마다 제초하고 엔을 모아 보세요! 운 좋으면 제법 짭짤해요.")
@app_commands.guild_only()
async def slash_work(interaction: discord.Interaction) -> None:
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message("이 기능은 서버 안에서만 쓸 수 있어요. 서버 채널에서 다시 이용해 주세요!", ephemeral=True)
        return
    result = await do_work(interaction.user)
    await interaction.response.send_message(result, ephemeral=True)


@bot.command(name="제초")
@commands.guild_only()
async def prefix_work(ctx: commands.Context) -> None:
    if isinstance(ctx.author, discord.Member):
        await ctx.reply(await do_work(ctx.author), mention_author=False)


# ============================================================
# 8-2) 엔 배팅 미니게임: /도박, /가위바위보, /홀짝
# ============================================================
# /도박을 할 때마다 아래 중 하나가 무작위로 걸립니다. (이길 확률 %, 질 확률 %)
# 이기기 쉬운 확률과 어려운 확률을 같은 수로 섞어서, 평균 승률이 정확히 50%예요.
# (2배 지급이라 평균 승률이 50%보다 높으면 엔이 계속 불어나기 때문이에요.)
# 확률을 바꾸고 싶으면 이 목록만 고치면 돼요. 각 쌍의 합계는 항상 100이어야 해요.
GAME_ODDS: list[tuple[int, int]] = [
    (90, 10), (80, 20), (75, 25), (67, 33), (65, 35), (60, 40),
    (50, 50),
    (40, 60), (35, 65), (33, 67), (25, 75), (20, 80), (10, 90),
]
# /도박결과지연으로 설정할 수 있는 최대 시간(초)
GAMBLE_DELAY_MAX = 60
# 가위바위보에서 비겼을 때 걸었던 엔을 돌려줄지 정해요. False면 비겨도 잃어요.
RPS_DRAW_REFUNDS = True
# 버튼을 누르지 않고 기다릴 수 있는 시간(초). 시간이 지나면 엔은 차감되지 않고 게임이 닫혀요.
GAME_VIEW_TIMEOUT = 60
# 도박·올인·가위바위보·홀짝에서 걸 수 있는 최소 베팅액(엔)
MIN_BET = 500
# 홀짝에서 뽑는 숫자 범위: 1부터 이 값까지 (10이면 1~10 중에서 하나를 뽑아요)
ODD_EVEN_MAX = 10

RPS_EMOJI = {"가위": "✌️", "바위": "✊", "보": "✋"}
RPS_BEATS = {"가위": "보", "바위": "가위", "보": "바위"}  # 왼쪽이 오른쪽을 이겨요.


async def get_coins(guild_id: int, user_id: int) -> int:
    row = await ensure_user(guild_id, user_id)
    return int(row["coins"])


async def settle_game(guild_id: int, user_id: int, bet: int, outcome: str) -> int:
    """걸었던 엔은 이미 차감된 상태예요. 결과에 맞게 돌려줄 엔을 지급하고 현재 보유 엔을 반환합니다.

    승리: 걸었던 엔의 2배 지급 / 무승부(환불 설정 시): 걸었던 엔 반환 / 패배: 지급 없음.
    도박 보상에는 라멘 2배 효과를 적용하지 않아요. (add_coins 사용)
    """
    if outcome == "win":
        await add_coins(guild_id, user_id, bet * 2)
    elif outcome == "draw":
        await add_coins(guild_id, user_id, bet)
    return await get_coins(guild_id, user_id)


def game_result_text(outcome: str, bet: int, balance: int) -> tuple[str, discord.Color]:
    if outcome == "win":
        text = (
            f"🎉 **이겼어요!** 걸었던 **{bet:,}엔**이 두 배가 되어 돌아왔어요.\n"
            f"**+{bet:,}엔**"
        )
        color = discord.Color.green()
    elif outcome == "draw":
        text = f"🤝 **비겼어요!** 걸었던 **{bet:,}엔**은 그대로 돌려받았어요."
        color = discord.Color.light_grey()
    else:
        text = f"💸 **아쉽게 졌어요.** 이번 판에 걸었던 **{bet:,}엔**은 돌려받지 못했어요.\n**-{bet:,}엔**"
        color = discord.Color.red()
    return f"{text}\n\n현재 엔: **{balance:,}엔**", color


async def reject_if_cannot_bet(interaction: discord.Interaction, bet: int) -> bool:
    """서버 밖이거나 엔이 부족하면 안내하고 True를 반환합니다. (게임을 시작하면 안 되는 경우)"""
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message("이 기능은 서버 안에서만 쓸 수 있어요. 서버 채널에서 다시 이용해 주세요!", ephemeral=True)
        return True
    if bet < MIN_BET:
        await interaction.response.send_message(
            f"최소 **{MIN_BET:,}엔**부터 걸 수 있어요. 금액을 다시 확인해 주세요!", ephemeral=True,
        )
        return True
    balance = await get_coins(interaction.guild.id, interaction.user.id)
    if balance < bet:
        await interaction.response.send_message(
            f"엔이 부족해요. 걸려는 금액은 **{bet:,}엔**인데 현재 엔은 **{balance:,}엔**이에요.",
            ephemeral=True,
        )
        return True
    return False


class BetGameView(discord.ui.View):
    """버튼 게임 공통 뷰: 명령어를 쓴 사람만 누를 수 있고, 한 번만 진행돼요.

    엔은 명령어를 쓸 때가 아니라 버튼을 누르는 순간 한 번에 차감해요.
    그래서 버튼을 누르지 않고 시간이 지나거나 봇이 재시작돼도 엔이 사라지지 않아요.
    """

    def __init__(self, player_id: int, guild_id: int, bet: int) -> None:
        super().__init__(timeout=GAME_VIEW_TIMEOUT)
        self.player_id = player_id
        self.guild_id = guild_id
        self.bet = bet
        self.finished = False
        self.message: discord.Message | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.player_id:
            await interaction.response.send_message(
                "이 게임은 처음 명령어를 실행한 분만 이어서 할 수 있어요!", ephemeral=True
            )
            return False
        return True

    async def begin_round(self, interaction: discord.Interaction) -> bool:
        """버튼을 누른 순간 걸었던 엔을 차감해요. 진행할 수 있으면 True를 반환합니다."""
        if self.finished:
            await interaction.response.send_message("이번 판은 이미 끝났어요. 새로 시작해서 다시 도전해 주세요!", ephemeral=True)
            return False
        # 버튼을 연타해도 한 번만 진행되도록, 아래 await보다 먼저 표시해 둡니다.
        self.finished = True
        if not await try_spend_coins(self.guild_id, self.player_id, self.bet):
            balance = await get_coins(self.guild_id, self.player_id)
            self.stop()
            await interaction.response.edit_message(
                embed=make_embed(
                    "❌ 엔이 부족해요",
                    f"지금 잔액은 **{balance:,}엔**이에요. 걸려는 금액 **{self.bet:,}엔**보다 부족해서 이번 판은 취소했어요.\n"
                    "이번 판은 취소했어요. 엔은 하나도 빠져나가지 않았으니 걱정하지 마세요!",
                    discord.Color.red(),
                ),
                view=None,
            )
            return False
        return True

    async def finish_round(
        self,
        interaction: discord.Interaction,
        title: str,
        outcome: str,
        details: str,
    ) -> None:
        balance = await settle_game(self.guild_id, self.player_id, self.bet, outcome)
        result_text, color = game_result_text(outcome, self.bet, balance)
        self.stop()
        await interaction.response.edit_message(
            embed=make_embed(title, f"{details}\n\n{result_text}", color),
            view=None,
        )

    async def on_timeout(self) -> None:
        if self.finished or self.message is None:
            return
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        try:
            await self.message.edit(
                embed=make_embed(
                    "⌛ 시간이 지났어요",
                    "버튼을 누르지 않아 게임이 닫혔어요. 엔은 차감되지 않았어요.",
                    discord.Color.light_grey(),
                ),
                view=self,
            )
        except discord.HTTPException:
            pass


class RPSView(BetGameView):
    def __init__(self, player_id: int, guild_id: int, bet: int) -> None:
        super().__init__(player_id, guild_id, bet)
        for name, emoji in RPS_EMOJI.items():
            button = discord.ui.Button(label=name, emoji=emoji, style=discord.ButtonStyle.primary)

            async def callback(interaction: discord.Interaction, choice: str = name) -> None:
                await self.play(interaction, choice)

            button.callback = callback
            self.add_item(button)

    async def play(self, interaction: discord.Interaction, choice: str) -> None:
        if not await self.begin_round(interaction):
            return
        bot_choice = random.choice(list(RPS_EMOJI))
        if choice == bot_choice:
            outcome = "draw" if RPS_DRAW_REFUNDS else "lose"
        elif RPS_BEATS[choice] == bot_choice:
            outcome = "win"
        else:
            outcome = "lose"
        details = (
            f"나: {RPS_EMOJI[choice]} **{choice}**\n"
            f"우사기: {RPS_EMOJI[bot_choice]} **{bot_choice}**"
        )
        await self.finish_round(interaction, "✌️ 가위바위보 결과", outcome, details)


class OddEvenView(BetGameView):
    def __init__(self, player_id: int, guild_id: int, bet: int) -> None:
        super().__init__(player_id, guild_id, bet)
        for name in ("홀", "짝"):
            button = discord.ui.Button(label=name, style=discord.ButtonStyle.primary)

            async def callback(interaction: discord.Interaction, choice: str = name) -> None:
                await self.play(interaction, choice)

            button.callback = callback
            self.add_item(button)

    async def play(self, interaction: discord.Interaction, choice: str) -> None:
        if not await self.begin_round(interaction):
            return
        number = random.randint(1, ODD_EVEN_MAX)
        answer = "홀" if number % 2 == 1 else "짝"
        outcome = "win" if choice == answer else "lose"
        details = f"내가 고른 것: **{choice}**\n나온 숫자: **{number}** → **{answer}**"
        await self.finish_round(interaction, "🎲 홀짝 결과", outcome, details)


async def start_button_game(
    interaction: discord.Interaction, view: BetGameView, embed: discord.Embed,
) -> None:
    await interaction.response.send_message(embed=embed, view=view)
    try:
        view.message = await interaction.original_response()
    except discord.HTTPException:
        pass


def gamble_result_embed(
    user: discord.abc.User, win_chance: int, outcome: str, bet: int, balance: int,
) -> discord.Embed:
    """/도박 결과 화면: 제목(성공/실패) · 승리 확률 · 결과 박스 · 푸터(프로필 + 잔액)."""
    won = outcome == "win"
    change = f"+{bet:,}" if won else f"-{bet:,}"
    embed = discord.Embed(
        title="🎉 한 판 이겼어요!" if won else "😿 이번 판은 아쉬웠어요",
        description=f"이번 판에서 이길 확률은 **{win_chance}%**였어요.\n\n정산 결과: **{change}엔**",
        color=discord.Color.green() if won else discord.Color.red(),
    )
    embed.set_footer(text=f"지금 잔액 · {balance:,}엔", icon_url=user.display_avatar.url)
    return embed


async def play_gamble(interaction: discord.Interaction, amount: int) -> None:
    """/도박과 /올인이 함께 쓰는 도박 진행 함수예요."""
    if await reject_if_cannot_bet(interaction, amount):
        return
    assert interaction.guild is not None
    guild_id, user_id = interaction.guild.id, interaction.user.id

    # 걸었던 엔을 먼저 원자적으로 차감해서, 동시에 여러 번 실행해도 잔액 이상은 걸 수 없어요.
    if not await try_spend_coins(guild_id, user_id, amount):
        balance = await get_coins(guild_id, user_id)
        await interaction.response.send_message(
            f"앗, 잔액이 부족해요. **{amount:,}엔**이 필요한데 지금은 **{balance:,}엔**만 가지고 있어요.",
            ephemeral=True,
        )
        return

    # 결과는 지금 바로 정해서 정산해 둡니다. 기다리는 동안 봇이 꺼져도 엔이 사라지지 않아요.
    win_chance, _lose_chance = random.choice(GAME_ODDS)
    outcome = "win" if random.randrange(100) < win_chance else "lose"
    balance = await settle_game(guild_id, user_id, amount, outcome)
    result_embed = gamble_result_embed(interaction.user, win_chance, outcome, amount, balance)

    settings = await get_guild_settings(guild_id)
    delay = max(0, min(GAMBLE_DELAY_MAX, int(settings.get("gamble_delay_seconds") or 0)))
    if delay == 0:
        await interaction.response.send_message(embed=result_embed)
        return

    pending_embed = discord.Embed(
        title="🎰 도박 중...",
        description=f"**{amount:,}엔**을 걸었어요.\n과연 누가 이길까요? 잠시만 기다려 주세요!",
        color=discord.Color.blurple(),
    )
    pending_embed.set_footer(
        text=f"{delay}초 뒤에 결과를 보여드릴게요", icon_url=interaction.user.display_avatar.url,
    )
    await interaction.response.send_message(embed=pending_embed)
    await asyncio.sleep(delay)
    try:
        await interaction.edit_original_response(embed=result_embed)
    except discord.HTTPException as exc:
        print(f"도박 결과 표시 실패 ({user_id}): {exc!r}")


@bot.tree.command(name="도박", description="엔을 걸고 한 판 도전해요. 승리하면 두 배로 돌려받고, 패배하면 건 엔을 잃어요.")
@app_commands.describe(amount=f"베팅액을 입력해 주세요. (최소 {MIN_BET:,}엔)")
@app_commands.rename(amount="베팅액")
@app_commands.guild_only()
async def slash_chance_game(
    interaction: discord.Interaction,
    amount: app_commands.Range[int, MIN_BET],
) -> None:
    await play_gamble(interaction, amount)


@bot.tree.command(name="올인", description="지금 가진 엔을 전부 걸고 승부를 봐요.")
@app_commands.guild_only()
async def slash_all_in(interaction: discord.Interaction) -> None:
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message("이 기능은 서버 안에서만 쓸 수 있어요. 서버 채널에서 다시 이용해 주세요!", ephemeral=True)
        return
    balance = await get_coins(interaction.guild.id, interaction.user.id)
    if balance < MIN_BET:
        await interaction.response.send_message(
            f"올인하려면 엔이 최소 **{MIN_BET:,}엔** 있어야 해요. 현재 엔은 **{balance:,}엔**이에요.",
            ephemeral=True,
        )
        return
    await play_gamble(interaction, balance)


@bot.tree.command(name="도박결과지연", description="도박 결과가 공개되기 전까지 기다릴 시간을 초 단위로 설정해요.")
@app_commands.describe(seconds=f"결과가 나오기까지 기다릴 시간을 초 단위로 입력해 주세요. (0~{GAMBLE_DELAY_MAX}, 0이면 바로 나와요)")
@app_commands.rename(seconds="초")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_set_gamble_delay(
    interaction: discord.Interaction,
    seconds: app_commands.Range[int, 0, GAMBLE_DELAY_MAX],
) -> None:
    assert DB is not None and interaction.guild is not None
    await get_guild_settings(interaction.guild.id)
    await DB.execute(
        "UPDATE guild_settings SET gamble_delay_seconds=? WHERE guild_id=?",
        (seconds, interaction.guild.id),
    )
    await DB.commit()
    if seconds == 0:
        message = "✅ 이제 `/도박` 결과가 바로 나와요."
    else:
        message = f"✅ 이제 `/도박` 결과가 **{seconds}초** 뒤에 나와요."
    await interaction.response.send_message(message, ephemeral=True)


@bot.tree.command(name="가위바위보", description="우사기와 가위바위보 한 판 어때요? 이기면 두 배, 지면 건 엔을 잃어요.")
@app_commands.describe(amount=f"베팅액을 입력해 주세요. (최소 {MIN_BET:,}엔)")
@app_commands.rename(amount="베팅액")
@app_commands.guild_only()
async def slash_rps(
    interaction: discord.Interaction,
    amount: app_commands.Range[int, MIN_BET],
) -> None:
    if await reject_if_cannot_bet(interaction, amount):
        return
    assert interaction.guild is not None
    view = RPSView(interaction.user.id, interaction.guild.id, amount)
    rule = "이기면 **두 배**, 지면 걸었던 엔을 잃어요."
    if RPS_DRAW_REFUNDS:
        rule += " 비기면 걸었던 엔을 돌려받아요."
    embed = make_embed(
        "✌️ 가위바위보",
        f"**{amount:,}엔**을 걸고 도전해요!\n{rule}\n\n아래 버튼에서 하나를 골라 주세요.",
        discord.Color.blurple(),
    )
    embed.set_author(name=interaction.user.display_name, icon_url=interaction.user.display_avatar.url)
    await start_button_game(interaction, view, embed)


@bot.tree.command(name="홀짝", description="홀짝을 맞혀 보세요! 맞히면 두 배로 받고, 틀리면 건 엔을 잃어요.")
@app_commands.describe(amount=f"베팅액을 입력해 주세요. (최소 {MIN_BET:,}엔)")
@app_commands.rename(amount="베팅액")
@app_commands.guild_only()
async def slash_odd_even(
    interaction: discord.Interaction,
    amount: app_commands.Range[int, MIN_BET],
) -> None:
    if await reject_if_cannot_bet(interaction, amount):
        return
    assert interaction.guild is not None
    view = OddEvenView(interaction.user.id, interaction.guild.id, amount)
    embed = make_embed(
        "🎲 홀짝",
        f"**{amount:,}엔**을 걸고 도전해요!\n맞히면 **두 배**, 틀리면 걸었던 엔을 잃어요.\n\n"
        f"1부터 {ODD_EVEN_MAX} 사이의 숫자가 하나 정해졌어요. **홀**일까요, **짝**일까요?",
        discord.Color.blurple(),
    )
    embed.set_author(name=interaction.user.display_name, icon_url=interaction.user.display_avatar.url)
    await start_button_game(interaction, view, embed)


# 참참참에서 이겼을 때 받는 배수: 걸었던 엔의 몇 배를 돌려받을지 정해요. (4배면 걸었던 엔 x4 지급)
CHAMCHAMCHAM_MULTIPLIER = 4


class ChamChamChamView(BetGameView):
    """엔을 걸고 우사기와 한 번 참참참을 하는 방향 선택 버튼.

    엔은 버튼을 누르는 순간 차감돼요. 방향이 같으면 4배, 다르면 걸었던 엔을 잃어요.
    """

    DIRECTIONS = {
        "위": "⬆️",
        "아래": "⬇️",
        "왼쪽": "⬅️",
        "오른쪽": "➡️",
    }

    def __init__(self, player_id: int, guild_id: int, bet: int) -> None:
        super().__init__(player_id, guild_id, bet)

        for index, (direction, emoji) in enumerate(self.DIRECTIONS.items()):
            button = discord.ui.Button(
                label=direction,
                emoji=emoji,
                style=discord.ButtonStyle.primary,
                row=index // 2,
            )

            async def callback(
                interaction: discord.Interaction, choice: str = direction,
            ) -> None:
                await self.play(interaction, choice)

            button.callback = callback
            self.add_item(button)

    async def finish_round(
        self,
        interaction: discord.Interaction,
        title: str,
        outcome: str,
        details: str,
    ) -> None:
        if outcome != "win":
            await super().finish_round(interaction, title, outcome, details)
            return
        payout = self.bet * CHAMCHAMCHAM_MULTIPLIER
        await add_coins(self.guild_id, self.player_id, payout)
        balance = await get_coins(self.guild_id, self.player_id)
        result_text = (
            f"🎉 **이겼어요!** 걸었던 **{self.bet:,}엔**이 **{CHAMCHAMCHAM_MULTIPLIER}배**가 되어 돌아왔어요.\n"
            f"**+{payout - self.bet:,}엔**\n\n"
            f"현재 엔: **{balance:,}엔**"
        )
        self.stop()
        await interaction.response.edit_message(
            embed=make_embed(title, f"{details}\n\n{result_text}", discord.Color.green()),
            view=None,
        )

    async def play(self, interaction: discord.Interaction, choice: str) -> None:
        if not await self.begin_round(interaction):
            return
        bot_choice = random.choice(list(self.DIRECTIONS))
        details = (
            f"나: {self.DIRECTIONS[choice]} **{choice}**\n"
            f"우사기: {self.DIRECTIONS[bot_choice]} **{bot_choice}**"
        )
        if choice == bot_choice:
            await self.finish_round(
                interaction,
                "🎯 앗싸! 우사기를 이겼어요!",
                "win",
                details + "\n\n우사기와 같은 방향이었어요! 이번 판은 당신의 승리예요!",
            )
        else:
            await self.finish_round(
                interaction,
                "🐰 이번 판은 우사기의 승리!",
                "lose",
                details + "\n\n아쉽네요! 다음 판에 다시 도전해 보세요.",
            )


@bot.tree.command(name="참참참", description=f"엔을 걸고 우사기와 참참참을 해요. 방향이 같으면 {CHAMCHAMCHAM_MULTIPLIER}배, 다르면 걸었던 엔을 잃어요.")
@app_commands.describe(amount=f"베팅액을 입력해 주세요. (최소 {MIN_BET:,}엔)")
@app_commands.rename(amount="베팅액")
@app_commands.guild_only()
async def slash_chamchamcham(
    interaction: discord.Interaction,
    amount: app_commands.Range[int, MIN_BET],
) -> None:
    if await reject_if_cannot_bet(interaction, amount):
        return
    assert interaction.guild is not None
    view = ChamChamChamView(interaction.user.id, interaction.guild.id, amount)
    embed = make_embed(
        "🐰 우사기와 참참참!",
        f"**{amount:,}엔**을 걸고 도전해요!\n"
        f"방향이 같으면 **{CHAMCHAMCHAM_MULTIPLIER}배**, 다르면 걸었던 엔을 잃어요.\n\n"
        "위, 아래, 왼쪽, 오른쪽 중 하나를 골라 주세요.",
        discord.Color.blurple(),
    )
    embed.set_author(name=interaction.user.display_name, icon_url=interaction.user.display_avatar.url)
    await start_button_game(interaction, view, embed)


# ============================================================
# 복권 / 즉석복권
# ============================================================
# --- /복권 설정 ---
LOTTERY_WIN_CHANCE = 15            # 당첨 확률(%)
LOTTERY_PRIZE = 2_600_000          # 당첨금(엔)
LOTTERY_PRICE = 5_000              # 복권 1장 구매 가격(엔)
LOTTERY_COOLDOWN_SECONDS = 0       # 다시 뽑기까지 기다리는 시간(초). 0이면 제한 없어요.
LOTTERY_DELAY_SECONDS = 3          # 결과가 나오기까지 기다리는 시간(초)
LOTTERY_COOLDOWNS: dict[tuple[int, int], float] = {}

# --- /즉석복권 설정 ---
SCRATCH_PRICE = 2_000              # 1장 가격(엔)
SCRATCH_CELL_COUNT = 6             # 긁는 칸 수 (3칸씩 2줄)
SCRATCH_VIEW_TIMEOUT = 120         # 버튼을 누르지 않고 기다릴 수 있는 시간(초)
SCRATCH_CELL_EMOJI = "🤑"
# (당첨금, 확률(%), 표시 이름) — 같은 금액 3개가 나오면 그 금액을 받아요.
SCRATCH_PRIZES: list[tuple[int, float, str]] = [
    (5_000, 10.84, "5천엔"),
    (10_000, 4, "1만엔"),
    (50_000, 0.5, "5만엔"),
    (500_000, 0.05, "50만엔"),
    (5_000_000, 0.005, "500만엔"),
]
SCRATCH_LABELS = {amount: label for amount, _chance, label in SCRATCH_PRIZES}


@bot.tree.command(name="복권", description=f"한 장에 {LOTTERY_PRICE:,}엔! {LOTTERY_WIN_CHANCE}% 확률로 {LOTTERY_PRIZE:,}엔에 당첨돼요.")
@app_commands.guild_only()
async def slash_lottery(interaction: discord.Interaction) -> None:
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message("이 기능은 서버 안에서만 쓸 수 있어요. 서버 채널에서 다시 이용해 주세요!", ephemeral=True)
        return
    guild_id, user = interaction.guild.id, interaction.user

    if LOTTERY_COOLDOWN_SECONDS > 0:
        remaining = LOTTERY_COOLDOWNS.get((guild_id, user.id), 0.0) + LOTTERY_COOLDOWN_SECONDS - time.time()
        if remaining > 0:
            await interaction.response.send_message(
                f"아직 새 복권을 살 수 없어요. **{format_duration(remaining)}**만 더 기다렸다가 다시 와 주세요!",
                ephemeral=True,
            )
            return

    if LOTTERY_PRICE > 0 and not await try_spend_coins(guild_id, user.id, LOTTERY_PRICE):
        balance = await get_coins(guild_id, user.id)
        await interaction.response.send_message(
            f"복권 한 장은 **{LOTTERY_PRICE:,}엔**이에요. 지금 잔액은 **{balance:,}엔**이라 구매할 수 없어요. 조금만 더 모아서 다시 와 주세요!",
            ephemeral=True,
        )
        return
    LOTTERY_COOLDOWNS[(guild_id, user.id)] = time.time()

    # 결과는 지금 바로 정해서 지급해 둡니다. 기다리는 동안 봇이 꺼져도 당첨금은 사라지지 않아요.
    won = random.random() * 100 < LOTTERY_WIN_CHANCE
    if won:
        await add_coins(guild_id, user.id, LOTTERY_PRIZE)
    balance = await get_coins(guild_id, user.id)

    pending_embed = discord.Embed(
        title="🐰 우사기가 복권을 뽑고 있어요!",
        description=f"복권 한 장을 샀어요! **{LOTTERY_PRICE:,}엔**은 이미 차감됐어요.\n잠깐만 기다려 주세요. 곧 결과를 알려드릴게요!",
        color=discord.Color.blurple(),
    )
    pending_embed.set_footer(
        text=f"결과는 {LOTTERY_DELAY_SECONDS}초 뒤에 공개돼요", icon_url=user.display_avatar.url,
    )
    await interaction.response.send_message(embed=pending_embed)

    if won:
        change = f"+{LOTTERY_PRIZE - LOTTERY_PRICE:,}엔"
    else:
        change = f"-{LOTTERY_PRICE:,}엔" if LOTTERY_PRICE > 0 else "꽝"
    result_embed = discord.Embed(
        title="🎉 복권 당첨!" if won else "😿 아쉽다, 이번엔 꽝이에요",
        description=(
            f"이번 복권의 당첨 확률은 **{LOTTERY_WIN_CHANCE}%**였어요.\n\n"
            f"복권 구매 비용을 반영한 최종 결과: **{change}**"
        ),
        color=discord.Color.green() if won else discord.Color.red(),
    )
    result_embed.set_footer(text=f"지금 잔액 · {balance:,}엔", icon_url=user.display_avatar.url)

    await asyncio.sleep(max(0, LOTTERY_DELAY_SECONDS))
    try:
        await interaction.edit_original_response(embed=result_embed)
    except discord.HTTPException as exc:
        print(f"복권 결과 표시 실패 ({user.id}): {exc!r}")


def roll_scratch_prize() -> int:
    """SCRATCH_PRIZES의 확률대로 당첨금을 뽑아요. 꽝이면 0을 반환합니다."""
    roll = random.random() * 100
    accumulated = 0.0
    for amount, chance, _label in SCRATCH_PRIZES:
        accumulated += chance
        if roll < accumulated:
            return amount
    return 0


def build_scratch_board(prize: int) -> list[int]:
    """긁었을 때 보일 칸 구성을 만들어요.

    당첨이면 당첨 금액이 정확히 3칸, 나머지 3칸은 3개가 모두 같지 않은 다른 금액이에요.
    꽝이면 같은 금액이 3칸 이상 나오지 않아요.
    """
    amounts = [amount for amount, _chance, _label in SCRATCH_PRIZES]
    if prize:
        others = [amount for amount in amounts if amount != prize]
        while True:
            rest = [random.choice(others) for _ in range(SCRATCH_CELL_COUNT - 3)]
            if len(set(rest)) > 1:
                break
        board = [prize] * 3 + rest
    else:
        while True:
            board = [random.choice(amounts) for _ in range(SCRATCH_CELL_COUNT)]
            if max(board.count(amount) for amount in set(board)) <= 2:
                break
    random.shuffle(board)
    return board


def scratch_intro_embed(user: discord.abc.User) -> discord.Embed:
    lines = [
        f"💰 **{discord.utils.escape_markdown(user.display_name)}님, 즉석복권 한 장이에요! (-{SCRATCH_PRICE:,}엔)**",
        "",
        "🎯 **당첨되는 방법**",
        "**같은 금액이 3개 나오면 당첨이에요!**",
        "",
        "📊 **금액별 당첨 확률**",
    ]
    for _amount, chance, label in SCRATCH_PRIZES:
        lines.append(f"• **{label}** ({chance:g}%)")
    return discord.Embed(
        title="즉석복권",
        description="\n".join(lines),
        color=discord.Color.orange(),
    )


def scratch_result_embed(user: discord.abc.User, prize: int, balance: int) -> discord.Embed:
    if prize:
        title = "당첨 성공"
        headline = f"**와, 같은 금액이 세 칸이나 나왔어요!** 당첨금은 **{prize:,}엔**이에요!"
        change = f"+{prize - SCRATCH_PRICE:,}엔"
        color = discord.Color.green()
    else:
        title = "😿 아쉽게도 이번엔 꽝이에요"
        headline = "같은 금액 세 칸을 맞추지 못했어요. 다음 복권은 행운이 따르길 바라요!"
        change = f"-{SCRATCH_PRICE:,}엔"
        color = discord.Color.red()
    embed = discord.Embed(
        title=title,
        description=f"{headline}\n```\n🎯 결과 · {change}\n```",
        color=color,
    )
    embed.set_footer(text=f"지금 잔액 · {balance:,}엔", icon_url=user.display_avatar.url)
    return embed


class ScratchLotteryView(discord.ui.View):
    """즉석복권 긁기 화면.

    첫 칸을 긁는 순간 복권값을 차감하고 결과를 정해 바로 정산해요.
    그래서 중간에 시간이 지나거나 봇이 재시작돼도 엔이 사라지거나 당첨금이 빠지지 않아요.
    """

    def __init__(self, user: discord.Member, guild_id: int) -> None:
        super().__init__(timeout=SCRATCH_VIEW_TIMEOUT)
        self.user = user
        self.guild_id = guild_id
        self.board: list[int] = []
        self.prize = 0
        self.revealed = [False] * SCRATCH_CELL_COUNT
        self.started = False
        self.finished = False
        self.message: discord.Message | None = None
        self.lock = asyncio.Lock()
        self.cell_buttons: list[discord.ui.Button] = []

        for index in range(SCRATCH_CELL_COUNT):
            button = discord.ui.Button(
                emoji=SCRATCH_CELL_EMOJI,
                style=discord.ButtonStyle.primary,
                row=index // 3,
            )

            async def callback(interaction: discord.Interaction, cell: int = index) -> None:
                await self.scratch(interaction, [cell])

            button.callback = callback
            self.add_item(button)
            self.cell_buttons.append(button)

        self.all_button = discord.ui.Button(
            label="한 번에 모두 긁기", style=discord.ButtonStyle.success, row=(SCRATCH_CELL_COUNT - 1) // 3 + 1,
        )

        async def scratch_all(interaction: discord.Interaction) -> None:
            await self.scratch(interaction, list(range(SCRATCH_CELL_COUNT)))

        self.all_button.callback = scratch_all
        self.add_item(self.all_button)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user.id:
            await interaction.response.send_message(
                "이 복권은 처음 연 분만 긁을 수 있어요!", ephemeral=True
            )
            return False
        return True

    async def _start(self, interaction: discord.Interaction) -> bool:
        """첫 칸을 긁을 때 복권값을 차감하고 결과를 정해요. 진행할 수 있으면 True."""
        if self.started:
            return True
        if not await try_spend_coins(self.guild_id, self.user.id, SCRATCH_PRICE):
            balance = await get_coins(self.guild_id, self.user.id)
            self.finished = True
            self.stop()
            await interaction.response.edit_message(
                embed=make_embed(
                    "❌ 엔이 부족해요",
                    f"즉석복권은 **{SCRATCH_PRICE:,}엔**인데 현재 엔은 **{balance:,}엔**이에요.\n"
                    "이번 복권은 취소했어요. 엔은 차감하지 않았으니 안심하세요!",
                    discord.Color.red(),
                ),
                view=None,
            )
            return False
        self.prize = roll_scratch_prize()
        self.board = build_scratch_board(self.prize)
        if self.prize:
            await add_coins(self.guild_id, self.user.id, self.prize)
        self.started = True
        return True

    def _reveal(self, index: int) -> None:
        self.revealed[index] = True
        button = self.cell_buttons[index]
        button.emoji = None
        button.label = SCRATCH_LABELS[self.board[index]]
        button.style = discord.ButtonStyle.secondary
        button.disabled = True

    def _finalize_buttons(self) -> None:
        """모든 칸을 보여 주고 모두 긁기 버튼을 없애요. 당첨된 칸은 초록색으로 표시해요."""
        for index in range(SCRATCH_CELL_COUNT):
            if not self.revealed[index]:
                self._reveal(index)
            if self.prize and self.board[index] == self.prize:
                self.cell_buttons[index].style = discord.ButtonStyle.success
        if self.all_button in self.children:
            self.remove_item(self.all_button)
        self.finished = True

    async def scratch(self, interaction: discord.Interaction, indexes: list[int]) -> None:
        async with self.lock:
            if self.finished:
                await interaction.response.send_message("이 복권은 이미 다 긁었어요. 새 복권으로 다시 도전해 주세요!", ephemeral=True)
                return
            if not await self._start(interaction):
                return
            for index in indexes:
                if not self.revealed[index]:
                    self._reveal(index)

            if all(self.revealed):
                self._finalize_buttons()
                balance = await get_coins(self.guild_id, self.user.id)
                self.stop()
                await interaction.response.edit_message(
                    embed=scratch_result_embed(self.user, self.prize, balance), view=self,
                )
            else:
                await interaction.response.edit_message(view=self)

    async def on_timeout(self) -> None:
        if self.message is None:
            return
        async with self.lock:
            if self.finished:
                return
            try:
                if not self.started:
                    for item in self.children:
                        if isinstance(item, discord.ui.Button):
                            item.disabled = True
                    self.finished = True
                    await self.message.edit(
                        embed=make_embed(
                            "⌛ 시간이 지났어요",
                            "시간이 지나 복권을 닫았어요. 아직 긁기 전이라 엔은 차감하지 않았어요!",
                            discord.Color.light_grey(),
                        ),
                        view=self,
                    )
                    return
                # 이미 값을 냈으면 남은 칸을 모두 열어 결과를 보여 줘요.
                self._finalize_buttons()
                balance = await get_coins(self.guild_id, self.user.id)
                await self.message.edit(
                    embed=scratch_result_embed(self.user, self.prize, balance), view=self,
                )
            except discord.HTTPException:
                pass


@bot.tree.command(name="즉석복권", description=f"즉석복권을 긁어요. 같은 금액 3개가 나오면 당첨! (1장 {SCRATCH_PRICE:,}엔)")
@app_commands.guild_only()
async def slash_scratch_lottery(interaction: discord.Interaction) -> None:
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message("이 기능은 서버 안에서만 쓸 수 있어요. 서버 채널에서 다시 이용해 주세요!", ephemeral=True)
        return
    balance = await get_coins(interaction.guild.id, interaction.user.id)
    if balance < SCRATCH_PRICE:
        await interaction.response.send_message(
            f"엔이 부족해요. 즉석복권은 **{SCRATCH_PRICE:,}엔**인데 현재 엔은 **{balance:,}엔**이에요.",
            ephemeral=True,
        )
        return
    view = ScratchLotteryView(interaction.user, interaction.guild.id)
    await interaction.response.send_message(embed=scratch_intro_embed(interaction.user), view=view)
    try:
        view.message = await interaction.original_response()
    except discord.HTTPException:
        pass


# ============================================================
# 주식 시스템
# ============================================================
# 시세는 서버와 상관없이 봇 전체가 같고, 보유 주식과 엔은 서버별로 따로 저장돼요.
STOCK_UPDATE_SECONDS = 10 * 60     # 시세가 바뀌는 주기(초)
STOCK_HISTORY_KEEP = 48            # 종목마다 저장해 둘 시세 기록 개수 (10분 간격 → 8시간)
STOCK_SPARK_POINTS = 12            # 목록에 표시할 미니 그래프 길이
STOCK_MIN_PRICE = 100              # 주가가 이 값 밑으로 내려가지 않아요.
STOCK_MAX_TICK_MOVE = 0.15         # 한 번에 오르내릴 수 있는 최대 폭 (±15%)
STOCK_JUMP_CHANCE = 0.03           # 갱신마다 급등/급락이 터질 확률
STOCK_REVERSION = 0.03             # 기준가에서 멀어졌을 때 되돌아오려는 힘
STOCK_MAX_TRADE_SHARES = 1_000_000

# (종목코드, 이름, 이모지, 기준가(엔), 변동성(%))
STOCKS: list[tuple[str, str, str, int, float]] = [
    ("USG", "우사기전자", "🐰", 85_000, 3.0),
    ("RMN", "라멘제국", "🍜", 30_000, 3.5),
    ("CRT", "당근식품", "🥕", 12_000, 4.0),
    ("PPC", "똥클린", "💩", 5_000, 6.0),
    ("PLG", "뚫어뻥건설", "🪠", 45_000, 2.5),
    ("WED", "제초바이오", "🌿", 22_000, 4.0),
    ("HNT", "토벌게임즈", "⚔️", 60_000, 5.0),
    ("MON", "달빛에너지", "🌙", 120_000, 3.0),
    ("STR", "별빛로보틱스", "🤖", 150_000, 5.5),
    ("YEN", "엔화은행", "🏦", 200_000, 1.5),
]
STOCK_INFO = {symbol: (name, emoji, base, vol) for symbol, name, emoji, base, vol in STOCKS}
STOCK_CHOICES = [
    app_commands.Choice(name=f"{emoji} {name} ({symbol})", value=symbol)
    for symbol, name, emoji, _base, _vol in STOCKS
]
STOCK_LOCK = asyncio.Lock()
SPARK_CHARS = "▁▂▃▄▅▆▇█"


def stock_slot_time(timestamp: float) -> float:
    """시세 갱신 시각(10분 단위 정각)으로 맞춰요."""
    return float(int(timestamp // STOCK_UPDATE_SECONDS) * STOCK_UPDATE_SECONDS)


async def init_stock_tables() -> None:
    assert DB is not None
    await DB.execute(
        """
        CREATE TABLE IF NOT EXISTS stock_prices (
            symbol TEXT PRIMARY KEY,
            price INTEGER NOT NULL,
            prev_price INTEGER NOT NULL,
            updated_at REAL NOT NULL
        )
        """
    )
    await DB.execute(
        """
        CREATE TABLE IF NOT EXISTS stock_history (
            symbol TEXT NOT NULL,
            ts REAL NOT NULL,
            price INTEGER NOT NULL,
            PRIMARY KEY (symbol, ts)
        )
        """
    )
    await DB.execute(
        """
        CREATE TABLE IF NOT EXISTS stock_holdings (
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            symbol TEXT NOT NULL,
            shares INTEGER NOT NULL,
            total_cost INTEGER NOT NULL,
            PRIMARY KEY (guild_id, user_id, symbol)
        )
        """
    )
    slot = stock_slot_time(time.time())
    for symbol, _name, _emoji, base, _vol in STOCKS:
        await DB.execute(
            "INSERT OR IGNORE INTO stock_prices (symbol, price, prev_price, updated_at) VALUES (?, ?, ?, ?)",
            (symbol, base, base, slot),
        )
        await DB.execute(
            "INSERT OR IGNORE INTO stock_history (symbol, ts, price) VALUES (?, ?, ?)",
            (symbol, slot, base),
        )
    await DB.commit()


def next_stock_price(price: int, base: int, volatility_percent: float) -> int:
    """한 번 갱신된 뒤의 주가를 계산해요.

    평소엔 변동성만큼 흔들리고, 가끔 급등/급락이 터져요.
    기준가에서 너무 멀어지면 아주 약하게 되돌아와서 0원이나 천문학적인 값으로 가지 않아요.
    """
    volatility = volatility_percent / 100
    shock = random.gauss(0, volatility)
    if random.random() < STOCK_JUMP_CHANCE:
        shock += random.choice((-1, 1)) * random.uniform(volatility * 2, volatility * 4)
    reversion = (math.log(base) - math.log(max(price, 1))) * STOCK_REVERSION
    change = max(-STOCK_MAX_TICK_MOVE, min(STOCK_MAX_TICK_MOVE, shock + reversion))
    new_price = price * math.exp(change)
    tick = 100 if new_price >= 100_000 else 10 if new_price >= 10_000 else 1
    return max(STOCK_MIN_PRICE, int(round(new_price / tick)) * tick)


async def update_stock_prices(slot_time: float) -> None:
    assert DB is not None
    async with STOCK_LOCK:
        async with DB.execute("SELECT symbol, price FROM stock_prices") as cursor:
            rows = await cursor.fetchall()
        for row in rows:
            info = STOCK_INFO.get(str(row["symbol"]))
            if info is None:
                continue
            _name, _emoji, base, vol = info
            old_price = int(row["price"])
            new_price = next_stock_price(old_price, base, vol)
            await DB.execute(
                "UPDATE stock_prices SET prev_price=?, price=?, updated_at=? WHERE symbol=?",
                (old_price, new_price, slot_time, row["symbol"]),
            )
            await DB.execute(
                "INSERT OR REPLACE INTO stock_history (symbol, ts, price) VALUES (?, ?, ?)",
                (row["symbol"], slot_time, new_price),
            )
        await DB.execute(
            "DELETE FROM stock_history WHERE ts < ?",
            (slot_time - STOCK_UPDATE_SECONDS * STOCK_HISTORY_KEEP,),
        )
        await DB.commit()


async def stock_last_update() -> float:
    assert DB is not None
    async with DB.execute("SELECT MAX(updated_at) AS last FROM stock_prices") as cursor:
        row = await cursor.fetchone()
    return float(row["last"] or 0) if row else 0.0


async def stock_price_worker() -> None:
    """10분마다(정각 기준) 모든 종목의 시세를 바꿔요. 봇이 꺼져 있던 동안엔 한 번만 반영해요."""
    await bot.wait_until_ready()
    while not bot.is_closed():
        try:
            if DB is not None:
                now = time.time()
                current_slot = stock_slot_time(now)
                if stock_slot_time(await stock_last_update()) < current_slot:
                    await update_stock_prices(current_slot)
        except Exception as exc:
            print(f"주식 시세 갱신 실패: {exc!r}")
        now = time.time()
        next_slot = stock_slot_time(now) + STOCK_UPDATE_SECONDS
        await asyncio.sleep(max(1.0, next_slot - now + 1))


async def get_stock_prices() -> dict[str, tuple[int, int]]:
    """종목코드 → (현재가, 직전가)"""
    assert DB is not None
    async with DB.execute("SELECT symbol, price, prev_price FROM stock_prices") as cursor:
        rows = await cursor.fetchall()
    return {str(row["symbol"]): (int(row["price"]), int(row["prev_price"])) for row in rows}


async def get_stock_history() -> dict[str, list[int]]:
    assert DB is not None
    async with DB.execute("SELECT symbol, price FROM stock_history ORDER BY ts ASC") as cursor:
        rows = await cursor.fetchall()
    history: dict[str, list[int]] = {}
    for row in rows:
        history.setdefault(str(row["symbol"]), []).append(int(row["price"]))
    return history


async def get_next_stock_update() -> int:
    return int(stock_slot_time(await stock_last_update()) + STOCK_UPDATE_SECONDS)


def stock_sparkline(values: list[int]) -> str:
    values = values[-STOCK_SPARK_POINTS:]
    if not values:
        return ""
    low, high = min(values), max(values)
    if high == low:
        return SPARK_CHARS[3] * len(values)
    steps = len(SPARK_CHARS) - 1
    return "".join(SPARK_CHARS[round((value - low) / (high - low) * steps)] for value in values)


def stock_change_text(price: int, prev_price: int) -> str:
    diff = price - prev_price
    percent = diff / prev_price * 100 if prev_price else 0.0
    if diff > 0:
        return f"🔺 {diff:,} (+{percent:.2f}%)"
    if diff < 0:
        return f"🔻 {abs(diff):,} (-{abs(percent):.2f}%)"
    return "➖ 0 (0.00%)"


def profit_text(profit: int, cost: int) -> str:
    percent = profit / cost * 100 if cost else 0.0
    icon = "🔺" if profit > 0 else "🔻" if profit < 0 else "➖"
    return f"{icon} {profit:+,}엔 ({percent:+.2f}%)"


async def get_stock_holdings(guild_id: int, user_id: int) -> list[aiosqlite.Row]:
    assert DB is not None
    async with DB.execute(
        "SELECT symbol, shares, total_cost FROM stock_holdings "
        "WHERE guild_id=? AND user_id=? AND shares>0",
        (guild_id, user_id),
    ) as cursor:
        return list(await cursor.fetchall())


stock_group = app_commands.Group(name="주식", description="주식을 사고팔고 내 보유 현황을 확인해요.", guild_only=True)


@stock_group.command(name="리스트", description="현재 거래할 수 있는 종목과 시세를 살펴봐요.")
async def slash_stock_list(interaction: discord.Interaction) -> None:
    prices = await get_stock_prices()
    history = await get_stock_history()
    next_update = await get_next_stock_update()
    embed = discord.Embed(
        title="📈 주식 시장",
        description=(
            f"시세는 **{STOCK_UPDATE_SECONDS // 60}분**마다 바뀌어요.\n"
            f"다음 갱신 · <t:{next_update}:R>"
        ),
        color=discord.Color.blurple(),
    )
    for symbol, name, emoji, _base, _vol in STOCKS:
        if symbol not in prices:
            continue
        price, prev_price = prices[symbol]
        embed.add_field(
            name=f"{emoji} {name} ({symbol})",
            value=(
                f"**{price:,}엔** · {stock_change_text(price, prev_price)}\n"
                f"`{stock_sparkline(history.get(symbol, []))}`"
            ),
            inline=False,
        )
    embed.set_footer(text="/주식 매수 · /주식 매도 · /주식 내주식")
    await interaction.response.send_message(embed=embed)


@stock_group.command(name="내주식", description="보유한 주식을 확인해요.")
async def slash_my_stocks(interaction: discord.Interaction) -> None:
    assert interaction.guild is not None
    guild_id, user = interaction.guild.id, interaction.user
    holdings = await get_stock_holdings(guild_id, user.id)
    prices = await get_stock_prices()
    balance = await get_coins(guild_id, user.id)
    next_update = await get_next_stock_update()

    if not holdings:
        embed = make_embed(
            "💼 내 주식",
            "아직 보유한 주식이 없어요.\n`/주식 리스트`로 시세를 보고 `/주식 매수`로 사 보세요!\n\n"
            f"💰 보유 엔 **{balance:,}엔**",
            discord.Color.light_grey(),
        )
        await interaction.response.send_message(embed=embed)
        return

    total_value = total_cost = 0
    fields: list[tuple[str, str]] = []
    for row in holdings:
        symbol = str(row["symbol"])
        info = STOCK_INFO.get(symbol)
        if info is None or symbol not in prices:
            continue
        name, emoji, _base, _vol = info
        shares, cost = int(row["shares"]), int(row["total_cost"])
        price = prices[symbol][0]
        value = price * shares
        total_value += value
        total_cost += cost
        fields.append((
            f"{emoji} {name} ({symbol})",
            f"보유 **{shares:,}주** · 평단 {round(cost / shares):,}엔\n"
            f"현재가 {price:,}엔 · 평가금액 **{value:,}엔**\n"
            f"손익 {profit_text(value - cost, cost)}",
        ))

    total_profit = total_value - total_cost
    embed = discord.Embed(
        title="💼 내 주식",
        description=(
            f"📦 현재 주식 평가액 **{total_value:,}엔**\n"
            f"📊 총 손익 **{profit_text(total_profit, total_cost)}**\n"
            f"💰 보유 엔 **{balance:,}엔**\n"
            f"🕒 다음 갱신 · <t:{next_update}:R>"
        ),
        color=discord.Color.green() if total_profit >= 0 else discord.Color.red(),
    )
    embed.set_author(name=user.display_name, icon_url=user.display_avatar.url)
    for name, value in fields:
        embed.add_field(name=name, value=value, inline=False)
    await interaction.response.send_message(embed=embed)


@stock_group.command(name="매수", description="원하는 주식을 정해 매수해요.")
@app_commands.describe(stock="매수할 종목을 선택해 주세요.", shares="매수할 수량을 입력해 주세요.")
@app_commands.rename(stock="종목", shares="수량")
@app_commands.choices(stock=STOCK_CHOICES)
async def slash_stock_buy(
    interaction: discord.Interaction,
    stock: str,
    shares: app_commands.Range[int, 1, STOCK_MAX_TRADE_SHARES],
) -> None:
    assert interaction.guild is not None and DB is not None
    guild_id, user = interaction.guild.id, interaction.user
    info = STOCK_INFO.get(stock)
    if info is None:
        await interaction.response.send_message("알 수 없는 종목이에요.", ephemeral=True)
        return
    name, emoji, _base, _vol = info

    async with STOCK_LOCK:
        prices = await get_stock_prices()
        if stock not in prices:
            await interaction.response.send_message("이 종목은 지금 거래할 수 없어요. 시세가 다시 갱신된 뒤 확인해 주세요!", ephemeral=True)
            return
        price = prices[stock][0]
        total = price * shares
        if not await try_spend_coins(guild_id, user.id, total):
            balance = await get_coins(guild_id, user.id)
            await interaction.response.send_message(
                f"잔액이 부족해요. 필요한 금액은 **{total:,}엔**이고, 현재 가지고 있는 엔은 **{balance:,}엔**이에요.\n"
                f"지금 살 수 있는 최대 수량은 **{balance // price:,}주**예요.",
                ephemeral=True,
            )
            return
        await DB.execute(
            """
            INSERT INTO stock_holdings (guild_id, user_id, symbol, shares, total_cost)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(guild_id, user_id, symbol) DO UPDATE SET
                shares = shares + excluded.shares,
                total_cost = total_cost + excluded.total_cost
            """,
            (guild_id, user.id, stock, shares, total),
        )
        await DB.commit()

    balance = await get_coins(guild_id, user.id)
    holding = next((row for row in await get_stock_holdings(guild_id, user.id) if row["symbol"] == stock), None)
    holding_text = ""
    if holding is not None:
        owned, cost = int(holding["shares"]), int(holding["total_cost"])
        holding_text = f"\n현재 보유 **{owned:,}주** · 평단 **{round(cost / owned):,}엔**"
    embed = discord.Embed(
        title="📈 매수 완료",
        description=(
            f"{emoji} **{name}** `{stock}`\n"
            f"```\n체결가 · {price:,}엔\n수량 · {shares:,}주\n총액 · -{total:,}엔\n```"
            f"{holding_text}"
        ),
        color=discord.Color.green(),
    )
    embed.set_footer(text=f"지금 잔액 · {balance:,}엔", icon_url=user.display_avatar.url)
    await interaction.response.send_message(embed=embed)


@stock_group.command(name="매도", description="보유 중인 주식을 매도해 엔으로 바꿔요.")
@app_commands.describe(
    stock="매도할 종목을 선택해 주세요. 비워 두면 보유 중인 주식을 매도해 엔으로 바꿔요.",
    shares="매도할 수량을 입력해 주세요. 비워 두면 선택한 종목을 전부 팔아요.",
)
@app_commands.rename(stock="종목", shares="수량")
@app_commands.choices(stock=STOCK_CHOICES)
async def slash_stock_sell(
    interaction: discord.Interaction,
    stock: str | None = None,
    shares: app_commands.Range[int, 1, STOCK_MAX_TRADE_SHARES] | None = None,
) -> None:
    assert interaction.guild is not None and DB is not None
    guild_id, user = interaction.guild.id, interaction.user
    if stock is None and shares is not None:
        await interaction.response.send_message(
            "수량을 정하려면 팔 종목도 함께 선택해 주세요.", ephemeral=True
        )
        return

    sold: list[tuple[str, int, int, int, int]] = []  # (종목코드, 수량, 체결가, 정산금, 손익)
    async with STOCK_LOCK:
        holdings = await get_stock_holdings(guild_id, user.id)
        if stock is not None:
            holdings = [row for row in holdings if row["symbol"] == stock]
        if not holdings:
            message = "보유한 주식이 없어요." if stock is None else "그 종목은 보유하고 있지 않아요."
            await interaction.response.send_message(message, ephemeral=True)
            return
        if stock is not None and shares is not None and shares > int(holdings[0]["shares"]):
            await interaction.response.send_message(
                f"팔 수 있는 주식 수량이 부족해요. 지금 보유한 수량은 **{int(holdings[0]['shares']):,}주**예요.",
                ephemeral=True,
            )
            return

        prices = await get_stock_prices()
        for row in holdings:
            symbol = str(row["symbol"])
            if symbol not in prices:
                continue
            owned, cost = int(row["shares"]), int(row["total_cost"])
            quantity = shares if (stock is not None and shares is not None) else owned
            price = prices[symbol][0]
            proceeds = price * quantity
            cost_part = cost if quantity == owned else cost * quantity // owned
            if quantity == owned:
                await DB.execute(
                    "DELETE FROM stock_holdings WHERE guild_id=? AND user_id=? AND symbol=?",
                    (guild_id, user.id, symbol),
                )
            else:
                await DB.execute(
                    "UPDATE stock_holdings SET shares=shares-?, total_cost=total_cost-? "
                    "WHERE guild_id=? AND user_id=? AND symbol=?",
                    (quantity, cost_part, guild_id, user.id, symbol),
                )
            sold.append((symbol, quantity, price, proceeds, proceeds - cost_part))
        await DB.commit()

        total_proceeds = sum(item[3] for item in sold)
        if total_proceeds > 0:
            await add_coins(guild_id, user.id, total_proceeds)

    if not sold:
        await interaction.response.send_message("지금은 거래할 수 있는 보유 종목이 없어요.", ephemeral=True)
        return

    total_profit = sum(item[4] for item in sold)
    total_cost = total_proceeds - total_profit
    balance = await get_coins(guild_id, user.id)
    lines = []
    for symbol, quantity, price, proceeds, profit in sold:
        name, emoji, _base, _vol = STOCK_INFO[symbol]
        lines.append(
            f"{emoji} **{name}** `{symbol}` · {quantity:,}주 × {price:,}엔 = **{proceeds:,}엔**\n"
            f"　손익 {profit_text(profit, proceeds - profit)}"
        )
    embed = discord.Embed(
        title="📉 매도 완료",
        description=(
            "\n".join(lines)
            + f"\n```\n💵 정산 · +{total_proceeds:,}엔\n"
            f"📊 손익 · {total_profit:+,}엔 ({(total_profit / total_cost * 100 if total_cost else 0):+.2f}%)\n```"
        ),
        color=discord.Color.green() if total_profit >= 0 else discord.Color.red(),
    )
    embed.set_footer(text=f"지금 잔액 · {balance:,}엔", icon_url=user.display_avatar.url)
    await interaction.response.send_message(embed=embed)


bot.tree.add_command(stock_group)


async def send_public_ranking(
    interaction: discord.Interaction, table: str, column: str, title: str, limit: int, unit: str,
) -> None:
    if interaction.guild is None:
        await interaction.response.send_message("이 기능은 서버 안에서만 쓸 수 있어요. 서버 채널에서 다시 이용해 주세요!", ephemeral=True)
        return
    rows = await get_ranking_rows(table, column, interaction.guild.id, limit)
    embed = make_embed(title, color=discord.Color.gold())
    if not rows:
        embed.description = "아직 집계된 기록이 없어요."
    else:
        lines = []
        medals = ["🥇", "🥈", "🥉"]
        for rank, row in enumerate(rows, start=1):
            user_id = int(row["user_id"])
            member = interaction.guild.get_member(user_id)
            if member is not None:
                display = member.display_name
            else:
                cached_user = bot.get_user(user_id)
                display = cached_user.name if cached_user is not None else f"사용자 {user_id}"
            medal = medals[rank - 1] if rank <= len(medals) else f"**{rank}위.**"
            lines.append(f"{medal} **{display}** — {int(row['score']):,}{unit}")
        embed.description = "\n".join(lines)
    await interaction.response.send_message(
        embed=embed, ephemeral=False, allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.tree.command(name="봇사용랭킹", description="이 서버에서 봇 명령어를 가장 활발하게 사용한 멤버 TOP 3예요.")
@app_commands.guild_only()
async def slash_bot_usage_ranking(interaction: discord.Interaction) -> None:
    await send_public_ranking(interaction, "bot_usage_stats", "uses", "🤖 봇 사용 랭킹 TOP 3", 3, "회")


@bot.tree.command(name="채팅랭킹", description="이 서버에서 채팅을 가장 많이 남긴 멤버 TOP 5를 확인해요.")
@app_commands.guild_only()
async def slash_chat_ranking(interaction: discord.Interaction) -> None:
    await send_public_ranking(interaction, "chat_stats", "messages", "💬 채팅 랭킹 TOP 5", 5, "개")


@bot.tree.command(name="토벌랭킹", description="토벌 퀴즈에 가장 많이 도전한 멤버 TOP 3예요.")
@app_commands.guild_only()
async def slash_quiz_ranking(interaction: discord.Interaction) -> None:
    await send_public_ranking(interaction, "quiz_stats", "answered", "⚔️ 토벌 랭킹 TOP 3", 3, "문제")


# ============================================================
# 9) 상식 퀴즈 토벌
# ============================================================
# 토벌하기로 하루에 풀 수 있는 최대 문제 수
QUIZ_DAILY_LIMIT = 50

QUIZ_BANK: list[tuple[str, list[str], str]] = [
    ("대한민국의 수도는 어디일까요?", ["서울", "부산", "인천", "대전"], "서울"),
    ("물의 화학식은 무엇일까요?", ["H2O", "CO2", "O2", "NaCl"], "H2O"),
    ("한 주는 며칠일까요?", ["5일", "6일", "7일", "8일"], "7일"),
    ("태양계에서 태양에 가장 가까운 행성은?", ["금성", "수성", "화성", "지구"], "수성"),
    ("대한민국의 국기는 무엇일까요?", ["태극기", "성조기", "일장기", "유니언 잭"], "태극기"),
    ("지구의 자연 위성은 무엇일까요?", ["달", "태양", "화성", "금성"], "달"),
    ("1년은 보통 몇 개월일까요?", ["10개월", "11개월", "12개월", "13개월"], "12개월"),
    ("무지개는 보통 몇 가지 색으로 설명할까요?", ["5가지", "6가지", "7가지", "8가지"], "7가지"),
    ("식물이 광합성을 할 때 주로 흡수하는 기체는?", ["산소", "이산화탄소", "질소", "수소"], "이산화탄소"),
    ("세계에서 가장 넓은 바다는?", ["대서양", "인도양", "태평양", "북극해"], "태평양"),
    ("대한민국의 화폐 단위는?", ["엔", "달러", "원", "유로"], "원"),
    ("얼음이 녹으면 무엇이 될까요?", ["물", "수증기", "소금", "모래"], "물"),
    ("삼각형의 변은 몇 개일까요?", ["2개", "3개", "4개", "5개"], "3개"),
    ("지구가 태양을 한 바퀴 도는 데 걸리는 시간은?", ["하루", "한 달", "약 1년", "약 10년"], "약 1년"),
    ("한글을 창제한 왕은 누구일까요?", ["세종대왕", "정조", "태조", "영조"], "세종대왕"),
    ("대한민국의 광복절은 몇 월 며칠일까요?", ["3월 1일", "6월 6일", "8월 15일", "10월 9일"], "8월 15일"),
    ("곤충의 다리는 몇 개일까요?", ["4개", "6개", "8개", "10개"], "6개"),
    ("사람의 심장은 어디에 있을까요?", ["가슴 부근", "발", "손", "무릎"], "가슴 부근"),
    ("빛의 속도는 소리의 속도보다 어떨까요?", ["느리다", "빠르다", "같다", "상황마다 항상 같다"], "빠르다"),
    ("지구에서 가장 큰 대륙은?", ["아시아", "유럽", "아프리카", "남극"], "아시아"),
    ("피아노의 건반은 보통 어떤 두 색으로 구분될까요?", ["빨강·파랑", "검정·흰색", "초록·노랑", "갈색·분홍"], "검정·흰색"),
    ("벌이 꽃에서 주로 모으는 것은?", ["꿀과 꽃가루", "모래", "나뭇잎", "돌"], "꿀과 꽃가루"),
    ("우리 몸에서 피를 온몸으로 보내는 기관은?", ["폐", "심장", "위", "간"], "심장"),
    ("지구의 대기에서 가장 많은 비율을 차지하는 기체는?", ["산소", "질소", "이산화탄소", "헬륨"], "질소"),
    ("직각은 몇 도일까요?", ["45도", "60도", "90도", "180도"], "90도"),
    ("대한민국의 국경일 중 한글날은 몇 월 며칠일까요?", ["5월 5일", "7월 17일", "10월 9일", "12월 25일"], "10월 9일"),
    ("컴퓨터의 CPU는 주로 어떤 역할을 할까요?", ["연산과 명령 처리", "화면 청소", "소리 녹음만", "전원 공급만"], "연산과 명령 처리"),
    ("물은 표준 대기압에서 몇 도에 끓을까요?", ["0도", "50도", "100도", "150도"], "100도"),
    ("세계에서 가장 높은 산으로 알려진 산은?", ["에베레스트산", "한라산", "후지산", "킬리만자로산"], "에베레스트산"),
    ("우리나라의 삼일절은 무엇을 기념할까요?", ["3·1 운동", "광복", "한글 창제", "개천절"], "3·1 운동"),
    ("포유류의 대표적인 특징은?", ["새끼에게 젖을 먹인다", "항상 알을 낳는다", "아가미로 숨 쉰다", "모두 날 수 있다"], "새끼에게 젖을 먹인다"),
    ("식물의 뿌리가 주로 하는 일은?", ["물과 무기질 흡수", "빛 만들기", "씨앗 날리기", "꽃가루 이동"], "물과 무기질 흡수"),
    ("올림픽 오륜기의 고리는 몇 개일까요?", ["3개", "4개", "5개", "6개"], "5개"),
    ("대한민국에서 가장 큰 섬은?", ["제주도", "거제도", "진도", "울릉도"], "제주도"),
    ("태양은 어떤 천체일까요?", ["행성", "항성", "위성", "혜성"], "항성"),
    ("소금의 대표적인 화학식은?", ["NaCl", "H2O", "CO2", "O2"], "NaCl"),
    ("지구의 표면 중 바다가 차지하는 비율은 대략?", ["약 10%", "약 30%", "약 50%", "약 70%"], "약 70%"),
    ("나침반 바늘이 가리키는 방향은 기본적으로?", ["남북 방향", "동서 방향", "위아래 방향", "항상 서쪽"], "남북 방향"),
    ("사계절 중 일반적으로 가장 더운 계절은?", ["봄", "여름", "가을", "겨울"], "여름"),
    ("1킬로미터는 몇 미터일까요?", ["10m", "100m", "1,000m", "10,000m"], "1,000m"),
    ("빛을 모아 물체를 크게 보이게 하는 도구는?", ["현미경", "온도계", "나침반", "저울"], "현미경"),
    ("우리 몸에서 산소와 이산화탄소 교환이 주로 일어나는 기관은?", ["폐", "위", "콩팥", "피부"], "폐"),
    ("대한민국의 수도권에 포함되지 않는 도시는?", ["서울", "인천", "부산", "경기 지역"], "부산"),
    ("빛의 삼원색은 빨강, 초록과 무엇일까요?", ["파랑", "노랑", "검정", "흰색"], "파랑"),
    ("지구의 자전으로 나타나는 현상은?", ["낮과 밤", "계절의 변화", "달의 모양 변화", "조수 간만만"], "낮과 밤"),
    ("가장 작은 소리의 단위를 측정할 때 쓰는 단위는?", ["데시벨", "미터", "리터", "그램"], "데시벨"),
    ("사람의 몸에서 음식물을 소화하는 데 관여하는 기관은?", ["위", "귀", "눈", "손톱"], "위"),
    ("물체가 물에 뜨는지 가라앉는지에 영향을 주는 중요한 성질은?", ["밀도", "색깔", "소리", "냄새"], "밀도"),
    ("대한민국의 전통 명절 중 음력 1월 1일은?", ["설날", "추석", "단오", "동지"], "설날"),
    ("우리 태양계에서 고리가 특히 뚜렷한 행성은?", ["토성", "수성", "지구", "화성"], "토성"),
    ("5 곱하기 6은 얼마일까요?", ["25", "30", "35", "36"], "30"),
    ("한 시간은 몇 분일까요?", ["30분", "45분", "60분", "90분"], "60분"),
    ("1킬로그램은 몇 그램일까요?", ["10그램", "100그램", "1,000그램", "10,000그램"], "1,000그램"),
    ("일본의 수도는 어디일까요?", ["오사카", "도쿄", "교토", "삿포로"], "도쿄"),
    ("액체가 기체로 변하는 현상은 무엇일까요?", ["응결", "응고", "증발", "융해"], "증발"),
    ("거미의 다리는 몇 개일까요?", ["6개", "8개", "10개", "12개"], "8개"),
    ("태양계에서 가장 큰 행성은 무엇일까요?", ["토성", "목성", "해왕성", "지구"], "목성"),
    ("직사각형의 네 각은 모두 몇 도일까요?", ["45도", "60도", "90도", "120도"], "90도"),
    ("1리터는 몇 밀리리터일까요?", ["10mL", "100mL", "1,000mL", "10,000mL"], "1,000mL"),
    ("푸른 고래는 어떤 동물 무리에 속할까요?", ["어류", "양서류", "포유류", "파충류"], "포유류"),
    ("빛을 내며 밤하늘에서 반짝이는 태양 같은 천체는 무엇일까요?", ["별", "소행성", "위성", "운석"], "별"),
    ("컴퓨터에서 문서나 사진을 장기간 보관하는 장치는?", ["저장 장치", "마이크", "스피커", "웹캠"], "저장 장치"),
    ("대한민국의 수도 서울을 흐르는 대표적인 강은?", ["낙동강", "한강", "금강", "섬진강"], "한강"),
    ("삼각형의 내각의 합은 몇 도일까요?", ["90도", "180도", "270도", "360도"], "180도"),
    ("식물이 햇빛을 이용해 양분을 만드는 과정은?", ["호흡", "광합성", "증발", "발효"], "광합성"),
    ("북극에 사는 대표적인 동물은?", ["북극곰", "펭귄", "코알라", "캥거루"], "북극곰"),
    ("우리 몸에서 소리를 듣는 기관은?", ["눈", "귀", "코", "혀"], "귀"),
    ("컴퓨터에서 화면을 보여주는 장치는?", ["모니터", "마우스", "키보드", "마이크"], "모니터"),
    ("8 곱하기 8은 얼마일까요?", ["56", "64", "72", "88"], "64"),
    ("물의 상태 중 일정한 모양과 부피를 가진 것은?", ["기체", "액체", "고체", "수증기"], "고체"),
    ("사진을 종이 위에 인쇄할 때 사용하는 기기는?", ["프린터", "라우터", "키보드", "스캐너"], "프린터"),
    ("달 표면에 많이 보이는 둥근 움푹한 자국은?", ["크레이터", "빙하", "화산재", "모래언덕"], "크레이터"),
    ("다음 중 날지 못하는 새는?", ["독수리", "참새", "펭귄", "제비"], "펭귄"),
    ("정사각형의 변은 몇 개일까요?", ["3개", "4개", "5개", "6개"], "4개"),
    ("100에서 37을 빼면 얼마일까요?", ["53", "63", "67", "73"], "63"),
    ("잎에서 기체가 드나드는 작은 구멍은?", ["기공", "뿌리털", "꽃받침", "씨방"], "기공"),
    ("우리나라의 전통 악기 중 줄을 뜯어 연주하는 악기는?", ["장구", "가야금", "태평소", "징"], "가야금"),
    ("꿀벌이 꽃 사이를 옮겨 다니며 돕는 식물의 과정은?", ["수분", "발아", "증발", "부식"], "수분"),
    ("달이 스스로 빛나는 것처럼 보이는 까닭은?", ["태양빛을 반사하기 때문", "불을 내기 때문", "전기를 만들기 때문", "별빛을 흡수하기 때문"], "태양빛을 반사하기 때문"),
    ("세계에서 면적이 가장 넓은 나라는 어디일까요?", ["캐나다", "중국", "러시아", "미국"], "러시아"),
    ("프랑스의 수도는 어디일까요?", ["리옹", "파리", "마르세유", "니스"], "파리"),
    ("대한민국의 동쪽에 있는 바다는 무엇일까요?", ["서해", "남해", "동해", "지중해"], "동해"),
    ("물은 표준 대기압에서 몇 도에 얼까요?", ["0도", "10도", "50도", "100도"], "0도"),
    ("붉은 행성이라고 불리는 행성은 무엇일까요?", ["금성", "화성", "목성", "해왕성"], "화성"),
    ("씨앗에서 싹이 트는 과정을 무엇이라고 할까요?", ["수분", "발아", "광합성", "증발"], "발아"),
    ("소리가 전달되지 않는 공간은 어디일까요?", ["물속", "공기 중", "진공", "금속 안"], "진공"),
    ("상온에서 액체 상태인 금속 원소는 무엇일까요?", ["철", "구리", "수은", "알루미늄"], "수은"),
    ("한글의 기본 자음은 몇 개일까요?", ["10개", "14개", "19개", "21개"], "14개"),
    ("한글의 기본 모음은 몇 개일까요?", ["10개", "14개", "19개", "21개"], "10개"),
    ("대한민국의 남쪽에 접한 바다는 무엇일까요?", ["동해", "서해", "남해", "발트해"], "남해"),
    ("세계에서 가장 큰 동물은 무엇일까요?", ["아프리카코끼리", "기린", "대왕고래", "백상아리"], "대왕고래"),
    ("지구의 가장 바깥쪽 단단한 층은 무엇일까요?", ["외핵", "내핵", "맨틀", "지각"], "지각"),
    ("식물의 잎을 초록색으로 보이게 하는 색소는 무엇일까요?", ["멜라닌", "엽록소", "헤모글로빈", "케라틴"], "엽록소"),
    ("빛이 물체에 막혀 뒤쪽에 생기는 어두운 부분은 무엇일까요?", ["무지개", "그림자", "반사광", "번개"], "그림자"),
    ("비와 구름 등 날씨 현상이 주로 일어나는 대기층은?", ["대류권", "성층권", "중간권", "열권"], "대류권"),
    ("계절이 생기는 주된 원인은 무엇일까요?", ["달의 공전", "지구 자전축의 기울기와 공전", "태양의 매일 이동", "바다의 깊이 변화"], "지구 자전축의 기울기와 공전"),
    ("호주의 수도는 어디일까요?", ["시드니", "멜버른", "캔버라", "브리즈번"], "캔버라"),
    ("올림픽은 보통 몇 년마다 개최될까요?", ["2년", "3년", "4년", "5년"], "4년"),
    ("사람 몸에서 가장 큰 기관은 무엇일까요?", ["간", "피부", "심장", "폐"], "피부"),
    ("컴퓨터가 사용하는 0과 1 중심의 수 체계는?", ["십진법", "이진법", "팔진법", "십육진법"], "이진법"),
    ("영어 알파벳은 모두 몇 글자일까요?", ["24개", "25개", "26개", "28개"], "26개"),
    ("산소의 원소 기호는 무엇일까요?", ["S", "O", "N", "C"], "O"),
    ("금의 원소 기호는 무엇일까요?", ["Ag", "Fe", "Au", "Cu"], "Au"),
    ("지구에서 가장 가까운 별은 무엇일까요?", ["시리우스", "태양", "북극성", "베텔게우스"], "태양"),
    ("남극 대륙은 주로 어느 반구에 있을까요?", ["북반구", "남반구", "동반구만", "서반구만"], "남반구"),
    ("성인 인체의 뼈는 일반적으로 몇 개일까요?", ["106개", "206개", "306개", "406개"], "206개"),
    ("현재 살아 있는 육상 동물 중 가장 큰 동물은?", ["기린", "아프리카코끼리", "하마", "코뿔소"], "아프리카코끼리"),
    ("벌집의 방은 흔히 어떤 도형 모양일까요?", ["삼각형", "정사각형", "육각형", "원"], "육각형"),
    ("사각형의 내각의 합은 몇 도일까요?", ["180도", "270도", "360도", "540도"], "360도"),
    # ---- 아래는 새로 추가한 문제들이에요 ----
    ("대한민국에서 가장 높은 산은?", ["지리산", "설악산", "한라산", "북한산"], "한라산"),
    ("조선을 세운 사람은?", ["이성계", "왕건", "김유신", "이순신"], "이성계"),
    ("임진왜란 때 거북선을 이끈 장군은?", ["이순신", "권율", "강감찬", "을지문덕"], "이순신"),
    ("고구려를 세운 사람은?", ["주몽", "온조", "박혁거세", "김수로"], "주몽"),
    ("백제의 마지막 수도였던 곳은?", ["한성", "웅진", "사비", "평양"], "사비"),
    ("신라의 수도였던 도시는 오늘날 어디일까요?", ["경주", "전주", "공주", "부여"], "경주"),
    ("훈민정음이 반포된 해는?", ["1346년", "1446년", "1546년", "1646년"], "1446년"),
    ("대한민국의 나라꽃은?", ["장미", "무궁화", "벚꽃", "국화"], "무궁화"),
    ("우리나라의 전통 옷은?", ["기모노", "한복", "치파오", "아오자이"], "한복"),
    ("김치의 주재료로 가장 흔히 쓰이는 채소는?", ["배추", "감자", "당근", "오이"], "배추"),
    ("태극기 가운데의 둥근 무늬는?", ["태극", "팔괘", "무궁화", "별"], "태극"),
    ("독도는 어느 바다에 있을까요?", ["동해", "서해", "남해", "태평양"], "동해"),
    ("서울에 있는 조선 시대의 궁궐은?", ["경복궁", "불국사", "첨성대", "수원화성"], "경복궁"),
    ("세계에서 가장 오래된 금속활자 인쇄본으로 알려진 우리나라의 책은?", ["직지심체요절", "훈민정음", "동의보감", "삼국유사"], "직지심체요절"),
    ("거북선은 어느 시대의 배일까요?", ["조선", "고려", "신라", "고구려"], "조선"),
    ("측우기가 만들어진 때의 왕은?", ["세종대왕", "정조", "영조", "태종"], "세종대왕"),
    ("동의보감을 쓴 사람은?", ["허준", "정약용", "이황", "이이"], "허준"),
    ("5만 원권 지폐에 그려진 인물은?", ["신사임당", "세종대왕", "이황", "이이"], "신사임당"),
    ("1만 원권 지폐에 그려진 인물은?", ["세종대왕", "이순신", "이황", "이이"], "세종대왕"),
    ("1,000원권 지폐에 그려진 인물은?", ["이황", "이이", "세종대왕", "신사임당"], "이황"),
    ("5,000원권 지폐에 그려진 인물은?", ["이이", "이황", "세종대왕", "정약용"], "이이"),
    ("추석에 먹는 대표적인 음식은?", ["송편", "떡국", "팥죽", "미역국"], "송편"),
    ("설날 아침에 먹는 대표적인 음식은?", ["송편", "떡국", "냉면", "수제비"], "떡국"),
    ("동지에 먹는 대표적인 음식은?", ["팥죽", "송편", "떡국", "식혜"], "팥죽"),
    ("제주도를 대표하는 돌 조각상은?", ["돌하르방", "석굴암", "첨성대", "다보탑"], "돌하르방"),
    ("비빔밥으로 유명한 도시로 흔히 꼽히는 곳은?", ["전주", "부산", "대구", "여수"], "전주"),
    ("대한민국에서 가장 긴 강은?", ["한강", "낙동강", "금강", "영산강"], "낙동강"),
    ("대한민국에서 가장 인구가 많은 도시는?", ["서울", "부산", "인천", "대구"], "서울"),
    ("백두산 꼭대기에 있는 천지는 어떤 곳일까요?", ["화산 호수", "바다", "사막", "폭포"], "화산 호수"),
    ("2002 한일 월드컵에서 대한민국이 거둔 최고 성적은?", ["4강", "8강", "16강", "우승"], "4강"),
    ("프랑스의 수도는?", ["런던", "파리", "로마", "베를린"], "파리"),
    ("영국의 수도는?", ["런던", "더블린", "마드리드", "빈"], "런던"),
    ("이탈리아의 수도는?", ["밀라노", "로마", "베네치아", "피렌체"], "로마"),
    ("미국의 수도는?", ["뉴욕", "로스앤젤레스", "워싱턴 D.C.", "시카고"], "워싱턴 D.C."),
    ("중국의 수도는?", ["상하이", "베이징", "광저우", "홍콩"], "베이징"),
    ("독일의 수도는?", ["뮌헨", "프랑크푸르트", "베를린", "함부르크"], "베를린"),
    ("호주의 수도는?", ["시드니", "멜버른", "캔버라", "브리즈번"], "캔버라"),
    ("캐나다의 수도는?", ["토론토", "오타와", "밴쿠버", "몬트리올"], "오타와"),
    ("에펠탑이 있는 도시는?", ["런던", "파리", "로마", "마드리드"], "파리"),
    ("이집트의 유명한 고대 왕의 무덤 건축물은?", ["피라미드", "콜로세움", "타지마할", "에펠탑"], "피라미드"),
    ("자유의 여신상이 있는 나라는?", ["미국", "영국", "프랑스", "캐나다"], "미국"),
    ("극지방을 빼고 세계에서 가장 넓은 사막은?", ["사하라 사막", "고비 사막", "아타카마 사막", "칼라하리 사막"], "사하라 사막"),
    ("아프리카에서 가장 높은 산은?", ["킬리만자로산", "에베레스트산", "몽블랑", "백두산"], "킬리만자로산"),
    ("지구에서 가장 깊은 바다로 알려진 곳은?", ["마리아나 해구", "동해", "지중해", "카리브해"], "마리아나 해구"),
    ("지구에서 가장 가까운 항성은?", ["시리우스", "태양", "북극성", "알파 센타우리"], "태양"),
    ("태양계의 행성은 모두 몇 개일까요?", ["7개", "8개", "9개", "10개"], "8개"),
    ("붉은색을 띠어 '붉은 행성'이라 불리는 행성은?", ["금성", "화성", "목성", "토성"], "화성"),
    ("달에 처음 발을 디딘 사람은?", ["닐 암스트롱", "유리 가가린", "버즈 올드린", "존 글렌"], "닐 암스트롱"),
    ("세계 최초로 우주에 나간 사람은?", ["유리 가가린", "닐 암스트롱", "앨런 셰퍼드", "존 글렌"], "유리 가가린"),
    ("우리 태양계가 속한 은하의 이름은?", ["우리은하", "안드로메다은하", "대마젤란은하", "삼각형자리은하"], "우리은하"),
    ("ABO식 기본 혈액형이 아닌 것은?", ["A형", "B형", "O형", "C형"], "C형"),
    ("사랑니를 제외한 사람의 영구치는 모두 몇 개일까요?", ["24개", "28개", "32개", "36개"], "28개"),
    ("우리 몸에서 가장 큰 기관은?", ["간", "피부", "폐", "심장"], "피부"),
    ("사람의 뼈 중 가장 긴 뼈는?", ["넓적다리뼈", "정강이뼈", "팔뼈", "갈비뼈"], "넓적다리뼈"),
    ("눈에서 빛이 들어가는 가운데 검은 구멍은?", ["동공", "홍채", "각막", "망막"], "동공"),
    ("피를 걸러 소변을 만드는 기관은?", ["콩팥", "위", "폐", "간"], "콩팥"),
    ("뇌를 보호하는 뼈는?", ["두개골", "갈비뼈", "척추", "골반"], "두개골"),
    ("사람의 정상 체온은 약 몇 도일까요?", ["26도", "36.5도", "41도", "45도"], "36.5도"),
    ("다음 중 포유류가 아닌 동물은?", ["고래", "박쥐", "펭귄", "돌고래"], "펭귄"),
    ("다음 중 곤충이 아닌 것은?", ["나비", "거미", "개미", "잠자리"], "거미"),
    ("올챙이가 자라면 무엇이 될까요?", ["개구리", "도마뱀", "뱀", "물고기"], "개구리"),
    ("애벌레가 번데기를 거쳐 변하는 곤충은?", ["나비", "거미", "지렁이", "달팽이"], "나비"),
    ("세계에서 가장 빠른 육상 동물은?", ["치타", "사자", "말", "호랑이"], "치타"),
    ("목이 가장 긴 동물은?", ["기린", "코끼리", "낙타", "타조"], "기린"),
    ("유칼립투스 잎을 즐겨 먹는 동물은?", ["코알라", "판다", "원숭이", "사슴"], "코알라"),
    ("대나무를 즐겨 먹는 동물은?", ["판다", "코알라", "토끼", "말"], "판다"),
    ("박쥐가 어둠 속에서 길을 찾을 때 쓰는 것은?", ["초음파", "햇빛", "냄새", "자석"], "초음파"),
    ("알을 낳는 포유류는?", ["오리너구리", "고래", "박쥐", "캥거루"], "오리너구리"),
    ("낙타의 혹에 주로 저장되는 것은?", ["지방", "물", "공기", "뼈"], "지방"),
    ("개구리는 어떤 동물 무리일까요?", ["양서류", "파충류", "어류", "조류"], "양서류"),
    ("상어는 어떤 동물 무리일까요?", ["어류", "포유류", "양서류", "조류"], "어류"),
    ("뱀은 어떤 동물 무리일까요?", ["파충류", "양서류", "포유류", "어류"], "파충류"),
    ("문어의 다리는 몇 개일까요?", ["6개", "8개", "10개", "12개"], "8개"),
    ("오징어의 다리는 몇 개일까요?", ["6개", "8개", "10개", "12개"], "10개"),
    ("식물의 씨앗에서 싹이 트는 것을 무엇이라고 할까요?", ["발아", "증발", "응결", "융해"], "발아"),
    ("다음 중 재생 에너지에 해당하는 것은?", ["석탄", "석유", "태양광", "천연가스"], "태양광"),
    ("물이 얼음이 되는 온도는 섭씨 몇 도일까요?", ["-10도", "0도", "10도", "100도"], "0도"),
    ("자석이 끌어당기는 금속은?", ["철", "유리", "나무", "고무"], "철"),
    ("소리가 전달되지 않는 곳은?", ["진공", "물속", "공기 중", "쇠막대"], "진공"),
    ("무지개의 일곱 빛깔 중 빨강 다음 색은?", ["주황", "노랑", "초록", "파랑"], "주황"),
    ("물감의 삼원색(색의 삼원색)이 아닌 것은?", ["시안", "마젠타", "노랑", "초록"], "초록"),
    ("번개와 천둥 중 먼저 보이거나 들리는 것은?", ["번개", "천둥", "동시에 보이고 들린다", "알 수 없다"], "번개"),
    ("지진의 세기를 나타낼 때 흔히 쓰는 말은?", ["규모", "데시벨", "칼로리", "헥타르"], "규모"),
    ("바닷물이 하루에 두 번 차오르고 빠지는 현상은?", ["밀물과 썰물", "해일", "태풍", "파도"], "밀물과 썰물"),
    ("12 곱하기 12는 얼마일까요?", ["124", "132", "144", "154"], "144"),
    ("7 곱하기 8은 얼마일까요?", ["54", "56", "58", "64"], "56"),
    ("100을 4로 나누면 얼마일까요?", ["20", "25", "30", "40"], "25"),
    ("1부터 10까지의 수를 모두 더하면 얼마일까요?", ["45", "50", "55", "60"], "55"),
    ("정육면체의 면은 모두 몇 개일까요?", ["4개", "6개", "8개", "12개"], "6개"),
    ("원주율(π)의 값에 가장 가까운 것은?", ["2.14", "3.14", "4.14", "5.14"], "3.14"),
    ("오각형의 변은 몇 개일까요?", ["4개", "5개", "6개", "7개"], "5개"),
    ("1시간은 몇 초일까요?", ["360초", "600초", "3,600초", "6,000초"], "3,600초"),
    ("다음 중 31일까지 있지 않은 달은?", ["1월", "3월", "4월", "5월"], "4월"),
    ("윤년에 2월은 며칠까지 있을까요?", ["28일", "29일", "30일", "31일"], "29일"),
    ("1/2을 소수로 나타내면?", ["0.2", "0.5", "0.25", "1.5"], "0.5"),
    ("1/4은 몇 퍼센트일까요?", ["4%", "14%", "25%", "40%"], "25%"),
    ("다음 중 짝수는?", ["13", "27", "38", "41"], "38"),
    ("한글의 자음은 쌍자음을 포함해 모두 몇 개일까요?", ["14개", "19개", "24개", "40개"], "19개"),
    ("한글의 모음은 모두 몇 개일까요?", ["10개", "14개", "21개", "24개"], "21개"),
    ("'크다'의 반대말은?", ["작다", "높다", "길다", "많다"], "작다"),
    ("'밝다'의 반대말은?", ["어둡다", "따뜻하다", "차갑다", "무겁다"], "어둡다"),
    ("올림픽은 몇 년마다 열릴까요?", ["2년", "3년", "4년", "5년"], "4년"),
    ("축구에서 한 팀이 경기장에서 뛰는 선수는 골키퍼를 포함해 몇 명일까요?", ["9명", "10명", "11명", "12명"], "11명"),
    ("야구에서 한 이닝에 아웃이 몇 개가 되면 공격과 수비가 바뀔까요?", ["2개", "3개", "4개", "5개"], "3개"),
    ("농구 골대의 높이는 약 몇 미터일까요?", ["2.05m", "3.05m", "4.05m", "5.05m"], "3.05m"),
    ("배구에서 한 팀이 코트에서 뛰는 선수는 몇 명일까요?", ["5명", "6명", "7명", "9명"], "6명"),
    ("인터넷 주소의 'www'는 무엇의 약자일까요?", ["World Wide Web", "Wide Web World", "Web World Wide", "World Web Wide"], "World Wide Web"),
    ("1바이트는 몇 비트일까요?", ["4비트", "8비트", "16비트", "32비트"], "8비트"),
    ("컴퓨터에서 글자를 입력하는 장치는?", ["키보드", "모니터", "스피커", "프린터"], "키보드"),
    ("컴퓨터에서 지운 파일이 임시로 모이는 곳은?", ["휴지통", "바탕화면", "작업 표시줄", "시작 메뉴"], "휴지통"),
    ("피아노의 건반은 보통 몇 개일까요?", ["66개", "76개", "88개", "98개"], "88개"),
    ("기타의 줄은 보통 몇 줄일까요?", ["4줄", "5줄", "6줄", "8줄"], "6줄"),
    ("바이올린을 연주할 때 줄을 문지르는 도구는?", ["활", "채", "막대", "북채"], "활"),
    ("모나리자를 그린 화가는?", ["레오나르도 다 빈치", "피카소", "고흐", "미켈란젤로"], "레오나르도 다 빈치"),
    ("'별이 빛나는 밤'을 그린 화가는?", ["고흐", "모네", "피카소", "달리"], "고흐"),
    ("커피의 원료가 되는 것은?", ["원두", "카카오", "찻잎", "보리"], "원두"),
    ("초콜릿의 원료가 되는 열매는?", ["카카오", "커피", "코코넛", "아몬드"], "카카오"),
    ("피자의 본고장으로 알려진 나라는?", ["이탈리아", "프랑스", "독일", "스페인"], "이탈리아"),
    ("스시(초밥)는 어느 나라의 대표 음식일까요?", ["일본", "중국", "태국", "베트남"], "일본"),
    ("타코는 어느 나라의 대표 음식일까요?", ["멕시코", "브라질", "인도", "터키"], "멕시코"),
    ("화재가 났을 때 신고하는 전화번호는?", ["112", "119", "114", "120"], "119"),
    ("경찰에 신고하는 전화번호는?", ["112", "119", "114", "131"], "112"),
]


async def reserve_quiz_question(guild_id: int, user_id: int) -> tuple[tuple[str, list[str], str] | None, str]:
    """사용자별 하루 50문제 제한을 적용하고, 서버에서 아직 출제하지 않은 문제를 예약합니다."""
    assert DB is not None
    today = datetime.now(KST).date().isoformat()

    async with QUIZ_LOCK:
        await DB.execute(
            "INSERT OR IGNORE INTO quiz_daily_limits (guild_id, user_id, usage_date, attempts) VALUES (?, ?, ?, 0)",
            (guild_id, user_id, today),
        )
        async with DB.execute(
            "SELECT attempts FROM quiz_daily_limits WHERE guild_id=? AND user_id=? AND usage_date=?",
            (guild_id, user_id, today),
        ) as cursor:
            row = await cursor.fetchone()
        attempts = int(row["attempts"]) if row else 0
        if attempts >= QUIZ_DAILY_LIMIT:
            return None, "daily_limit"

        async with DB.execute(
            "SELECT question FROM quiz_seen_questions WHERE guild_id=? AND user_id=?",
            (guild_id, user_id),
        ) as cursor:
            seen_rows = await cursor.fetchall()
        seen_questions = {str(item["question"]) for item in seen_rows}
        candidates = [item for item in QUIZ_BANK if item[0] not in seen_questions]
        if not candidates:
            return None, "exhausted"

        selected_question = random.choice(candidates)
        await DB.execute(
            "INSERT INTO quiz_seen_questions (guild_id, user_id, question, used_at) VALUES (?, ?, ?, ?)",
            (guild_id, user_id, selected_question[0], datetime.now(KST).isoformat()),
        )
        await DB.execute(
            "UPDATE quiz_daily_limits SET attempts=attempts+1 WHERE guild_id=? AND user_id=? AND usage_date=?",
            (guild_id, user_id, today),
        )
        await DB.commit()
        return selected_question, "ok"


class QuizView(discord.ui.View):
    def __init__(self, player_id: int, guild_id: int, question: tuple[str, list[str], str]) -> None:
        super().__init__(timeout=300)
        self.player_id = player_id
        self.guild_id = guild_id
        self.question: tuple[str, list[str], str] | None = None
        self.message: discord.Message | None = None
        self.answered = False
        self.load_question(question)

    def load_question(self, question_data: tuple[str, list[str], str]) -> None:
        self.clear_items()
        self.answered = False
        question, options, answer = question_data
        shuffled = list(options)
        random.shuffle(shuffled)
        self.question = (question, shuffled, answer)
        for index, option in enumerate(shuffled):
            button = discord.ui.Button(label=option, style=discord.ButtonStyle.primary, row=index // 2)

            async def answer_callback(interaction: discord.Interaction, selected: str = option) -> None:
                await self.handle_answer(interaction, selected)

            button.callback = answer_callback
            self.add_item(button)

    def make_embed(self, note: str = "") -> discord.Embed:
        assert self.question is not None
        question, options, answer = self.question
        description = f"{question}\n\n정답을 선택하면 **500엔**을 받을 수 있어요. (하루 최대 {QUIZ_DAILY_LIMIT}문제)"
        if note:
            description += f"\n\n{note}"
        return make_embed("⚔️ 토벌 상식 퀴즈", description, discord.Color.blurple())

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.player_id:
            await interaction.response.send_message("이 퀴즈는 처음 시작한 분만 답을 고를 수 있어요!", ephemeral=True)
            return False
        return True

    async def handle_answer(self, interaction: discord.Interaction, selected: str) -> None:
        assert self.question is not None and interaction.guild is not None
        if self.answered:
            await interaction.response.send_message("답은 이미 골랐어요! 다음 문제 버튼을 눌러 계속 진행해 주세요.", ephemeral=True)
            return
        self.answered = True
        _, _, answer = self.question
        await increment_stat("quiz_stats", "answered", interaction.guild.id, interaction.user.id)
        self.clear_items()
        if selected == answer:
            reward = await award_coins(interaction.guild.id, interaction.user.id, 500)
            row = await ensure_user(interaction.guild.id, interaction.user.id)
            bonus_note = " (2배 적용)" if reward > 500 else ""
            note = f"✅ 정답이에요! 잘했어요. **{reward:,}엔**을 받았어요.{bonus_note}\n현재 엔: **{int(row['coins']):,}엔**"
        else:
            note = f"❌ 아쉽네요! 정답은 **{answer}**였어요.\n다음 문제에 도전해 보세요."

        next_button = discord.ui.Button(label="다음 문제", style=discord.ButtonStyle.success)

        async def next_callback(next_interaction: discord.Interaction) -> None:
            next_question, status = await reserve_quiz_question(self.guild_id, self.player_id)
            if next_question is None:
                if status == "daily_limit":
                    message = f"오늘 풀 수 있는 {QUIZ_DAILY_LIMIT}문제를 모두 풀었어요! 내일 새로운 문제로 다시 만나요."
                else:
                    message = "오늘 풀 수 있는 문제를 모두 풀었어요. 새 문제가 준비되면 다시 도전해 주세요!"
                await next_interaction.response.edit_message(
                    embed=make_embed("⚔️ 오늘의 토벌 종료", message, discord.Color.blurple()),
                    view=None,
                )
                self.stop()
                return
            self.load_question(next_question)
            await next_interaction.response.edit_message(embed=self.make_embed(), view=self)

        next_button.callback = next_callback
        self.add_item(next_button)
        await interaction.response.edit_message(embed=self.make_embed(note), view=self)

    async def on_timeout(self) -> None:
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


@bot.tree.command(name="토벌하기", description=f"퀴즈 정답을 맞히면 500엔을 드려요. 하루에 최대 {QUIZ_DAILY_LIMIT}문제까지 풀 수 있어요.")
@app_commands.guild_only()
async def slash_quiz(interaction: discord.Interaction) -> None:
    assert interaction.guild is not None
    question, status = await reserve_quiz_question(interaction.guild.id, interaction.user.id)
    if question is None:
        if status == "daily_limit":
            await interaction.response.send_message(f"오늘 풀 수 있는 {QUIZ_DAILY_LIMIT}문제를 모두 풀었어요! 내일 새로운 문제로 다시 만나요.", ephemeral=True)
        else:
            await interaction.response.send_message("오늘 풀 수 있는 문제를 모두 풀었어요. 새 문제가 준비되면 다시 도전해 주세요!", ephemeral=True)
        return

    view = QuizView(interaction.user.id, interaction.guild.id, question)
    await interaction.response.send_message(embed=view.make_embed(), view=view, ephemeral=True)
    try:
        view.message = await interaction.original_response()
    except discord.HTTPException:
        pass


# ============================================================
# 9-3) 정보 확인: !정보, /정보 유저
# ============================================================
async def build_member_info_embed(member: discord.Member) -> discord.Embed:
    """/내정보와 같은 모양의 정보 화면을 만들어요."""
    row = await ensure_user(member.guild.id, member.id)
    level = int(row["level"])
    exp = int(row["exp"])
    need = required_exp(level)
    roles = [role.mention for role in member.roles if role != member.guild.default_role]
    role_text = " ".join(roles) if roles else "보유 역할 없음"

    embed = make_embed(f"{member.display_name}님의 정보", color=discord.Color.blurple())
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.add_field(name="🪙 보유 엔", value=f"{int(row['coins']):,}", inline=True)
    embed.add_field(name="✨ 보유 EXP", value=f"{exp:,} / {need:,}", inline=True)
    embed.add_field(name="🏅 레벨", value=f"Lv. {level}", inline=True)
    embed.add_field(name="📈 다음 레벨까지", value=f"{max(0, need - exp):,} EXP", inline=True)
    embed.add_field(name="📅 누적 출석", value=f"{int(row['total_attendance']):,}회", inline=True)
    embed.add_field(name="🔥 연속 출석", value=f"{int(row['streak']):,}회", inline=True)
    embed.add_field(name="역할", value=role_text[:1024], inline=False)
    embed.set_footer(text=f"경고 누적: {int(row['warnings'])}회")
    return embed


@bot.command(name="정보")
@commands.guild_only()
async def prefix_my_info(ctx: commands.Context) -> None:
    """!정보: /내정보와 똑같은 정보 화면을 보여줘요."""
    if not isinstance(ctx.author, discord.Member):
        return
    embed = await build_member_info_embed(ctx.author)
    await ctx.reply(embed=embed, mention_author=False, allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="정보", description="다른 멤버가 모은 엔과 EXP, 레벨, 출석 기록을 살펴봐요.")
@app_commands.describe(user="정보를 확인할 멤버")
@app_commands.rename(user="유저")
@app_commands.guild_only()
async def slash_user_info(interaction: discord.Interaction, user: discord.Member) -> None:
    if interaction.guild is None:
        await interaction.response.send_message("이 기능은 서버 안에서만 쓸 수 있어요. 서버 채널에서 다시 이용해 주세요!", ephemeral=True)
        return
    if user.bot:
        await interaction.response.send_message("봇의 정보는 확인할 수 없어요.", ephemeral=True)
        return
    embed = await build_member_info_embed(user)
    await interaction.response.send_message(
        embed=embed, ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
    )


# ============================================================
# 9-4) 도움말: !도움말
# ============================================================
@bot.command(name="도움말")
@commands.guild_only()
async def prefix_help(ctx: commands.Context) -> None:
    """!도움말: 가장 기본적인 명령어를 간단히 소개해요."""
    embed = make_embed("📖 우사기 도움말", "가장 기본적인 명령어예요!", discord.Color.blurple())
    embed.add_field(
        name="📅 출석체크",
        value="`/출석체크` 또는 `!우나` — 12시간마다 출석하고 엔과 EXP를 받아요.",
        inline=False,
    )
    embed.add_field(
        name="🌿 제초하기",
        value=f"`/제초하기` 또는 `!제초` — 30분마다 **{WORK_MIN_COINS:,}~{WORK_MAX_COINS:,}엔**을 벌어요.",
        inline=False,
    )
    embed.add_field(
        name="⚔️ 토벌하기",
        value=f"`/토벌하기` — 퀴즈를 맞히면 500엔! 하루 최대 {QUIZ_DAILY_LIMIT}문제까지 풀 수 있어요.",
        inline=False,
    )
    embed.add_field(
        name="🪙 내 정보",
        value="`/내정보` 또는 `!정보` — 내 엔·EXP·레벨을 확인해요.\n`/정보 유저` — 다른 멤버의 정보를 확인해요.",
        inline=False,
    )
    embed.add_field(name="🛒 상점 · 송금", value="`/상점` — 엔으로 역할이나 EXP를 사요.\n`/송금하기` — 내 엔을 다른 멤버에게 송금해요.", inline=False)
    embed.add_field(
        name="🎰 엔 내기",
        value=f"`/도박` `/올인` `/가위바위보` `/홀짝` `/참참참` — 엔을 걸고 게임을 즐겨요! (최소 {MIN_BET:,}엔)",
        inline=False,
    )
    embed.add_field(name="🏆 랭킹", value="`/봇사용랭킹` `/채팅랭킹` `/토벌랭킹`", inline=False)
    await ctx.reply(embed=embed, mention_author=False, allowed_mentions=discord.AllowedMentions.none())


# ============================================================
# 레벨 닉네임: 역할이 바뀌면 [ 역할 ] 표시도 함께 갱신
# ============================================================
@bot.listen("on_member_update")
async def refresh_level_nickname_on_role_change(before: discord.Member, after: discord.Member) -> None:
    if after.bot or before.roles == after.roles:
        return
    # 이미 레벨 닉네임(Lv. N | 이름)을 쓰고 있는 멤버만 갱신해요.
    if not re.match(r"^Lv\.\s*\d+\s*\|\s*", after.display_name):
        return
    row = await ensure_user(after.guild.id, after.id)
    level = int(row["level"])
    if build_level_nickname(after, level) != after.display_name:
        await update_level_nickname(after, level, "역할 변경에 따른 닉네임 갱신")


@bot.event
async def on_message(message: discord.Message) -> None:
    if message.author.bot or message.guild is None:
        return
    if not isinstance(message.author, discord.Member):
        return

    settings = await get_guild_settings(message.guild.id)
    content = message.content or ""
    is_prefix_command = content.startswith("!")
    is_allowed_attendance_command = bool(re.fullmatch(r"!우나\s*", content))

    # 욕설 필터는 채널 규칙이나 명령어 처리보다 먼저 적용합니다.
    # 별표로 바꾼 메시지를 다시 보내지 않고 원문을 즉시 삭제합니다.
    bad_words = await get_automod_bad_words(message.guild.id)
    if contains_automod_word(content, bad_words):
        deleted = False
        try:
            await message.delete()
            deleted = True
        except (discord.Forbidden, discord.HTTPException) as exc:
            print(f"욕설 포함 메시지 삭제 실패: {exc!r}")

        if deleted:
            await send_deleted_message_log(
                message, content, "욕설 사용: 서버에 등록된 필터 단어가 포함됨"
            )
        await issue_automatic_warning(
            message.guild, message.author, "profanity",
            "욕설 사용: 설정된 필터 단어가 포함된 메시지를 전송함",
        )
        return

    # 출첵 채널은 !우나만 허용합니다. 일반 채팅과 다른 접두사 명령은 삭제하고 경고합니다.
    attendance_channel_id = settings.get("attendance_channel_id")
    if attendance_channel_id and message.channel.id == int(attendance_channel_id):
        if not is_allowed_attendance_command:
            deleted = False
            try:
                await message.delete()
                deleted = True
            except (discord.Forbidden, discord.HTTPException) as exc:
                print(f"출첵 채널 위반 메시지 삭제 실패: {exc!r}")
            if deleted:
                await send_deleted_message_log(
                    message, content, "명령어채널 규칙 위반: 출첵 전용 채널에서 허용되지 않은 메시지"
                )
            await issue_automatic_warning(
                message.guild, message.author, "attendance_channel",
                "명령어채널 규칙 위반: 출첵 전용 채널에서 허용되지 않은 메시지를 전송함",
            )
            return

    # 등록된 모든 일반 채널에서는 접두사 명령어를 삭제하고 자동 경고합니다.
    # 일반 채팅은 허용합니다.
    general_channel_ids = {
        int(value) for value in settings.get("general_channel_ids", [])
    }
    if message.channel.id in general_channel_ids and is_prefix_command:
        deleted = False
        try:
            await message.delete()
            deleted = True
        except (discord.Forbidden, discord.HTTPException) as exc:
            print(f"일반 채널 명령어 삭제 실패: {exc!r}")
        if deleted:
            await send_deleted_message_log(
                message, content, "일반채널 규칙 위반: 일반 채널에서 접두사 명령어 사용"
            )
        await issue_automatic_warning(
            message.guild, message.author, "general_channel",
            "일반채널 규칙 위반: 명령어 사용",
        )
        return

    # 채팅 랭킹에는 일반 채팅만 집계하고, 접두사 명령어(!...)는 제외합니다.
    if not is_prefix_command:
        await increment_stat("chat_stats", "messages", message.guild.id, message.author.id)
        # /exp설정으로 정한 채팅 한 번당 EXP를 지급합니다. (0이면 지급하지 않아요)
        chat_exp = int(settings.get("chat_exp_amount") or 0)
        if chat_exp > 0:
            try:
                await award_exp(message.author, chat_exp + role_exp_bonus(message.author))
            except Exception as exc:
                print(f"채팅 EXP 지급 실패 (user={message.author.id}): {exc!r}")
    else:
        # 제한 채널 이외에서는 원래 접두사 명령어 동작을 그대로 유지합니다.
        await bot.process_commands(message)
        return

    # 같은 메시지를 3분 안에 5회 보내면 한 번 자동 경고합니다.
    if repeated_message_reached(message):
        await issue_automatic_warning(
            message.guild, message.author, "repeat_message",
            f"도배: 같은 메시지를 {REPEAT_MESSAGE_THRESHOLD}회 이상 반복해서 전송함",
        )

    await bot.process_commands(message)

# ============================================================
# 11) 실행
# ============================================================
async def main() -> None:
    if not DISCORD_TOKEN:
        raise RuntimeError(
            "봇 토큰이 입력되지 않았습니다. main_fixed.py와 같은 폴더의 .env 파일에 "
            "DISCORD_TOKEN=새로_발급받은_봇_토큰 형식으로 입력해 주세요."
        )

    try:
        async with bot:
            await bot.start(DISCORD_TOKEN)
    finally:
        if DB is not None:
            try:
                await DB.execute("PRAGMA wal_checkpoint(FULL)")
            except Exception as exc:
                print(f"봇 DB 체크포인트 실패: {exc!r}")
            await DB.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("봇을 종료합니다.")
