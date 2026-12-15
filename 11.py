from __future__ import annotations

import asyncio
import heapq
import json
import math
import os
import random
import re
import shutil
import time
from datetime import datetime, timedelta, timezone
from itertools import islice
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import aiohttp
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
# STDICT_API_KEY=표준국어대사전_OpenAPI_인증키  (끝말잇기에서 이상한 단어를 막으려면 넣어 주세요. 무료 발급)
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
                "이 버튼은 방금 인증 명령어를 실행한 분만 사용할 수 있어요.",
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
                "봇 계정은 인증할 수 없어요.", ephemeral=True
            )
            return

        settings = await get_guild_settings(interaction.guild.id)
        role_id = settings.get("default_role_id")
        if not role_id:
            await interaction.response.send_message(
                "아직 인증 역할이 정해지지 않았어요. 서버 관리자에게 알려 주세요.",
                ephemeral=True,
            )
            return

        role = interaction.guild.get_role(int(role_id))
        if role is None:
            await interaction.response.send_message(
                "인증 역할을 찾을 수 없어요. 관리자에게 역할 설정을 다시 확인해 달라고 해 주세요.",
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
                "역할을 바꾸지 못했어요. 봇의 역할 관리 권한과 역할 순서를 확인해 주세요.",
                ephemeral=True,
            )
            return
        except discord.HTTPException as exc:
            print(f"인증 역할 변경 실패: {exc!r}")
            await interaction.response.send_message(
                "인증을 마무리하지 못했어요. 잠시 후 다시 한 번 눌러 주세요.",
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
            behavior = "general_channel"
            block_message = "이 채널에서는 명령어를 사용할 수 없어요. 일반 채팅 채널을 이용해 주세요."
        elif settings.get("attendance_channel_id") and channel_id == int(settings["attendance_channel_id"]):
            if command_name == "출석체크":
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
        await interaction.response.send_message("서버에서만 사용할 수 있는 기능이에요.", ephemeral=True)
        return

    ticket_info = TICKET_TYPES.get(ticket_key)
    if ticket_info is None:
        await interaction.response.send_message("올바르지 않은 티켓 종류예요.", ephemeral=True)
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
            f"티켓 관리자 역할이 아직 설정되지 않았어요. 먼저 `/티켓관리자역할`에서 담당 역할을 지정해 주세요.",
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
        await interaction.followup.send("티켓 채널을 만들지 못했어요. 잠시 후 다시 시도해 주세요.", ephemeral=True)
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
            await interaction.response.send_message("이 버튼은 티켓 채널 안에서만 사용할 수 있어요.", ephemeral=True)
            return

        support_role = await get_ticket_admin_role(interaction.guild)
        if support_role is None:
            await interaction.response.send_message(
                "티켓 관리자 역할이 아직 설정되지 않았어요.",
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
            await interaction.response.send_message("운영진 호출 기록을 확인할 수 없어요. 잠시 후 다시 시도해 주세요.", ephemeral=True)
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
            await interaction.response.send_message("이 버튼은 티켓 채널 안에서만 사용할 수 있어요.", ephemeral=True)
            return

        # 확인 응답을 먼저 보내고 티켓 채널 자체를 삭제합니다.
        await interaction.response.send_message("🔒 티켓을 닫고 채널을 삭제할게요.", ephemeral=True)
        try:
            await channel.delete(reason=f"티켓 닫기 버튼 사용: {interaction.user} ({interaction.user.id})")
        except discord.Forbidden:
            try:
                await interaction.followup.send("채널을 삭제할 권한이 없어요.", ephemeral=True)
            except discord.HTTPException:
                pass
        except discord.HTTPException as exc:
            print(f"티켓 채널 삭제 실패: {exc!r}")
            try:
                await interaction.followup.send("채널을 삭제하지 못했어요. 잠시 후 다시 시도해 주세요.", ephemeral=True)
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
            await interaction.response.send_message("서버에서만 사용할 수 있는 기능이에요.", ephemeral=True)
            return

        name = str(self.room_name.value).strip()
        raw_limit = str(self.user_limit.value).strip()
        if not name:
            await interaction.response.send_message("새 통화방 이름을 입력해 주세요.", ephemeral=True)
            return
        if not raw_limit.isdigit():
            await interaction.response.send_message("인원수는 0부터 99 사이의 숫자로 입력해 주세요.", ephemeral=True)
            return
        limit = int(raw_limit)
        if limit < 0 or limit > 99:
            await interaction.response.send_message("인원수는 0~99명 사이에서 설정할 수 있어요.", ephemeral=True)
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
                "통화방 카테고리가 설정되지 않았어요. `/통화방생성카테고리`로 먼저 설정해 주세요.",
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
            await interaction.followup.send("통화방 카테고리를 찾을 수 없어요. `/통화방생성카테고리`로 카테고리를 설정해 주세요.", ephemeral=True)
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
            await interaction.followup.send("통화방을 만들 수 없어요. 봇에 채널 관리 권한이 있는지 확인해 주세요.", ephemeral=True)
            return
        except discord.HTTPException as exc:
            print(f"통화방 생성 실패: {exc!r}")
            await interaction.followup.send("통화방을 만들지 못했어요. 잠시 후 다시 시도해 주세요.", ephemeral=True)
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
            await interaction.response.send_message("서버에서만 사용할 수 있는 기능이에요.", ephemeral=True)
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
        await ctx.reply("이 명령어는 서버에서만 사용할 수 있어요.", mention_author=False)
    elif isinstance(error, commands.CommandNotFound):
        return
    else:
        print(f"Prefix command error: {repr(error)}")
        await ctx.reply("명령어를 실행하다가 문제가 생겼어요. 잠시 후 다시 시도해 주세요.", mention_author=False)


@bot.tree.error
async def on_app_command_error(
    interaction: discord.Interaction,
    error: app_commands.AppCommandError,
) -> None:
    if isinstance(error, app_commands.MissingPermissions):
        message = "관리자만 사용할 수 있는 명령어예요."
    elif isinstance(error, app_commands.NoPrivateMessage):
        message = "이 명령어는 서버에서만 사용할 수 있어요."
    elif isinstance(error, app_commands.CheckFailure):
        message = "`/관리자역할`로 지정된 역할이 있거나 서버 관리자라면 사용할 수 있어요."
    else:
        print(f"Slash command error: {repr(error)}")
        message = "명령어를 실행하다가 문제가 생겼어요. 잠시 후 다시 시도해 주세요."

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
                "엔이나 EXP를 보상으로 설정했다면 지급할 수량을 입력해 주세요.", ephemeral=True,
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
            return None, f"아직 출석 시간이 아니에요. **{format_duration(remaining)}** 뒤에 다시 출석할 수 있어요."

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
        return None, f"아직 출석 시간이 아니에요. **{format_duration(remaining)}** 뒤에 다시 출석할 수 있어요."
    attendance_exp_reward, _ = await award_exp(member, ATTENDANCE_EXP)
    milestone_rewards = await process_attendance_milestone_rewards(member, total, new_streak)

    date_text = f"{today_kst.month}월 {today_kst.day}일 {WEEKDAYS_KO[today_kst.weekday()]}"
    embed = make_embed("✅ 출석 체크", color=discord.Color.green())
    embed.description = (
        f"✅ **{date_text}** 출석했어요!\n"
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


@bot.tree.command(name="출석체크", description="오늘 출석하고 엔과 EXP를 받아 가세요! 12시간마다 한 번씩 출석할 수 있어요.")
async def slash_attendance(interaction: discord.Interaction) -> None:
    if not isinstance(interaction.user, discord.Member) or interaction.guild is None:
        await interaction.response.send_message("서버에서만 사용할 수 있는 기능이에요.", ephemeral=True)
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
        await ctx.send("서버에서만 사용할 수 있는 기능이에요.")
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
        await interaction.response.send_message("서버에서만 이용할 수 있어요.", ephemeral=True)
        return

    member = interaction.user

    if not await try_spend_coins(interaction.guild.id, member.id, price):
        await interaction.response.send_message(
            f"엔이 조금 부족해요. **{price:,}엔**이 필요해요.",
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
        await interaction.response.send_message("서버에서만 이용할 수 있어요.", ephemeral=True)
        return

    guild_id, user_id = interaction.guild.id, interaction.user.id

    remaining = await exp_boost_remaining(guild_id, user_id)
    if remaining > 0:
        await interaction.response.send_message(
            embed=make_embed(
                "✨ EXP 2배 적용 중",
                f"EXP 2배 효과가 이미 적용 중이에요!\n남은 시간: **{format_duration(remaining)}**\n엔은 차감되지 않았어요.",
                discord.Color.gold(),
            ),
            ephemeral=True,
        )
        return

    if not await try_spend_coins(guild_id, user_id, EXP_BOOST_PRICE):
        row = await ensure_user(guild_id, user_id)
        await interaction.response.send_message(
            f"EXP 2배 가격은 **{EXP_BOOST_PRICE:,}엔**이에요. 현재 엔: **{int(row['coins']):,}엔**",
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
        await interaction.response.send_message("서버에서만 이용할 수 있어요.", ephemeral=True)
        return

    assert DB is not None
    async with DB.execute(
        "SELECT price FROM role_shop_items WHERE guild_id=? AND role_id=?",
        (interaction.guild.id, role_id),
    ) as cursor:
        item = await cursor.fetchone()
    if item is None:
        await interaction.response.send_message(
            "이 역할은 더 이상 판매하지 않아요. 역할 상점을 새로 열어 확인해 주세요.",
            ephemeral=True,
        )
        return

    member = interaction.user
    role = interaction.guild.get_role(role_id)
    if role is None or role.is_default() or role.managed:
        await interaction.response.send_message(
            "서버에서 이 역할을 찾을 수 없어 구매할 수 없어요.",
            ephemeral=True,
        )
        return

    bot_member = interaction.guild.get_member(bot.user.id) if bot.user else None
    if bot_member is None or role >= bot_member.top_role:
        await interaction.response.send_message(
            "봇보다 높은 역할은 지급할 수 없어요. 운영자에게 봇과 역할의 순서를 확인해 달라고 해 주세요.",
            ephemeral=True,
        )
        return

    if role in member.roles:
        await interaction.response.send_message("이미 가지고 있는 역할이에요.", ephemeral=True)
        return

    price = int(item["price"])
    if not await try_spend_coins(interaction.guild.id, member.id, price):
        await interaction.response.send_message(
            f"엔이 조금 부족해요. **{price:,}엔**이 필요해요.",
            ephemeral=True,
        )
        return

    try:
        await member.add_roles(role, reason="역할 상점 구매")
    except (discord.Forbidden, discord.HTTPException):
        # 역할 지급에 실패하면 엔을 돌려줍니다.
        await add_coins(interaction.guild.id, member.id, price)
        await interaction.response.send_message(
            "역할을 지급하지 못해 엔을 돌려 드렸어요. 봇 권한이나 역할 순서를 확인해 주세요.",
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
            await interaction.response.send_message("서버에서만 이용할 수 있어요.", ephemeral=True)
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
            await interaction.response.send_message("서버에서만 이용할 수 있어요.", ephemeral=True)
            return
        configured_items = await get_role_shop_items(interaction.guild.id)
        visible_items: list[tuple[int, int, str]] = []
        for role_id, price, _ in configured_items:
            role = interaction.guild.get_role(role_id)
            if role is not None and not role.is_default() and not role.managed:
                visible_items.append((role_id, price, role.name))
        if not visible_items:
            await interaction.response.send_message(
                "지금은 판매 중인 역할이 없어요.",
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


@bot.tree.command(name="상점", description="모아 둔 엔으로 역할이나 EXP를 살 수 있어요.")
@app_commands.guild_only()
async def slash_shop(interaction: discord.Interaction) -> None:
    embed = make_embed("🛒 우사기 마켓", "어떤 상점을 둘러볼까요?\n\n🍜 로우 상점에서 라멘을 먹으면 15분 동안 받는 엔이 2배가 돼요.")
    await interaction.response.send_message(embed=embed, view=ShopRootView(), ephemeral=True)


@bot.tree.command(name="역할상점설정", description="역할 상점에 새 역할을 등록해요. 이미 등록된 역할이라면 가격만 변경돼요.")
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
            "@everyone 역할이나 연동/관리 역할은 상점에 등록할 수 없어요.",
            ephemeral=True,
        )
        return
    bot_member = interaction.guild.get_member(bot.user.id) if bot.user else None
    if bot_member is None or role >= bot_member.top_role:
        await interaction.response.send_message(
            "봇의 최고 역할보다 아래에 있는 역할만 등록할 수 있어요.",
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
            "역할 상점에는 최대 24개까지 등록할 수 있어요.",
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


@bot.tree.command(name="역할상점삭제", description="역할 상점에서 판매를 중단할 역할을 제거해요.")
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


@bot.tree.command(name="역할상점목록", description="현재 역할 상점에 등록된 역할과 가격을 확인해요.")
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
        return "처벌을 적용하다가 문제가 생겼어요. 잠시 후 다시 시도해 주세요."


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


@bot.tree.command(name="관리자역할", description="이 역할을 가진 멤버에게 봇 관리 권한을 부여해요.")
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


@bot.tree.command(name="통화방생성카테고리", description="새 통화방을 어느 카테고리에 만들지 정해요.")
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


@bot.tree.command(name="출첵채널설정", description="출석체크 전용 채널을 지정해요. 이 채널에서는 !우나와 /출석체크만 허용해요.")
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


@bot.tree.command(name="일반채널설정", description="명령어 사용을 금지할 일반 채널을 추가해요. 여러 채널을 등록할 수 있어요.")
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


@bot.tree.command(name="욕설설정", description="지정한 단어가 포함된 메시지를 즉시 삭제하고 경고해요.")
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
        await interaction.response.send_message("단어는 1~50자로 입력해 주세요.", ephemeral=True)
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


@bot.tree.command(name="욕설목록", description="이 서버에 등록된 자동 필터 단어 목록을 확인해요.")
@app_commands.check(is_config_admin)
@app_commands.guild_only()
async def slash_list_automod_bad_words(interaction: discord.Interaction) -> None:
    """서버에 등록된 욕설 필터 단어를 관리자에게만 비공개로 보여 줍니다."""
    assert interaction.guild is not None
    words = await get_automod_bad_words(interaction.guild.id)
    if not words:
        await interaction.response.send_message(
            "현재 등록된 욕설 필터 단어가 없어요. `/욕설설정`으로 추가할 수 있어요.",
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


@bot.tree.command(name="욕설삭제", description="이 서버의 자동 필터 목록에서 단어를 삭제해요.")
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
            "삭제할 단어를 1~50자로 입력해 주세요.",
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


@bot.tree.command(name="자동경고설정", description="자동 감지 행동마다 부여할 경고 횟수를 지정해요.")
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


@bot.tree.command(name="채팅로그", description="자동 모더레이션으로 삭제된 메시지 로그를 보낼 채널을 지정해요.")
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


@bot.tree.command(name="경고로그채널", description="새 경고가 부여될 때 기록을 남길 채널을 지정해요.")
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


@bot.tree.command(name="퇴장로그설정", description="멤버가 서버를 나갔을 때 퇴장 로그를 보낼 채널을 정해요.")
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


@bot.tree.command(name="초대인원", description="선택한 멤버가 초대한 인원 수를 확인해요.")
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
    embed.set_footer(text="봇이 초대 기록을 수집하기 시작한 이후부터 집계돼요.")
    await interaction.response.send_message(
        embed=embed, allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.tree.command(name="기본역할지정", description="인증을 완료한 멤버에게 자동으로 지급할 역할을 정해요.")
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
            "서버에서만 사용할 수 있는 기능이에요.", ephemeral=True
        )
        return

    settings = await get_guild_settings(interaction.guild.id)
    configured_channel_id = settings.get("verification_channel_id")
    if not configured_channel_id:
        await interaction.response.send_message(
            "인증 채널이 아직 정해지지 않았어요. 서버 관리자에게 알려 주세요.",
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
            "봇 계정은 인증할 수 없어요.", ephemeral=True
        )
        return

    role_id = settings.get("default_role_id")
    if not role_id:
        await interaction.response.send_message(
            "아직 인증 역할이 정해지지 않았어요. 서버 관리자에게 알려 주세요.",
            ephemeral=True,
        )
        return

    role = interaction.guild.get_role(int(role_id))
    if role is None:
        await interaction.response.send_message(
            "인증 역할을 찾을 수 없어요. 관리자에게 역할 설정을 다시 확인해 달라고 해 주세요.",
            ephemeral=True,
        )
        return

    if role in interaction.user.roles:
        await interaction.response.send_message(
            "이미 인증된 상태예요!", ephemeral=True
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

@bot.tree.command(name="레벨업채널설정", description="레벨이 올랐을 때 축하 메시지를 보낼 채널을 정해요.")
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


@bot.tree.command(name="경고부여", description="멤버에게 경고를 부여하고, 사유와 기록을 남겨요.")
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
        await interaction.response.send_message("경고 사유는 1~500자로 입력해 주세요.", ephemeral=True)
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


@bot.tree.command(name="처벌설정", description="경고가 누적되면 어떤 처벌을 적용할지 정해요.")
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
                "DM 경고를 선택했다면 시간과 단위는 비워 두면 돼요.",
                ephemeral=True,
            )
            return
        action = {"type": "dm"}
    elif normalized in {"타임아웃", "timeout"}:
        if duration_value is None or duration_unit is None:
            await interaction.response.send_message(
                "타임아웃을 선택했다면 시간과 단위를 모두 입력해 주세요. 예: 10분, 2시간, 1일",
                ephemeral=True,
            )
            return
        unit_seconds = {"minutes": 60, "hours": 60 * 60, "days": 24 * 60 * 60}
        multiplier = unit_seconds.get(duration_unit)
        if multiplier is None:
            await interaction.response.send_message(
                "시간 단위는 분·시간·일 중에서 선택해 주세요.",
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
                "밴을 선택했다면 시간과 단위는 입력하지 않아도 돼요.",
                ephemeral=True,
            )
            return
        action = {"type": "ban"}
    else:
        await interaction.response.send_message(
            "처벌에는 **DM**, **타임아웃**, **밴** 중 하나를 입력해 주세요.\n"
            "타임아웃을 선택했다면 시간과 단위도 입력해야 해요.",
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
            "이 명령어는 서버에서만 사용할 수 있어요.",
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
            "차단 목록을 불러오지 못했어요. 잠시 후 다시 시도해 주세요.",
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
            "차단을 해제하는 중 문제가 생겼어요. 잠시 후 다시 시도해 주세요.",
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
            "이 명령어는 서버에서만 사용할 수 있어요.",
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
            "차단 목록을 불러오지 못했어요. 잠시 후 다시 시도해 주세요.",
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
            "타임아웃을 풀지 못했어요. 봇에게 '멤버 타임아웃' 권한이 있는지, 봇의 역할이 대상보다 높은지 확인해 주세요.",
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
        await interaction.response.send_message("서버에서만 사용할 수 있는 기능이에요.", ephemeral=True)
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


@bot.tree.command(name="송금하기", description="다른 멤버에게 엔을 보내요.")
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
            "서버 안에서만 사용할 수 있는 기능이에요.", ephemeral=True
        )
        return

    sender = interaction.user
    if user.id == sender.id:
        await interaction.response.send_message(
            "자기 자신에게는 엔을 보낼 수 없어요.", ephemeral=True
        )
        return
    if user.bot:
        await interaction.response.send_message(
            "봇 계정에는 엔을 보낼 수 없어요.", ephemeral=True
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
            f"엔이 부족해요. 현재 보유 엔은 **{int(sender_row['coins']):,}엔**이에요.",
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
    embed.set_footer(text="아래 버튼을 눌러 이벤트에 참여해 보세요!")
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
            await interaction.response.send_message("이미 끝난 이벤트예요.", ephemeral=True)
            return
        if time.time() >= float(event["ends_at"]):
            await interaction.response.send_message("아쉽지만 참여 시간이 끝났어요. 다음 이벤트에서 만나요!", ephemeral=True)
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
            await interaction.response.send_message("이미 참여했어요! 결과가 나올 때까지 조금만 기다려 주세요.", ephemeral=True)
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
        await interaction.followup.send("🎉 이벤트에 참여했어요! 행운을 빌어요 🍀", ephemeral=True)

    @discord.ui.button(label="참여취소", style=discord.ButtonStyle.danger, emoji="❌")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        assert DB is not None
        event = await self.get_event()
        if event is None or not int(event["active"]):
            await interaction.response.send_message("이미 끝난 이벤트예요.", ephemeral=True)
            return
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("서버에서만 쓸 수 있는 기능이에요.", ephemeral=True)
            return
        async with DB.execute(
            "DELETE FROM event_participants WHERE event_id=? AND user_id=?",
            (self.event_id, interaction.user.id),
        ) as cursor:
            removed = cursor.rowcount == 1
        if not removed:
            await interaction.response.send_message("아직 이 이벤트에 참여하지 않았어요.", ephemeral=True)
            return
        await DB.commit()
        fee = int(event["entry_fee"])
        fee_type = str(event["entry_fee_type"] or "coins")
        if fee > 0:
            await refund_event_currency(interaction.guild.id, interaction.user, fee, fee_type)
        embed = await build_event_embed(self.event_id)
        await interaction.response.edit_message(embed=embed, view=self)
        await interaction.followup.send(
            "참여를 취소했어요." + (" 참가비는 돌려 드렸어요." if fee > 0 else ""),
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


@bot.tree.command(name="이벤트개최", description="보상과 참가비를 정해 멤버들과 이벤트를 진행해요.")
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


@bot.tree.command(name="이벤트종료", description="진행 중인 이벤트를 지금 바로 마감하고 당첨자를 뽑아요.")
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
        await interaction.response.send_message("지금 진행 중인 이벤트가 없어요.", ephemeral=True)
        return

    target = None
    if event is not None:
        target = next((row for row in events if int(row["event_id"]) == event), None)
        if target is None:
            await interaction.response.send_message(
                "진행 중인 이벤트 중에서 찾지 못했어요. 목록에서 다시 골라 주세요.",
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
@bot.tree.command(name="티켓패널", description="멤버들이 신고나 문의를 남길 수 있도록 티켓 패널을 올려요.")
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
        await interaction.response.send_message("티켓 패널을 올릴 텍스트 채널을 지정해 주세요.", ephemeral=True)
        return

    embed = discord.Embed(
        title="🎫 도움이 필요하신가요?",
        description="**티켓 만들기**를 누른 다음, 신고·문의·버그 제보 중 필요한 항목을 선택해 주세요.",
        color=discord.Color.blurple(),
    )
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        await target.send(embed=embed, view=TicketPanelView())
    except discord.Forbidden:
        await interaction.followup.send("봇이 해당 채널에 메시지를 보낼 수 없어요. 채널 권한을 확인해 주세요.", ephemeral=True)
        return
    except discord.HTTPException as exc:
        print(f"티켓 패널 전송 실패: {exc!r}")
        await interaction.followup.send("티켓 패널을 올리지 못했어요. 봇의 채널 권한을 확인해 주세요.", ephemeral=True)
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
        await interaction.response.send_message("안내 문구는 1~1800자 사이로 입력해 주세요.", ephemeral=True)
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
        await interaction.followup.send("메시지를 지울 권한이 없어요. 봇 권한을 확인해 주세요.", ephemeral=True)
        return
    except discord.HTTPException as exc:
        print(f"청소 실패: {exc!r}")
        await interaction.followup.send("메시지를 지우는 중 오류가 발생했어요.", ephemeral=True)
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


@bot.tree.command(name="제초하기", description="30분마다 제초하고 엔을 벌어 보세요!")
@app_commands.guild_only()
async def slash_work(interaction: discord.Interaction) -> None:
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message("서버에서만 사용할 수 있는 기능이에요.", ephemeral=True)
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
            f"🎉 **승리!** 걸었던 **{bet:,}엔**이 두 배가 되어 돌아왔어요.\n"
            f"**+{bet:,}엔**"
        )
        color = discord.Color.green()
    elif outcome == "draw":
        text = f"🤝 **무승부!** 걸었던 **{bet:,}엔**을 그대로 돌려받았어요."
        color = discord.Color.light_grey()
    else:
        text = f"💸 **패배...** 걸었던 **{bet:,}엔**을 잃었어요.\n**-{bet:,}엔**"
        color = discord.Color.red()
    return f"{text}\n\n현재 엔: **{balance:,}엔**", color


async def reject_if_cannot_bet(interaction: discord.Interaction, bet: int) -> bool:
    """서버 밖이거나 엔이 부족하면 안내하고 True를 반환합니다. (게임을 시작하면 안 되는 경우)"""
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message("서버에서만 사용할 수 있는 기능이에요.", ephemeral=True)
        return True
    if bet < MIN_BET:
        await interaction.response.send_message(
            f"베팅액은 최소 **{MIN_BET:,}엔**부터 걸 수 있어요.", ephemeral=True,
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
                "이 게임은 명령어를 사용한 분만 할 수 있어요.", ephemeral=True
            )
            return False
        return True

    async def begin_round(self, interaction: discord.Interaction) -> bool:
        """버튼을 누른 순간 걸었던 엔을 차감해요. 진행할 수 있으면 True를 반환합니다."""
        if self.finished:
            await interaction.response.send_message("이미 끝난 게임이에요.", ephemeral=True)
            return False
        # 버튼을 연타해도 한 번만 진행되도록, 아래 await보다 먼저 표시해 둡니다.
        self.finished = True
        if not await try_spend_coins(self.guild_id, self.player_id, self.bet):
            balance = await get_coins(self.guild_id, self.player_id)
            self.stop()
            await interaction.response.edit_message(
                embed=make_embed(
                    "❌ 엔이 부족해요",
                    f"걸려는 금액은 **{self.bet:,}엔**인데 현재 엔은 **{balance:,}엔**이에요.\n"
                    "게임을 취소했어요. 엔은 차감되지 않았어요.",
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
        title="도박 성공" if won else "도박 실패",
        description=f"🎰 승리 확률 · {win_chance}%\n```\n🎯 결과 · {change}엔\n```",
        color=discord.Color.green() if won else discord.Color.red(),
    )
    embed.set_footer(text=f"잔액 · {balance:,}엔", icon_url=user.display_avatar.url)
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
            f"엔이 부족해요. 걸려는 금액은 **{amount:,}엔**인데 현재 엔은 **{balance:,}엔**이에요.",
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
        description=f"**{amount:,}엔**을 걸었어요.\n결과를 확인하는 중이에요...",
        color=discord.Color.blurple(),
    )
    pending_embed.set_footer(
        text=f"{delay}초 뒤에 결과가 나와요", icon_url=interaction.user.display_avatar.url,
    )
    await interaction.response.send_message(embed=pending_embed)
    await asyncio.sleep(delay)
    try:
        await interaction.edit_original_response(embed=result_embed)
    except discord.HTTPException as exc:
        print(f"도박 결과 표시 실패 ({user_id}): {exc!r}")


@bot.tree.command(name="도박", description="엔을 걸고 도박을 해요. 확률은 매번 달라지고, 이기면 두 배, 지면 걸었던 엔을 잃어요.")
@app_commands.describe(amount=f"베팅액을 입력해 주세요. (최소 {MIN_BET:,}엔)")
@app_commands.rename(amount="베팅액")
@app_commands.guild_only()
async def slash_chance_game(
    interaction: discord.Interaction,
    amount: app_commands.Range[int, MIN_BET],
) -> None:
    await play_gamble(interaction, amount)


@bot.tree.command(name="올인", description="가진 엔을 전부 걸고 도박을 해요.")
@app_commands.guild_only()
async def slash_all_in(interaction: discord.Interaction) -> None:
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message("서버에서만 사용할 수 있는 기능이에요.", ephemeral=True)
        return
    balance = await get_coins(interaction.guild.id, interaction.user.id)
    if balance < MIN_BET:
        await interaction.response.send_message(
            f"올인하려면 엔이 최소 **{MIN_BET:,}엔** 있어야 해요. 현재 엔은 **{balance:,}엔**이에요.",
            ephemeral=True,
        )
        return
    await play_gamble(interaction, balance)


@bot.tree.command(name="도박결과지연", description="/도박 결과가 나오기까지 기다리는 시간(초)을 정해요.")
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


@bot.tree.command(name="가위바위보", description="엔을 걸고 우사기와 가위바위보를 해요. 이기면 두 배, 지면 걸었던 엔을 잃어요.")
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


@bot.tree.command(name="홀짝", description="엔을 걸고 홀 또는 짝을 맞혀요. 맞히면 두 배, 틀리면 걸었던 엔을 잃어요.")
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


class ChamChamChamView(BetGameView):
    """엔을 걸고 우사기와 한 번 참참참을 하는 방향 선택 버튼.

    엔은 버튼을 누르는 순간 차감돼요. 방향이 같으면 두 배, 다르면 걸었던 엔을 잃어요.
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
                "🎯 참참참 성공!",
                "win",
                details + "\n\n우사기와 같은 방향이었어요! 이번 판은 당신의 승리예요!",
            )
        else:
            await self.finish_round(
                interaction,
                "🐰 우사기의 승리!",
                "lose",
                details + "\n\n아쉽네요! 다음 판에 다시 도전해 보세요.",
            )


@bot.tree.command(name="참참참", description="엔을 걸고 우사기와 참참참을 해요. 방향이 같으면 두 배, 다르면 걸었던 엔을 잃어요.")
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
        "방향이 같으면 **두 배**, 다르면 걸었던 엔을 잃어요.\n\n"
        "위, 아래, 왼쪽, 오른쪽 중 하나를 골라 주세요.",
        discord.Color.blurple(),
    )
    embed.set_author(name=interaction.user.display_name, icon_url=interaction.user.display_avatar.url)
    await start_button_game(interaction, view, embed)


async def send_public_ranking(
    interaction: discord.Interaction, table: str, column: str, title: str, limit: int, unit: str,
) -> None:
    if interaction.guild is None:
        await interaction.response.send_message("서버에서만 사용할 수 있는 기능이에요.", ephemeral=True)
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


@bot.tree.command(name="봇사용랭킹", description="이 서버에서 봇 명령어를 가장 많이 사용한 멤버 3명이에요.")
@app_commands.guild_only()
async def slash_bot_usage_ranking(interaction: discord.Interaction) -> None:
    await send_public_ranking(interaction, "bot_usage_stats", "uses", "🤖 봇 사용 랭킹 TOP 3", 3, "회")


@bot.tree.command(name="채팅랭킹", description="채팅을 가장 많이 남긴 멤버 5명을 확인해요.")
@app_commands.guild_only()
async def slash_chat_ranking(interaction: discord.Interaction) -> None:
    await send_public_ranking(interaction, "chat_stats", "messages", "💬 채팅 랭킹 TOP 5", 5, "개")


@bot.tree.command(name="토벌랭킹", description="토벌 퀴즈를 가장 많이 푼 멤버 3명이에요.")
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
            await interaction.response.send_message("이 퀴즈는 처음 시작한 분만 답을 선택할 수 있어요.", ephemeral=True)
            return False
        return True

    async def handle_answer(self, interaction: discord.Interaction, selected: str) -> None:
        assert self.question is not None and interaction.guild is not None
        if self.answered:
            await interaction.response.send_message("이미 답을 골랐어요. 다음 문제로 넘어가 주세요.", ephemeral=True)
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
                    message = "오늘 준비된 문제를 모두 풀었어요. 새 문제가 추가되면 다시 도전해 주세요!"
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


@bot.tree.command(name="토벌하기", description=f"퀴즈를 풀고 정답을 맞히면 500엔을 받아요. 하루 최대 {QUIZ_DAILY_LIMIT}문제까지 도전할 수 있어요.")
@app_commands.guild_only()
async def slash_quiz(interaction: discord.Interaction) -> None:
    assert interaction.guild is not None
    question, status = await reserve_quiz_question(interaction.guild.id, interaction.user.id)
    if question is None:
        if status == "daily_limit":
            await interaction.response.send_message(f"오늘 풀 수 있는 {QUIZ_DAILY_LIMIT}문제를 모두 풀었어요! 내일 새로운 문제로 다시 만나요.", ephemeral=True)
        else:
            await interaction.response.send_message("오늘 준비된 문제를 모두 풀었어요. 새 문제가 추가되면 다시 도전해 주세요!", ephemeral=True)
        return

    view = QuizView(interaction.user.id, interaction.guild.id, question)
    await interaction.response.send_message(embed=view.make_embed(), view=view, ephemeral=True)
    try:
        view.message = await interaction.original_response()
    except discord.HTTPException:
        pass


# ============================================================
# 9-2) 끝말잇기: /끝말잇기 유저 베팅액
# ============================================================
WORDCHAIN_TURN_SECONDS = 25      # 다음 단어를 보낼 수 있는 시간(초). 넘기면 패배
WORDCHAIN_ACCEPT_SECONDS = 60    # 상대가 신청을 수락할 수 있는 시간(초)
WORDCHAIN_COUNTDOWN_STEP = 5     # 남은 시간 안내 메시지를 고쳐 쓰는 간격(초)
WORDCHAIN_WORD_RE = re.compile(r"[가-힣]+")
WORDCHAIN_MAX_WORD_LEN = 12      # 이보다 긴 단어는 받지 않아요.

# ---- 이상한 단어 차단 설정 --------------------------------------------------
# .env 에 STDICT_API_KEY=발급받은키 를 넣으면, 사람이 보낸 단어를 표준국어대사전(국립국어원 공개 API)으로
# 확인해요. 사전에 없는 말·명사가 아닌 말은 거절하고, 사전이 인정한 단어는 우사기가 새로 배워 써먹어요.
# 키 발급(무료): https://stdict.korean.go.kr/openapi/openApiInfo.do
# 키가 없으면 "뜻 없는 글자 반복 / 동사·문장 꼴 / 욕설" 정도만 걸러요. (사전이 없으면 완벽한 검사는 불가능해요)
# WORDCHAIN_STRICT=1 로 설정하면 키가 없을 때 봇이 아는 단어 목록에 있는 말만 허용해요.
STDICT_API_KEY = os.getenv("STDICT_API_KEY", "").strip()
STDICT_API_URL = "https://stdict.korean.go.kr/api/search.do"
WORDCHAIN_STRICT_LOCAL = os.getenv("WORDCHAIN_STRICT", "").strip().lower() in {"1", "true", "yes", "on"}
WORDCHAIN_DICT_TIMEOUT = 4.0     # 사전 확인을 기다리는 최대 시간(초). 넘으면 사전 없이 간단 검사만 해요.

# ---- 우사기 실력 설정 -------------------------------------------------------
# 엔을 걸고 하는 /끝말잇기 에서 우사기는 항상 이 난이도로 둬요. (/끝말잇기연습 은 직접 고를 수 있어요)
WORDCHAIN_BET_DIFFICULTY = "어려움"
# level: 수를 고르는 방식 / give_up: 단어를 일부러 못 떠올릴 확률 / delay: 단어를 보내기 전에 생각하는 시간(초)
WORDCHAIN_DIFFICULTIES: dict[str, dict] = {
    "쉬움":   {"level": "easy",   "give_up": 0.10, "delay": (2.5, 5.0)},
    "중간":   {"level": "medium", "give_up": 0.01, "delay": (1.5, 3.5)},
    "어려움": {"level": "hard",   "give_up": 0.0,  "delay": (0.8, 2.0)},
}
# 어려움: 반드시 이기는 길을 찾는 깊이(우사기가 둘 수 있는 수)와 살펴볼 최대 갈래 수
WORDCHAIN_SEARCH_DEPTH = 3
WORDCHAIN_SEARCH_BUDGET = 600
WORDCHAIN_SEARCH_MAX_REPLIES = 12     # 상대가 이을 단어가 이보다 많으면 더 깊이 보지 않아요.

# 우사기가 끝말잇기에서 쓰는 단어들이에요. 단어를 더 추가하고 싶으면 아래에 이어서 적어 주세요.
WORDCHAIN_BOT_WORDS: list[str] = list(dict.fromkeys("""
가방 가게 가수 가족 가을 가위 가지 가루 가구 가격 가사 가슴 각도 간장 간식 간판 감자 감기 감동 감사 감옥 감정
강물 강아지 강당 강도 개구리 개미 개울 개나리 개인 개학 거울 거미 거북이 거리 거짓말 거실 건물 건강 건전지 건축
검정 검사 검색 게임 게시판 겨울 겨자 경기 경찰 경주 경험 경치 경비 계란 계절 계획 계단 계산 계곡
고양이 고래 고구마 고추 고향 고기 고개 고민 고무 곡식 곤충 골목 골프 골짜기 곰팡이 공부 공원 공기 공항 공책 공룡 공장
과일 과자 과학 과거 과목 관심 관광 광고 광장 광물 교실 교과서 교통 교육 교사 교회
구름 구두 구멍 구슬 구급차 구경 구입 국수 국가 국물 국어 국기 군인 군대 굴뚝 굴비 궁전 궁금 권투 권리
귀신 귀걸이 귀뚜라미 규칙 규모 균형 그림 그릇 그네 그늘 그림자 극장 근육 근처 글씨 글자 금붕어 금요일 금메달 금고
기차 기억 기분 기술 기름 기쁨 기린 기둥 기타 기회 기록 기온 기자 기도 긴장 길거리 길이 김치 김밥 김장 깃발 깃털
까치 까마귀 꼬리 꼬마 꽃잎 꽃병 꽃밭 꽃다발 꿈나라 끈기
나무 나비 나라 나팔 나이 나침반 나그네 나물 낙엽 낙타 낙지 난로 난방 날씨 날개 날짜 남자 남쪽 남매 낮잠
내일 내용 내복 냄비 냄새 냉장고 냉면 너구리 널빤지 넥타이 노래 노을 노트 노인 노력 논문 놀이터 놀이공원
농부 농장 농구 높이 누나 누구 누룽지 눈사람 눈물 눈썹 눈동자 느티나무 느낌 늑대 능력
다리 다람쥐 다이어트 다섯 다락방 다리미 단어 단추 단풍 단체 달력 달걀 달팽이 달리기 담요 담배 담장 답장 당근 당번
대나무 대문 대학교 대회 대통령 대답 대포 댄스 더위 덕분 도시락 도서관 도토리 도둑 도로 도자기 도마뱀
독수리 독서 돈가스 돌고래 돌멩이 돌다리 동물 동화 동생 동전 동굴 동네 돼지 두부 두꺼비 두루미 둥지
뒤꿈치 드라마 드럼 들판 들꽃 등산 등대 등불 디자인 딸기 땀방울 땅콩 떡볶이 떡국 또래 뚜껑
라디오 라면 라켓 레몬 레코드 레고 로봇 로켓 리본 리듬 리모컨 리더
마을 마음 마술 마늘 마당 마차 마라톤 막대기 만두 만화 만세 만년필 말씀 말투 맛집 망치 망원경 매미 매일 매듭
맥박 머리 머리카락 먹구름 메아리 메뉴 메달 며느리 면도기 명절 명령 명함 모자 모래 모기 모양 모험 모습
목걸이 목소리 목욕 몸무게 무지개 무궁화 무게 무대 무릎 무늬 문제 문어 문방구 문장 물고기 물감 물결 물병
미소 미술 미역 미용실 미래 민들레 민속 밀가루 밀림
바다 바나나 바위 바람 바늘 바구니 박물관 박수 반지 반찬 반장 발자국 발톱 발표 밤하늘 밥상 방학 방울 방귀 방법
배추 배구 배낭 배우 백조 백과사전 뱀장어 버스 버섯 버터 번개 벌레 벌집 법원 벼락 별빛 별자리 병원 병아리
보물 보름달 보자기 보리 보석 복숭아 복도 봄비 봉지 봉사 부엌 부채 부모 부자 북극 북쪽 분수 분필 불꽃 불고기 불빛
붓글씨 비누 비행기 비빔밥 비밀 비둘기 빈칸 빌딩 빗자루 빙수 빙하 빛깔 빨래 빨대 빵집
사과 사자 사탕 사람 사진 사슴 사전 사다리 산책 산소 산꼭대기 살구 삼각형 삼촌 삼겹살 상자 상추 상어 상점
새우 새벽 새싹 색연필 색종이 생선 생일 생각 생활 서점 서랍 서울 서쪽 석유 석탄 선물 선생님 선풍기 선수 설탕 설날
섬마을 성냥 성적 세탁기 세상 세계 소나기 소금 소방차 소풍 소리 소포 속도 손수건 손가락 송아지 송편 쇠고기
수박 수영 수건 수업 수학 수도 수레 숙제 순서 숟가락 술래 숲속 쉼표 슈퍼마켓 스키 스케치북 스웨터 스마트폰 슬픔
시계 시장 시간 시험 시골 식탁 식당 식물 신발 신문 신호등 실내 실력 실험 심장 심부름 싸움 쌀밥 쌍둥이 쓰레기 씨앗
아기 아침 아버지 아이 아파트 아이스크림 아빠 악기 안경 안개 알밤 암탉 압력 앞마당 애벌레 야구 야채 약속 약국
양말 양파 양배추 어른 어머니 어린이 어항 어깨 어부 억새 언덕 언어 얼음 얼굴 엄마 업무 에너지
여름 여행 여자 여우 역사 역할 연필 연못 연극 연꽃 연습 열쇠 열매 열차 염소 엽서 영화 영수증 영웅 예술 예절
오리 오징어 오이 오늘 오빠 오렌지 옥수수 옥상 온도계 온천 올챙이 올림픽 옷장 왕자 왕관 외국 외삼촌
요리 요정 요일 욕조 용기 용돈 우산 우유 우주 우체국 우표 운동장 운동회 울타리 웃음 원숭이 원피스 원두막 월요일
위로 유리 유치원 유명 유람선 육지 은행 은하수 음악 음식 응원 의사 의자 의리 이야기 이불 이름 이마 이웃
익살 인형 인사 인사말 일기 일요일 일출 임금 입구 입술
자전거 자동차 자석 자유 작품 작년 잔디 잠자리 잠옷 장난감 장미 장갑 장수 재료 재미 저녁 저울 적군
전화 전기 전구 전철 절구 점심 점수 정원 정류장 정답 제비 제목 조개 조각 조카 조약돌 족발 존경 종이 종소리 좌석
주먹 주전자 주말 주소 죽순 준비 줄넘기 중학교 쥐꼬리 지구 지도 지갑 지우개 지하철 지붕 지렁이 직업 진주 진달래 질문
집게 짝꿍 쪽지 찌개 차표 차례 착각 찰흙 참새 참외 창문 창고 채소 책상 책가방 처음 천둥 천사 철새 철봉 첫눈
청소 청바지 체육 체온 초콜릿 초승달 초등학교 촛불 총각 최고 추석 추억 축구 축제 출발 춤꾼 충격 취미
치약 치마 치즈 치킨 친구 칠판 침대 칼국수 커피 커튼 컴퓨터 케이크 코끼리 코알라 코스모스 콩나물 쿠키
크레파스 크리스마스 키위 키보드 타조 타이어 탁구 탈춤 탑승 태양 태극기 태풍 택시 터널 토끼 토마토 토요일
통조림 통닭 투수 튤립 트럭 트럼펫 특별 팀장 파도 파랑새 파리 파티 판매 팔찌 팥빙수 패션 팽이 퍼즐 페달
편지 편의점 평화 포도 포크 폭포 폭죽 표범 표지 푸딩 풀잎 품질 풍선 풍경 프라이팬 피아노 피자 필통
하늘 하마 하루 하품 학교 학생 한글 한복 한라산 할머니 할아버지 함박눈 항구 해바라기 해변 해적 해님 핵심 햄버거
행복 향기 허리 헬리콥터 혀끝 현관 형제 호랑이 호수 호박 호떡 혹등고래 홍시 화분 화장실 화살 확성기 환자 활동
황금 회사 회의 효도 후추 훈장 휴지 흙탕물 흰색 힘줄
""".split()))

# 위 목록에 더해, 이어갈 단어가 없어서 우사기가 막히던 글자들을 채우려고 추가한 단어들이에요.
# (표준국어대사전에 오른 일반 명사 위주로 골랐어요. 고유명사·상표·동사/형용사 어근은 뺐어요.)
WORDCHAIN_EXTRA_WORDS: list[str] = """
가면 가발 가뭄 가운데 가정 가마 가마솥 가시 가시나무 가오리 가죽 가래 가로등 가로수 가물치 가위바위보 가이드 가스 가습기 가전제품 가축 가출 가치 가톨릭 가훈 가속 가설
가능성 가입 각설탕 각막 각오 각자 각종 각국 간격 간호사 간첩 간염 간이역 간섭 간부 갈대 갈비 갈매기 갈색 갈증 갈림길 갈치 갈퀴 갈등 갈비탕 감각 감시 감격 감소 감염
감귤 감투 감나무 감독 감상 갑부 갑옷 갑판 갑상선 강가 강변 강의 강풍 강사 강철 강낭콩 강냉이 강화 개봉 개성 개념 개발 개최 개인기 개척 개선 개표 개울가 개장
개똥벌레 객실 객석 객지 객관 갯벌 갯바위 갯지렁이 갯마을 거북 거품 거미줄 거절 거주 거래 거인 거름 거머리 거점 건빵 건조 건설 건의 건초 건너편 걸레 걸음 걸작 걸상
검도 검은콩 검찰 검둥이 검진 검토 겁쟁이 게시 게장 게으름 게양대 겨드랑이 겨레 겨냥 격려 격투 격차 격언 격식 격파 견학 견본 견해 견인 견과류 결과 결심 결혼 결석
결승 결정 결말 결론 결백 결핍 결재 겸손 겸상 겸용 경제 경로 경력 경고 경쟁 경연 경운기 경례 경작 경적 경유 경보 경사 경계 경매 경품 계약 계급 계산기 계좌 고독
고속도로 고함 고장 고집 고등어 고드름 고사리 고요 고아 고리 고무줄 고물 고봉 고분 고비 고산 고생 고속 고수 고위 고전 고치 고통 고래상어 곡선 곡예 곡괭이 곡물 곤경
곤란 곤봉 골절 골격 골동품 골인 골대 골판지 곰국 곰탕 곱셈 곱창 곱슬머리 곳간 공연 공주 공감 공개 공급 공무원 공기놀이 공동 공중 공포 공통 공해 공휴일 공격 공평
공약 과장 과정 과제 과속 과수원 과식 과로 과외 관리 관객 관계 관습 관절 관중 관청 관련 관람 관악기 관측 괄호 광산 광복 광선 광대 광주리 광채 교장 교복 교문 교양
교역 교류 교훈 교환 교수 교정 교탁 교감 교재 구석 구조 구매 구호 구역 구간 구성 구렁이 구미호 구절 구출 구장 구애 구이 국경 국민 국악 국화 국회 국자 국산 국립
군함 군복 군고구마 군밤 군중 군침 군악대 굴다리 굴곡 굴절 굴착기 궁전 궁리 궁중 궁궐 궁합 권력 권위 권총 권장 궤도 궤짝 귀국 귀염둥이 귀빈 귀가 귀족 귀중품 귀농
귓속말 귓불 규정 규율 규격 균열 균일 귤나무 귤껍질 그날 그물 그루터기 그래프 그리움 그림책 극복 극단 극본 극지방 극락 극약 근본 근무 근황 근시 근면 근로 글쓰기 글귀
글감 금반지 금액 금지 금빛 금연 금융 금화 금덩이 급식 급행 급류 급료 급수 급소 급정거 긍정 기계 기구 기념 기능 기본 기상 기세 기압 기와 기운 기원 기적 기후 기침
기초 기저귀 기대 기발 기사 긴급 긴팔 길목 길가 길손 길동무 길잡이 김구이 김가루 김발 깃대 까치발 까치집 까막눈 까만색 깍두기 깍쟁이 깔때기 깔개 깔창 깜박임 깡통 깡패
깨소금 깨달음 깨알 껍데기 껍질 꼬치 꼬투리 꼬챙이 꼭두각시 꼭짓점 꽁치 꽁무니 꽁초 꽃게 꽃가루 꽃나무 꽃샘추위 꽃집 꽃길 꽃봉오리 꽈배기 꾀병 꾸러미 꾸중 꾸러기 꿀벌
꿀단지 꿀떡 꿀맛 꿈나무 꿈속 끈끈이 끝자락 끝장 끝맺음 끼니 나사 나이테 나룻배 나팔꽃 나이프 나일론 낙서 낙하산 낙원 낙숫물 낙인 난간 난초 난민 난장이 난리 난이도
난투극 날계란 날벼락 날치기 날파리 날다람쥐 남극 남편 남녘 남학생 납득 납세 납품 납치 납땜 납골당 낭떠러지 낭독 낭만 낭비 낭패 낮술 낯빛 내과 내년 내부 내성 내시경
내의 내륙 내막 내리막 내공 냄비 냉동 냉수 냉기 냉방 냉이 너비 너울 너털웃음 네모 네거리 네온 네트 네트워크 네티즌 넥타이 노랑 노란색 노루 노동 노점 노선 노예 노인정
노크 노출 노후 녹색 녹차 녹음 녹말 녹화 녹지 녹음기 녹두 녹용 논밭 논두렁 논리 논술 논쟁 논란 놀람 농사 농업 농촌 농담 농약 농민 농가 높낮이 뇌물 뇌졸중 누명 누각
누리꾼 누에 눈꽃 눈송이 눈보라 눈치 눈금 눈높이 눈싸움 눈길 눈앞 눈곱 느림보 느낌표 늑골 능률 능선 늦가을 늦잠 늦더위 늦봄 다방 다툼 다수 다양성 다이아몬드 다큐멘터리
다운로드 다과 닭고기 닭장 닭띠 닭갈비 닭다리 닭살 닭발 닭똥 닥나무 단위 단점 단계 단발머리 단독 단맛 단백질 단거리 단결 단속 단편 달러 달인 달성 달나라 달밤 달빛
담임 담당 담벼락 담쟁이 담력 담보 답안 답변 답사 닷새 당나귀 당일 당첨 당선 당시 당면 당도 당직 대표 대신 대화 대중 대형 대접 대추 대청소 대합실 대륙 대리석 대보름
대출 대책 대학생 대야 대패 더미 더덕 더듬이 더부살이 덕담 덕목 덤불 덤프트럭 덧셈 덧니 덧신 덩굴 덩어리 덩치 덮밥 덮개 데이터 데님 데이트 데뷔 데시벨 도깨비 도끼
도장 도착 도전 도움 도구 도덕 도랑 도미노 도배 도입 도넛 도라지 도리 도박 도살 도수 독감 독립 독약 독초 독사 독자 독방 독창 돈줄 돈벌이 돈주머니 돌잔치 돌부처
돌계단 돌풍 돌탑 돌격 돌파 돌담 동창 동료 동맥 동메달 동서남북 동양 동의 동지 동그라미 동해 동산 동상 동아리 동작 동점 동시 동기 동행 동요 돛단배 돛대 돼지고기 된장
된장찌개 된서리 두통 두뇌 두레박 두께 두건 두메산골 두발 둑길 둘레 둥우리 뒤뜰 뒤통수 뒤주 뒤끝 뒷산 뒷마당 뒷문 뒷골목 뒷모습 뒷북 드레스 드릴 드라이브 드리블 득점
득표 들깨 들개 들쥐 들것 등교 등록 등급 등딱지 등받이 등수 등장 디저트 디스크 디지털 디딤돌 따옴표 따개비 따귀 딱정벌레 딱지 딱따구리 딸꾹질 땀띠 땅굴 땅바닥 땅속
때밀이 땔감 땜질 땡볕 땡땡이 떠돌이 떡집 떡갈비 뚝배기 뚝심 뜀틀 뜀뛰기 뜨개질 라벨 라이터 라이벌 라이브 라커 라마 랜드마크 랜턴 램프 럭비 럼주 레이더 레이저 레스토랑
레시피 레슨 레일 레인 레저 레벨 렌즈 렌터카 로션 로비 로프 로고 로맨스 롤러 롤러코스터 롤빵 루트 루비 루머 리허설 리무진 리포트 리코더 리조트 리어카 립스틱 마녀 마루
마분지 마법 마스크 마을버스 마요네즈 마이크 마중 마찰 마취 마트 마패 마흔 막걸리 막내 막차 막장 만남 만점 만능 만찬 만국기 만물 만조 만화가 만월 맏아들 맏이 맏딸
맏며느리 말뚝 말다툼 말벌 말미잘 말썽 말장난 말괄량이 말솜씨 말버릇 맛집 맛살 망고 망토 망각 망신 망루 맞춤 맞장구 맞벌이 맞선 맞수 매점 매표소 매실 매력 매운탕 매화
매출 매주 맥주 맥락 맥아 맨발 맨손 맨홀 맨드라미 맨몸 맷돌 맷집 머릿결 머루 머슴 머리띠 머플러 먹이 먹물 먹거리 먹보 먼발치 멀미 멋쟁이 멍게 멍석 멍울 메모 메시지
메주 메뚜기 메기 메밀 메가폰 멜로디 멜빵 멜론 멧돼지 멧새 며칠 면접 면적 면회 면세 면역 면담 멸치 멸종 멸균 명단 명소 명예 명상 명언 명사 명필 모델 모닥불 모퉁이
모형 모금 모범 모임 모직 모종 모터 모니터 모눈종이 모국어 목장 목수 목마 목록 목발 목사 목화 목판 몰래카메라 몰입 몸짓 몸살 몸통 몸매 몬스터 몬순 못자리 못줄 못난이
몽둥이 묘기 묘목 묘지 묘비 무리 무선 무술 무인도 무당벌레 무역 무료 무덤 무더위 무쇠 무전 묵념 묵사발 문고리 문구점 문학 문화 문턱 문패 문지기 문서 문의 문자 물개
물레방아 물음표 물체 물건 물가 물약 물총 물난리 물안경 물수건 물장구 뮤지컬 미끄럼틀 미로 미나리 미사일 미신 미움 미인 미풍 미팅 민요 민주주의 민박 민화 민족 믿음
밀물 밀크 밀짚모자 밀감 밀집 밑줄 밑바닥 밑천 바가지 바깥 바느질 바닷가 바리케이드 바이올린 바비큐 바이러스 바지 바닥 바둑 바퀴 박쥐 박자 박사 박스 박하 박제 반달
반바지 반짝이 반려견 반죽 반대 반란 반응 반복 반납 반항 받침 받아쓰기 발가락 발목 발걸음 발전 발명 발끝 발견 발레 발코니 발효 밤송이 밤나무 밤길 밤바다 밥그릇 밥솥
밥통 밥알 방송 방향 방석 방패 방문 방어 방충망 방망이 방바닥 밭고랑 밭두렁 밭일 밭농사 배꼽 배경 배달 배려 배움 배탈 배터리 배트 배식 백화점 백지 백발 백성 백태
뱀딸기 뱃사공 뱃고동 뱃멀미 버릇 버드나무 버튼 버들 번호 번역 번식 번데기 번지 벌금 벌판 벌꿀 벌침 벌통 범인 범위 범죄 범선 범퍼 범람 범고래 법률 법칙 법정 벙어리
벙커 베개 베란다 베이컨 벚꽃 벚나무 벽돌 벽시계 벽화 벽지 벽난로 벽걸이 벽장 변호사 변화 변신 변기 변덕 변명 변두리 변비 변동 변경 변론 별명 별똥별 별장 별나라
병뚜껑 병사 병실 병명 병충해 볍씨 보도 보험 보상 보관 보호 보고서 보따리 보행 보릿고개 보건 보디가드 복권 복지 복습 복주머니 복사 복장 볶음밥 본문 본관 본부 본능
본보기 본성 본점 본래 본전 본심 볼펜 볼링 볼륨 볼트 봄비 봄바람 봄날 봄나들이 봇짐 봇물 봉투 봉선화 봉우리 봉변 부탁 부끄러움 부록 부담 부대 부두 부리 부상 부적
부족 부품 부활 부분 북소리 북어 북두칠성 분홍 분위기 분량 분리 분류 분석 분야 분노 분장 불길 불편 불안 불씨 불평 불량 불가사리 불개미 붓꽃 붕어 붕어빵 붕대 붕괴
붕장어 뷔페 브로콜리 브러시 브레이크 브로치 블록 블라우스 블로그 비늘 비닐 비타민 비명 비석 비자 비용 비디오 비교 비결 비상 빈집 빈터 빈곤 빈병 빌라 빗방울 빗물
빗소리 빙판 빙산 빛줄기 빨강 빨래터 빨간색 빵가루 뻐꾸기 뼈대 뽀뽀 뿌리 뿔피리 삐삐 사랑 사막 사무실 사업 사건 사고 사실 사회 사이다 사이즈 사촌 사춘기 사물 사투리
사거리 사계절 삭제 산골 산불 산길 산신령 산양 산맥 산호 산업 살림 살결 살코기 살인 삼국 삼계탕 삽화 상품 상처 상상 상금 상식 상태 상담 상인 상장 상황 상표 새끼
새해 새집 새장 새총 색깔 색안경 샌드위치 샌들 샐러드 샘물 샘플 생명 생수 생강 생쥐 생김치 생방송 샤워 샤프 서류 서명 서양 서커스 서당 서리 서재 서적 서비스 서핑
석고 석양 석회 선반 선거 선박 선택 선글라스 선장 선비 선녀 선인장 설명 설계 설사 설문 섬유 섭취 성격 성공 성별 성당 성장 성곽 성벽 성분 세수 세금 세균 세로 세배
세탁소 세면대 센터 셋째 셔츠 셔틀버스 소독 소문 소설 소식 소원 소꿉놀이 소파 소화기 속담 속눈썹 속옷 속삭임 손바닥 손톱 손목 손잡이 손님 손녀 손자 손전등 솔방울 솔잎
솜사탕 솜이불 솜씨 송이 송별회 쇠사슬 쇠줄 쇠똥 쇼핑 쇼윈도 수염 수정 수술 수첩 수족관 수평선 수상 수확 수프 수증기 수채화 숙소 숙녀 숙모 숙주 순간 순두부 순무 순위
순대 술잔 술집 숨바꼭질 숨결 숯불 숲속 쉼터 슈크림 스피커 스포츠 스케이트 스튜디오 스티커 스카프 스테이크 스크린 스프링 스승 스위치 슬리퍼 슬기 습관 습도 습기 습지
습작 습격 습득 승리 승부 승용차 승객 승강기 승무원 승마 승진 승패 승차 시멘트 시내 시냇물 시대 시력 시선 시소 시인 시집 시청 시합 시월 식사 식초 식혜 식구 식량
식욕 식용유 신랑 신부 신화 신경 신선 신용 신입생 신제품 실수 실패 실천 실로폰 심판 심리 심술 심지 십자가 싱크대 싸움 싸리 싸리비 쌀알 쌀가루 쌀국수 쌍안경 썰매
쏘가리 쑥떡 쑥갓 쓰레받기 쓰임새 씀바귀 씀씀이 씨름 씨알 아들 아저씨 아줌마 아가씨 아궁이 아나운서 아쉬움 아이디어 악몽 악수 악보 악당 악어 안내 안방 안심 안전 안녕
알약 알람 알사탕 알뿌리 알코올 암석 암컷 암호 압축 앞치마 앞길 앞날 앞발 애국가 애정 애완동물 애교 애인 애호박 액체 액자 액션 앨범 앵무새 앵두 야영 야생 야외 야단
야간 야시장 약수 약초 약점 약혼 약봉지 양치기 양복 양념 양식 양궁 양동이 양탄자 어둠 어휘 어제 어선 어촌 어미 억양 억지 언니 언론 얼룩 얼룩말 엄지 엄격 업적 에어컨
에스컬레이터 에이스 에세이 에이프런 엑스레이 엔진 엔딩 엘리베이터 여권 여관 여왕 여가 여객 여동생 여론 여백 여부 여성 여유 역도 역전 연기 연락 연료 연령 연애 연주
연탄 연날리기 연휴 열기 열대 열정 열흘 염색 염려 염증 엽총 영어 영토 영양 영하 영상 영혼 옆구리 옆집 옆모습 예산 예약 예감 예고 예보 예방 예습 예식장 옛날 옛이야기
옛사람 오토바이 오락 오로라 오르간 오페라 오해 오염 오븐 오월 옥토 옥편 온돌 온실 온기 올해 올빼미 옷걸이 옷감 옷차림 옷가게 와이셔츠 와인 완두콩 완성 왕국 왕비
왜가리 외출 외할머니 외투 외교 외모 왼손 왼발 왼쪽 요구르트 요령 요트 요술 욕심 욕실 용사 용서 용도 우리 우정 우승 우편 우박 우동 운명 운전 운동 운수 울음 웃음
웃돈 워크숍 원인 원리 원고 원료 원형 월급 웨딩 위치 위험 위기 위성 위인 위장 윗사람 윗옷 유월 유머 유산 유통 유행 유니폼 육교 육상 윤달 율동 은반지 은혜 은메달
은박지 음료수 음성 음표 읍내 응접실 응급실 의견 의무 의미 의심 의복 이발소 이사 이삿짐 이슬 이삭 이모 이혼 이유 이익 이해 이별 이상 인간 인기 인삼 인터넷 인상 인생
인구 인공 인도 인류 일정 일꾼 일상 일몰 임무 입학 입장 입김 입맛 입체 잎사귀 잎맥 잎새 자랑 자음 자판기 자매 자세 자연 자루 자리 자원 자취 작년 작가 작곡 작문
잔치 잔돈 잔소리 잠수함 잠꾸러기 잡지 잡초 잡곡 장독 장마 장군 장소 장단 장애물 재산 재능 재활용 재주 잿더미 쟁반 저금 저수지 저고리 적금 전쟁 전통 전문 전시 전봇대
절벽 절약 절도 점프 점자 접시 접착제 접촉 젓가락 젓갈 젖소 젖병 제과점 제사 제품 제안 제자 제복 조종사 조명 조기 조미료 조상 족보 족쇄 졸업 졸음 좀도둑 종류 종교
종달새 좌우 죄수 주사 주인 주스 주방 주차장 주민 죽음 줄기 줄자 중심 중요 쥐구멍 증거 증명 증가 증기 증상 증세 증인 증서 증권 증발 증축 증오 즐거움 지식 지진 지폐
지역 지하실 지팡이 직선 직장 진실 진흙 진료 진열 질서 집안 집중 집합 짐승 짐수레 징검다리 짚신 짜장면 짜증 짜임 쪽지 쪽배 찌개 찌꺼기 차도 차선 차이 차단 찬물
찬바람 찬성 찬송가 찬양 찬합 찬장 찬스 찰떡 참기름 참나무 참석 창작 창피 채널 채점 책임 책방 처방 척추 천장 천재 천막 철도 철창 첫사랑 첫날 청포도 청년 청춘 체중
체험 초대 초인종 초밥 촉감 촌락 촌장 촌수 촌평 총소리 총알 최근 추위 추리 축하 충치 취업 층계 치아 친척 친절 칠면조 칠월 침묵 침낭 칼날 캐릭터 캐리어 캠핑 캠페인
커플 커터 컬러 컵라면 케첩 케이블 코트 코미디 코너 콘서트 콘센트 콜라 콧물 콧구멍 콩밥 쾌감 쿠폰 쿠션 퀴즈 크기 크림 큰형 클럽 클립 클래식 키스 타자 타월 탁자 탈출
탐험 탐정 태도 택배 탱크 터미널 터전 턱수염 테니스 테이블 테이프 텐트 텔레비전 토론 토스트 톱니 톱밥 톱질 톱날 톱스타 통장 통화 통로 퇴근 퇴직 투표 투명 튀김 튜브
트랙터 특징 틈새 티셔츠 티켓 티슈 파일 파인애플 파출소 파이 판사 판소리 판자 팔월 팔씨름 팝콘 패배 팽이 페인트 편견 평야 평균 포장 포옹 폭우 폭탄 표정 표현 품종
풍차 프로 프린터 피부 피리 필름 핑계 하숙집 학원 학기 한옥 함정 합창 합격 항공 해마 해군 해녀 햇빛 햇살 행사 행진 향수 허수아비 헌법 헛소리 헤엄 헬멧 현금 현장
혈액 협동 형광등 혜성 호텔 혼자 홀수 홍차 홍수 화가 화요일 화재 환경 황소 회전 횟수 효과 후식 휘파람 휴가 휴일 흉내 흑백 희망 히터 탄생 탄성 탄산 탄소 탄환 탄광
탄력 탄수화물 탄압 탄약 탕수육 탕약 탕진 탕평 털실 털모자 털장갑 털옷 털끝 털북숭이 털갈이 티브이 팬티 팬클럽 팬케이크 폰트 픽업 픽션 험담 험로 획수 카메라 카페 카드
카레 카누 카펫 카트 카멜레온 카네이션 카운터 카페인 카세트 칸막이 칸나 컨테이너 컨디션 컨설팅 컨트롤 컨베이어 웅덩이 웅변 웅담 움막 움집 움직임 싹수 탈락 탈의실
알루미늄 우라늄 플루토늄 나트륨 칼륨 칼슘 마그네슘 리튬 카드뮴 라듐 헬륨 세슘 바륨 티타늄 그릇 무늬 무릎 부엌 수탉 눈썹 기쁨 슬픔 느낌 벨트 솥뚜껑 셈법 똥개 똥파리
틀니 링거 펜싱 펜션 큐브 넷째 괴물 괴담 갓김치 갓난아기 잘못 흔적 첨단 첨부 옹기 옹달샘 폐지 폐기물 측면 측량 융단 융합 출발 출구 출석 출근 출신 출판 출장 쥐띠
쥐덫 쥐약 닥터 혼란 혼합 혼수 혼잡 널뛰기 플라스틱 플랫폼 플라타너스 플루트 플래시 핑크 빛살 임신 임산부 업종 패자 패기 품절 품위 품목 울보 질병 질투 질량 적성 적자
적도 적응 향상 향료 함성 함대 합계 합병 합의 합주 항해 항아리 항의 처녀 처벌 처마 탁상 맛보기 취향 취재 취소 취침 쪽문 콩깍지 콩국수 콩알 콩기름 찰옥수수 찰나 찰밥
띠동갑
""".split()

# 일부러 뺀 단어들이에요. (명사가 아니거나, 고유명사·상표라서 이상하게 느껴질 수 있는 말)
WORDCHAIN_REMOVED_WORDS: set[str] = set("궁금 섬마을 쥐꼬리 레고 한라산".split())

WORDCHAIN_BOT_WORDS = [
    _w for _w in dict.fromkeys(WORDCHAIN_BOT_WORDS + WORDCHAIN_EXTRA_WORDS)
    if _w not in WORDCHAIN_REMOVED_WORDS and len(_w) >= 2 and WORDCHAIN_WORD_RE.fullmatch(_w)
]
WORDCHAIN_KNOWN_WORDS: set[str] = set(WORDCHAIN_BOT_WORDS)      # 우사기가 아는(믿을 수 있는) 단어 전체
WORDCHAIN_INDEX: dict[str, list[str]] = {}                       # 첫 글자 -> 단어들
for _w in WORDCHAIN_BOT_WORDS:
    WORDCHAIN_INDEX.setdefault(_w[0], []).append(_w)
WORDCHAIN_LEARNED_LIMIT = 5000                                   # 사전으로 확인돼 새로 배운 단어의 최대 개수
WORDCHAIN_LEARNED_COUNT = 0

# 두음법칙: 라→나, 려→여, 리→이, 녀→여, 니→이 처럼 첫 글자가 바뀔 수 있는 경우를 허용해요.
_YA_VOWELS = {2, 3, 6, 7, 12, 17, 20}  # ㅑ ㅒ ㅕ ㅖ ㅛ ㅠ ㅣ


def wordchain_start_options(syllable: str) -> list[str]:
    """앞 단어의 마지막 글자 뒤에 이어질 수 있는 첫 글자들을 돌려줘요. (두음법칙 포함)"""
    options = [syllable]
    code = ord(syllable) - 0xAC00
    if not 0 <= code < 11172:
        return options
    initial, rest = divmod(code, 588)
    medial, final = divmod(rest, 28)
    new_initial = None
    if initial == 5:   # ㄹ
        new_initial = 11 if medial in _YA_VOWELS else 2   # ㅇ 또는 ㄴ
    elif initial == 2 and medial in _YA_VOWELS:            # ㄴ
        new_initial = 11
    if new_initial is not None:
        options.append(chr(0xAC00 + (new_initial * 21 + medial) * 28 + final))
    return options


# ---------- 이상한 단어 검사 ----------
# 한국어에서 이어갈 말이 사실상 없는 글자예요. 이 글자로 끝나는 단어는 상대가 잇기 거의 불가능한 "한방 단어"예요.
WORDCHAIN_DEAD_ENDINGS = set("늄듐륨슘튬뮴릇늬껑낌듬듭릎릿쁨픔탉엌썹")

# 게임에서 쓸 수 없는 단어 조각이에요. (욕설·성적/자해 관련 표현) 필요하면 직접 더하거나 빼세요.
WORDCHAIN_BLOCKED_WORDS = (
    "씨발", "시발", "병신", "지랄", "좆", "개새끼", "섹스", "성관계", "야동", "자살", "자해", "성폭력",
)
_WORDCHAIN_REPEAT_RE = re.compile(r"(.)\1{2,}")
_WORDCHAIN_PREDICATE_RE = re.compile(
    r"(하다|이다|니다|세요|에요|예요|어요|아요|지만|거든|네요|군요|잖아|인데|해요|했다|한다|된다|했어|해줘)$"
)


# ---------- 끄투 단어사전 ----------
# kkutu_words.txt(끄투 서버의 단어 표에서 뽑은 목록)가 이 파일 옆에 있으면 불러와서
#  - 사람이 보낸 단어는 이 사전에 있는 단어만 쓸 수 있게 하고,
#  - 우사기도 사전에 있는 단어만 써요. (우사기가 아는 위의 단어를 먼저 쓰고,
#    그 단어로 이을 수 없을 때만 사전의 일반 명사 중에서 골라요.)
# 파일이 없으면 아래의 기존 방식(표준국어대사전/간단 검사)으로 동작해요.
# 다른 곳에 두려면 .env 에 KKUTU_WORDS_PATH=파일경로 를 적어 주세요. 만드는 법: build_kkutu_words.py
_KKUTU_ENV_PATH = os.getenv("KKUTU_WORDS_PATH", "").strip()
KKUTU_WORDS_PATH = (
    Path(_KKUTU_ENV_PATH).expanduser() if _KKUTU_ENV_PATH else Path(__file__).with_name("kkutu_words.txt")
)


def load_kkutu_words(path: Path) -> tuple[set[str], list[str]]:
    """kkutu_words.txt 를 읽어 (전체 단어 집합, 우사기가 낼 수 있는 일반 명사 목록)을 돌려줘요."""
    everything: set[str] = set()
    for_bot: list[str] = []
    try:
        with path.open(encoding="utf-8") as handle:
            for raw in handle:
                line = raw.rstrip("\n")
                if not line or line.startswith("#"):
                    continue
                word, _, tag = line.partition("\t")
                if len(word) < 2 or not WORDCHAIN_WORD_RE.fullmatch(word):
                    continue
                everything.add(word)
                if tag == "b":
                    for_bot.append(word)
    except OSError:
        return set(), []
    return everything, for_bot


KKUTU_WORDS, _kkutu_bot_words = load_kkutu_words(KKUTU_WORDS_PATH)
KKUTU_FALLBACK_INDEX: dict[str, list[str]] = {}   # 첫 글자 -> 예비 단어들 (우사기가 아는 단어로 못 이을 때만 써요)
if KKUTU_WORDS:
    # 우사기가 아는 단어도 사전에 있는 것만 써요.
    WORDCHAIN_BOT_WORDS = [_w for _w in WORDCHAIN_BOT_WORDS if _w in KKUTU_WORDS]
    WORDCHAIN_KNOWN_WORDS = KKUTU_WORDS      # 사전에 있는 단어는 바로 받아줘요.
    WORDCHAIN_INDEX = {}
    for _w in WORDCHAIN_BOT_WORDS:
        WORDCHAIN_INDEX.setdefault(_w[0], []).append(_w)
    # 예비 단어: 일반 명사 중에서 욕설 조각·반복 글자가 들어간 말과 일부러 뺀 단어는 제외해요.
    for _w in _kkutu_bot_words:
        if (
            _w not in WORDCHAIN_REMOVED_WORDS
            and not any(_b in _w for _b in WORDCHAIN_BLOCKED_WORDS)
            and not _WORDCHAIN_REPEAT_RE.search(_w)
        ):
            KKUTU_FALLBACK_INDEX.setdefault(_w[0], []).append(_w)
    print(
        f"[끝말잇기] 끄투 단어사전 {len(KKUTU_WORDS):,}개를 불러왔어요. "
        f"(우사기가 아는 단어 {len(WORDCHAIN_BOT_WORDS):,}개 + 예비 단어 {sum(map(len, KKUTU_FALLBACK_INDEX.values())):,}개)"
    )
else:
    print(
        f"[끝말잇기] 끄투 단어사전({KKUTU_WORDS_PATH.name})을 찾지 못해서 기존 방식으로 단어를 확인해요. "
        "(만드는 법: build_kkutu_words.py)"
    )


def wordchain_is_known(word: str) -> bool:
    return word in WORDCHAIN_KNOWN_WORDS


def wordchain_learn_word(word: str) -> None:
    """사전으로 확인된 단어를 우사기가 새로 배워요. (봇이 켜져 있는 동안만 기억해요.)"""
    global WORDCHAIN_LEARNED_COUNT
    if word in WORDCHAIN_KNOWN_WORDS or len(word) < 2 or WORDCHAIN_LEARNED_COUNT >= WORDCHAIN_LEARNED_LIMIT:
        return
    WORDCHAIN_KNOWN_WORDS.add(word)
    WORDCHAIN_INDEX.setdefault(word[0], []).append(word)
    if _wordchain_playable(word):
        WORDCHAIN_ALL_INDEX.setdefault(word[0], []).append(word)   # 상대가 이을 수 있는 후보에도 넣어요.
        _WORDCHAIN_END_COUNT.clear()
    WORDCHAIN_LEARNED_COUNT += 1


def wordchain_local_problem(word: str) -> str | None:
    """사전 없이도 바로 알 수 있는 문제만 검사해요. 쓸 수 없으면 이유를, 괜찮으면 None을 돌려줘요."""
    if len(word) < 2:
        return "2글자 이상의 단어를 보내 주세요."
    if len(word) > WORDCHAIN_MAX_WORD_LEN:
        return f"너무 길어요. {WORDCHAIN_MAX_WORD_LEN}글자 이하의 단어를 보내 주세요."
    if any(blocked in word for blocked in WORDCHAIN_BLOCKED_WORDS):
        return "게임에서 쓸 수 없는 단어예요."
    if KKUTU_WORDS and word not in KKUTU_WORDS and not STDICT_API_KEY:
        return "국어사전에 없는 단어예요."   # (표준국어대사전 키가 있으면 그쪽에서 한 번 더 확인해요)
    if word in WORDCHAIN_KNOWN_WORDS:
        return None
    if _WORDCHAIN_REPEAT_RE.search(word):
        return "같은 글자가 계속 반복되는 말은 단어로 인정할 수 없어요."
    return None


def wordchain_fallback_problem(word: str) -> str | None:
    """사전을 쓸 수 없을 때 하는 간단한 검사예요. (동사·문장 꼴, 같은 글자만 반복된 말)"""
    if len(set(word)) == 1:
        return "같은 글자만 반복된 말은 단어로 인정할 수 없어요."
    if word.endswith("다") or _WORDCHAIN_PREDICATE_RE.search(word):
        return "동사·형용사나 문장 같은 말은 쓸 수 없어요. 명사만 보내 주세요."
    return None


WORDCHAIN_DICT_CACHE: dict[str, bool] = {}
_WORDCHAIN_DICT_WARNINGS = 0


def _wordchain_dict_warn(message: str) -> None:
    global _WORDCHAIN_DICT_WARNINGS
    _WORDCHAIN_DICT_WARNINGS += 1
    if _WORDCHAIN_DICT_WARNINGS <= 5:   # 로그가 도배되지 않게 처음 몇 번만 보여줘요.
        print(f"[끝말잇기] 표준국어대사전 확인 실패: {message}")


def _stdict_has_noun(data: object, word: str) -> bool:
    """표준국어대사전 응답에서 표제어가 word와 정확히 같고 명사(의존명사 제외)인 항목이 있는지 봐요."""
    channel = data.get("channel") if isinstance(data, dict) else None
    if not isinstance(channel, dict):
        return False
    items = channel.get("item") or []
    if isinstance(items, dict):
        items = [items]
    for item in items:
        if not isinstance(item, dict):
            continue
        headword = re.sub(r"[\^\-\d]", "", str(item.get("word", "")))
        if headword != word:
            continue
        pos_values = [str(item.get("pos", ""))]
        senses = item.get("sense") or []
        if isinstance(senses, dict):
            senses = [senses]
        pos_values += [str(s.get("pos", "")) for s in senses if isinstance(s, dict)]
        pos_values = [p for p in pos_values if p.strip()]
        if not pos_values:
            return True   # 품사 정보가 없으면 표제어가 맞는 것만 확인해요.
        if any(("명사" in p and "의존" not in p) or p.strip() == "수사" for p in pos_values):
            return True
    return False


_WORDCHAIN_DICT_BACKOFF_UNTIL = 0.0


async def wordchain_dict_lookup(word: str) -> bool | None:
    """표준국어대사전에 있는 명사면 True, 없으면 False, 확인할 수 없으면 None."""
    global _WORDCHAIN_DICT_BACKOFF_UNTIL
    if not STDICT_API_KEY:
        return None
    cached = WORDCHAIN_DICT_CACHE.get(word)
    if cached is not None:
        return cached
    if time.time() < _WORDCHAIN_DICT_BACKOFF_UNTIL:
        return None   # 방금 오류가 났다면 잠깐 쉬어서 게임이 느려지지 않게 해요.
    base = {"key": STDICT_API_KEY, "q": word, "type_search": "search", "req_type": "json", "num": "50"}
    attempts = ({**base, "method": "exact"}, base)   # 정확 일치 옵션을 거부하면 기본 요청으로 다시 해요.
    data: object = None
    last_error = ""
    try:
        timeout = aiohttp.ClientTimeout(total=WORDCHAIN_DICT_TIMEOUT)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for params in attempts:
                async with session.get(STDICT_API_URL, params=params) as resp:
                    if resp.status != 200:
                        last_error = f"HTTP {resp.status}"
                        data = None
                        break
                    text = (await resp.text()).strip().lstrip("\ufeff")
                if not text:
                    data = {}          # 검색 결과가 없으면 빈 응답이 올 수 있어요.
                    break
                try:
                    data = json.loads(text)
                except ValueError:
                    last_error = "JSON이 아닌 응답이에요. (인증키를 확인해 주세요)"
                    data = None
                    break
                if isinstance(data, dict) and "error" in data:
                    last_error = f"API 오류 응답: {str(data.get('error'))[:120]}"
                    data = None
                    continue
                break
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        last_error = repr(exc)
        data = None
    if data is None:
        _wordchain_dict_warn(last_error or "알 수 없는 오류")
        _WORDCHAIN_DICT_BACKOFF_UNTIL = time.time() + 60
        return None
    found = _stdict_has_noun(data, word)
    if len(WORDCHAIN_DICT_CACHE) > 20000:
        WORDCHAIN_DICT_CACHE.clear()
    WORDCHAIN_DICT_CACHE[word] = found
    return found


async def wordchain_validate(word: str) -> str | None:
    """봇이 모르는 단어를 확인해요. 쓸 수 없으면 이유를, 괜찮으면 None을 돌려줘요."""
    verdict = await wordchain_dict_lookup(word)
    if verdict is True:
        wordchain_learn_word(word)
        return None
    if verdict is False:
        return "국어사전에 없는 단어예요."
    # 사전을 쓸 수 없는 경우(키 없음·접속 실패)에는 간단 검사만 해요.
    if KKUTU_WORDS:
        return "국어사전에 없는 단어예요."    # 단어 목록에도 없고 온라인 사전으로도 확인할 수 없어요.
    problem = wordchain_fallback_problem(word)
    if problem is not None:
        return problem
    if WORDCHAIN_STRICT_LOCAL:
        return "우사기가 아는 단어 목록에 없어서 쓸 수 없어요. (엄격 모드)"
    return None


def wordchain_rule_text() -> str:
    if KKUTU_WORDS:
        return "• 보낸 단어는 **국어사전**에 있는 단어만 쓸 수 있어요."
    if STDICT_API_KEY:
        return "• 보낸 단어는 **표준국어대사전**으로 확인해요. 사전에 없는 말이나 명사가 아닌 말은 쓸 수 없어요."
    if WORDCHAIN_STRICT_LOCAL:
        return "• 우사기가 아는 단어 목록에 있는 말만 쓸 수 있어요. (엄격 모드)"
    return "• 뜻 없는 글자 반복·동사/문장 꼴·욕설은 걸러내요. 실제로 있는 명사만 써 주세요!"


# ---------- 우사기의 수 고르기 ----------
# 우사기는 사전 전체(사람이 낼 수 있는 모든 단어)를 보고, 상대가 이을 단어가 가장 적은 단어를 골라요.
#  - 쉬움  : 흔한 단어만 쓰고 전략 없이 둬요. 가끔 단어가 떠오르지 않아 져 줘요.
#  - 중간  : 일반 명사 전체에서, 너무 세지도 약하지도 않은 단어를 골라요.
#  - 어려움: 상대가 이을 수 없는 '한방 단어'를 먼저 찾고, 몇 수 앞까지 반드시 이기는 길을 찾아봐요.
WORDCHAIN_ALL_INDEX: dict[str, list[str]] = {}      # 첫 글자 -> 사람이 낼 수 있는 모든 단어 (상대가 이을 수 있는 후보 계산용)
WORDCHAIN_SMART_INDEX: dict[str, list[str]] = {}    # 첫 글자 -> 우사기가 쓸 일반 명사 ("상대가 이을 단어가 적은 순"으로 정렬)
WORDCHAIN_COMMON_SET: set[str] = set()              # 우사기가 평소 잘 아는 흔한 단어
_WORDCHAIN_END_COUNT: dict[str, int] = {}


def wordchain_end_count(last: str) -> int:
    """last 글자로 끝난 단어 다음에 상대가 낼 수 있는 단어의 수예요. (두음법칙 포함, 작을수록 상대가 막히기 쉬워요)"""
    count = _WORDCHAIN_END_COUNT.get(last)
    if count is None:
        count = sum(len(WORDCHAIN_ALL_INDEX.get(s, ())) for s in wordchain_start_options(last))
        _WORDCHAIN_END_COUNT[last] = count
    return count


def _wordchain_playable(word: str) -> bool:
    return 2 <= len(word) <= WORDCHAIN_MAX_WORD_LEN and not any(b in word for b in WORDCHAIN_BLOCKED_WORDS)


def build_wordchain_indexes() -> None:
    """우사기가 수를 고를 때 쓰는 색인을 만들어요. (봇을 켤 때 한 번)"""
    WORDCHAIN_ALL_INDEX.clear()
    _WORDCHAIN_END_COUNT.clear()
    source = KKUTU_WORDS or WORDCHAIN_KNOWN_WORDS
    for word in source:
        if _wordchain_playable(word):
            WORDCHAIN_ALL_INDEX.setdefault(word[0], []).append(word)
    WORDCHAIN_COMMON_SET.clear()
    WORDCHAIN_COMMON_SET.update(WORDCHAIN_BOT_WORDS)
    smart_words = set(WORDCHAIN_BOT_WORDS)
    for words in KKUTU_FALLBACK_INDEX.values():
        smart_words.update(words)
    WORDCHAIN_SMART_INDEX.clear()
    for word in smart_words:
        if word in source and _wordchain_playable(word):
            WORDCHAIN_SMART_INDEX.setdefault(word[0], []).append(word)
    for words in WORDCHAIN_SMART_INDEX.values():
        random.shuffle(words)                                    # 같은 점수끼리는 무작위 순서
        words.sort(key=lambda w: wordchain_end_count(w[-1]))     # 상대가 막히기 쉬운 단어가 앞으로
    print(
        f"[끝말잇기] 우사기 색인 완료: 상대 후보 {sum(map(len, WORDCHAIN_ALL_INDEX.values())):,}개 · "
        f"우사기가 쓸 단어 {sum(map(len, WORDCHAIN_SMART_INDEX.values())):,}개"
    )


build_wordchain_indexes()


# 첫 글자는 초보자도 바로 떠올릴 수 있는 일상 단어가 있는 글자에서만 골라요.
# 각 글자마다 게임 첫 단어의 예시도 함께 보여 줍니다.
WORDCHAIN_EASY_START_WORDS: dict[str, tuple[str, ...]] = {
    "가": ("가방", "가게"),
    "나": ("나무", "나비"),
    "다": ("다리", "단어"),
    "라": ("라면", "라디오"),
    "마": ("마을", "마음"),
    "바": ("바다", "바나나"),
    "사": ("사과", "사자"),
    "아": ("아기", "아침"),
    "자": ("자전거", "자동차"),
    "차": ("차표", "차례"),
    "하": ("하늘", "하루"),
    "고": ("고양이", "고래"),
    "구": ("구름", "구두"),
    "도": ("도서관", "도토리"),
    "모": ("모자", "모래"),
    "보": ("보물", "보석"),
    "소": ("소금", "소리"),
    "수": ("수박", "수영"),
    "오": ("오리", "오이"),
    "우": ("우산", "우유"),
    "이": ("이불", "이름"),
    "호": ("호수", "호박"),
    "파": ("파도", "파리"),
}


def wordchain_start_examples(syllable: str, limit: int = 2) -> list[str]:
    """해당 시작 글자에서 바로 떠올리기 쉬운 예시 단어를 돌려줘요."""
    return [
        word for word in WORDCHAIN_EASY_START_WORDS.get(syllable, ())
        if word in WORDCHAIN_COMMON_SET
        and word in WORDCHAIN_ALL_INDEX.get(syllable, ())
        and wordchain_end_count(word[-1]) > 1
    ][:limit]


def wordchain_choose_start_syllable() -> str:
    """기존 일반 끝말잇기 시작 글자 선택 방식이에요."""
    candidates = sorted({
        word[0]
        for word in WORDCHAIN_COMMON_SET
        if _wordchain_playable(word) and wordchain_end_count(word[-1]) > 1
    })
    if not candidates:
        candidates = sorted(WORDCHAIN_ALL_INDEX)
    return random.choice(candidates) if candidates else "가"


def wordchain_choose_practice_start_syllable() -> str:
    """무베팅 연습에서는 쉬운 일상 단어가 충분한 글자만 골라요."""
    candidates = [
        syllable for syllable in WORDCHAIN_EASY_START_WORDS
        if wordchain_start_examples(syllable, limit=1)
    ]
    return random.choice(candidates) if candidates else "가"


def wordchain_pool(starts: list[str], used: set[str], skip: tuple[str, ...] = ()) -> list[str]:
    """starts 중 하나로 시작하고 아직 안 쓰인, 우사기가 아는 흔한 단어들이에요. (쉬움 난이도용)"""
    pool: list[str] = []
    for syllable in starts:
        for candidate in WORDCHAIN_INDEX.get(syllable, ()):
            if candidate not in used and candidate not in skip:
                pool.append(candidate)
    return pool


def wordchain_bot_candidates(last_syllable: str, used: set[str]):
    """우사기가 낼 수 있는 단어를 '상대가 이을 단어가 적은 순'으로 하나씩 돌려줘요."""
    lists = [WORDCHAIN_SMART_INDEX.get(s, ()) for s in wordchain_start_options(last_syllable)]
    merged = heapq.merge(*lists, key=lambda w: wordchain_end_count(w[-1]))
    return (w for w in merged if w not in used)


def wordchain_opp_replies(word: str, used: set[str]) -> list[str]:
    """word 다음에 상대가 낼 수 있는 단어들이에요."""
    replies: list[str] = []
    for syllable in wordchain_start_options(word[-1]):
        for candidate in WORDCHAIN_ALL_INDEX.get(syllable, ()):
            if candidate != word and candidate not in used:
                replies.append(candidate)
    return replies


def wordchain_opp_count(word: str, used: set[str]) -> int:
    count = wordchain_end_count(word[-1])
    if count > 60:      # 선택지가 많을 때는 정확히 세지 않아도 판단이 같아요.
        return count
    return len(wordchain_opp_replies(word, used))


def wordchain_forced_win(last_syllable: str, used: set[str], depth: int, budget: list[int]) -> bool:
    """우사기 차례에서, depth수 안에 상대가 무엇을 내든 반드시 이길 수 있는지 확인해요."""
    for word in wordchain_bot_candidates(last_syllable, used):
        if budget[0] <= 0:
            return False
        budget[0] -= 1
        if wordchain_end_count(word[-1]) > WORDCHAIN_SEARCH_MAX_REPLIES + len(used):
            return False    # 뒤로 갈수록 상대의 선택지가 많아져서 더 볼 필요가 없어요.
        replies = wordchain_opp_replies(word, used)
        if not replies:
            return True
        if depth <= 1 or len(replies) > WORDCHAIN_SEARCH_MAX_REPLIES:
            continue
        used_after = used | {word}
        if all(wordchain_forced_win(r[-1], used_after | {r}, depth - 1, budget) for r in replies):
            return True
    return False


def _wordchain_tier(word: str) -> int:
    """낯선 정도예요. 0=흔한 단어, 1~3=짧을수록 익숙해요. 우사기는 이상한 단어를 내지 않도록 낮은 쪽을 좋아해요."""
    if word in WORDCHAIN_COMMON_SET:
        return 0
    if len(word) <= 4:
        return 1
    return 2 if len(word) <= 6 else 3


def _wordchain_prefer_familiar(words: list[str]) -> str:
    best = min(_wordchain_tier(w) for w in words)
    return random.choice([w for w in words if _wordchain_tier(w) == best])


def wordchain_choose_easy(last_syllable: str, used: set[str]) -> str | None:
    pool = wordchain_pool(wordchain_start_options(last_syllable), used)
    if not pool:
        return None
    friendly = [w for w in pool if wordchain_end_count(w[-1]) >= 60]   # 상대가 이어가기 쉬운 단어를 내요.
    return random.choice(friendly or pool)


def wordchain_choose_medium(last_syllable: str, used: set[str]) -> str | None:
    candidates = list(islice(wordchain_bot_candidates(last_syllable, used), 4000))
    if not candidates:
        return None
    if random.random() < 0.08:   # 가끔은 상대가 거의 못 잇는 단어를 알아채고 내요.
        sharp = [w for w in candidates[:40] if _wordchain_tier(w) <= 2 and wordchain_opp_count(w, used) <= 3]
        if sharp:
            return random.choice(sharp)
    plain = [w for w in candidates if _wordchain_tier(w) <= 2] or candidates   # 낯선 긴 단어는 피해요.
    low = int(len(plain) * 0.25)
    high = max(low + 3, int(len(plain) * 0.75))
    pool = plain[low:high] or plain
    common = [w for w in pool if w in WORDCHAIN_COMMON_SET]
    return random.choice(common if common and random.random() < 0.6 else pool)


def wordchain_choose_hard(last_syllable: str, used: set[str]) -> str | None:
    candidates: list[str] = []
    for word in wordchain_bot_candidates(last_syllable, used):
        if len(candidates) >= 80 and wordchain_end_count(word[-1]) > WORDCHAIN_SEARCH_MAX_REPLIES:
            break
        candidates.append(word)
        if len(candidates) >= 3000:
            break
    if not candidates:
        return None
    scored = sorted(((wordchain_opp_count(w, used), w) for w in candidates), key=lambda t: t[0])
    # 1) 상대가 이을 수 없는 한방 단어 (낯설지 않은 단어를 먼저 써요)
    kills = [w for n, w in scored if n == 0]
    odd_kill: str | None = None
    if kills:
        pick = _wordchain_prefer_familiar(kills)
        if _wordchain_tier(pick) <= 2:
            return pick
        odd_kill = pick   # 너무 낯선 단어뿐이면, 더 자연스러운 필승 수가 없을 때만 써요.
    # 2) 몇 수 앞까지 반드시 이기는 길이 있는 단어
    budget = [WORDCHAIN_SEARCH_BUDGET]
    wins: list[str] = []
    for n, word in scored:
        if n == 0:
            continue
        if n > WORDCHAIN_SEARCH_MAX_REPLIES or budget[0] <= 0 or len(wins) >= 4:
            break
        if _wordchain_tier(word) > 2:
            continue
        used_after = used | {word}
        replies = wordchain_opp_replies(word, used)
        if all(wordchain_forced_win(r[-1], used_after | {r}, WORDCHAIN_SEARCH_DEPTH - 1, budget) for r in replies):
            wins.append(word)
    if wins:
        return _wordchain_prefer_familiar(wins)
    if odd_kill is not None:
        return odd_kill
    # 3) 없으면, 상대가 이을 단어가 적고 상대가 이은 뒤에도 우사기가 막히지 않는 단어
    costs: list[tuple[float, str]] = []
    for n, word in [t for t in scored if _wordchain_tier(t[1]) <= 2][:14] or scored[:14]:
        cost = float(n)
        if n <= 40:
            used_after = used | {word}
            stuck = sum(
                1 for r in wordchain_opp_replies(word, used)
                if next(wordchain_bot_candidates(r[-1], used_after | {r}), None) is None
            )
            cost += 3.0 * stuck
        cost += 0.6 * _wordchain_tier(word)
        costs.append((cost + random.random() * 0.8, word))
    costs.sort()
    return costs[0][1]


def wordchain_choose_word(last_syllable: str, used: set[str], difficulty: str = WORDCHAIN_BET_DIFFICULTY) -> str | None:
    """앞 단어의 마지막 글자로 시작하는 단어 중 난이도에 맞는 것을 골라요. 떠올리지 못하면 None."""
    config = WORDCHAIN_DIFFICULTIES.get(difficulty) or WORDCHAIN_DIFFICULTIES[WORDCHAIN_BET_DIFFICULTY]
    if random.random() < config["give_up"]:
        return None
    level = config["level"]
    if level == "easy":
        return wordchain_choose_easy(last_syllable, used)
    if level == "medium":
        return wordchain_choose_medium(last_syllable, used)
    return wordchain_choose_hard(last_syllable, used)


# 무베팅 연습 전용 방어 단어 색인입니다.
# 끄투 사전의 일반 명사 중 6글자 이하이고, 끝 글자에서 이어 갈 후보가
# 충분히 많은 단어를 모아 초보자가 어려운 글자를 받아도 봇이 쉽게 막히지 않게 해요.
WORDCHAIN_PRACTICE_DEFENSE_MIN_REPLIES = 20
WORDCHAIN_PRACTICE_DEFENSE_INDEX: dict[str, list[str]] = {}


def build_wordchain_practice_defense_index() -> None:
    WORDCHAIN_PRACTICE_DEFENSE_INDEX.clear()
    for first_syllable, source_words in WORDCHAIN_SMART_INDEX.items():
        defense_words = [
            word for word in source_words
            if 2 <= len(word) <= 6
            and _wordchain_playable(word)
            and wordchain_end_count(word[-1]) >= WORDCHAIN_PRACTICE_DEFENSE_MIN_REPLIES
        ]
        # 흔한 단어를 앞에 두고, 같은 친숙도에서는 다음 사람이 선택할 수 있는 단어가 많은 순서예요.
        random.shuffle(defense_words)
        defense_words.sort(
            key=lambda word: (
                _wordchain_tier(word),
                -wordchain_end_count(word[-1]),
                len(word),
            )
        )
        if defense_words:
            WORDCHAIN_PRACTICE_DEFENSE_INDEX[first_syllable] = defense_words


build_wordchain_practice_defense_index()


def wordchain_choose_practice_defense(last_syllable: str, used: set[str]) -> str | None:
    """연습 중 기존 쉬운 단어 후보가 없을 때 넓은 명사 사전에서 방어 단어를 찾아요."""
    candidates: list[str] = []
    for syllable in wordchain_start_options(last_syllable):
        candidates.extend(
            word for word in WORDCHAIN_PRACTICE_DEFENSE_INDEX.get(syllable, ())
            if word not in used
        )
    if not candidates:
        return None

    best_tier = min(_wordchain_tier(word) for word in candidates)
    familiar = [word for word in candidates if _wordchain_tier(word) == best_tier]
    # 무작위성을 조금 남기되, 끝 글자에서 이어 갈 선택지가 많은 단어를 우선해요.
    familiar.sort(key=lambda word: (-wordchain_end_count(word[-1]), len(word)))
    return random.choice(familiar[: min(40, len(familiar))])


def wordchain_choose_practice_word(
    last_syllable: str, used: set[str], difficulty: str
) -> str | None:
    """무베팅 연습에서는 기존 난이도를 유지하고, 막힐 때만 방어 사전을 더 찾아요."""
    config = WORDCHAIN_DIFFICULTIES.get(difficulty) or WORDCHAIN_DIFFICULTIES[WORDCHAIN_BET_DIFFICULTY]
    if random.random() < config["give_up"]:
        return None

    level = config["level"]
    if level == "easy":
        word = wordchain_choose_easy(last_syllable, used)
        # 쉬움 연습에서는 다음 사람이 이어 갈 수 있는 선택지가 적은 단어 대신 방어 단어를 우선해요.
        if word is not None and wordchain_end_count(word[-1]) >= WORDCHAIN_PRACTICE_DEFENSE_MIN_REPLIES:
            return word
        return wordchain_choose_practice_defense(last_syllable, used) or word
    if level == "medium":
        word = wordchain_choose_medium(last_syllable, used)
    else:
        word = wordchain_choose_hard(last_syllable, used)

    return word if word is not None else wordchain_choose_practice_defense(last_syllable, used)


WORDCHAIN_GAMES: dict[int, "WordChainGame"] = {}          # 스레드 ID -> 게임 (한 사람이 여러 판을 동시에 할 수 있어요)
WORDCHAIN_TABLE_READY = False
WORDCHAIN_RECOVERED = False


async def ensure_wordchain_table() -> None:
    """진행 중인 끝말잇기를 기록해 두는 표예요. 봇이 갑자기 꺼져도 베팅액을 돌려주기 위해 써요."""
    global WORDCHAIN_TABLE_READY
    assert DB is not None
    if WORDCHAIN_TABLE_READY:
        return
    await DB.execute(
        """
        CREATE TABLE IF NOT EXISTS wordchain_games (
            thread_id INTEGER PRIMARY KEY,
            guild_id INTEGER NOT NULL,
            p1_id INTEGER NOT NULL,
            p2_id INTEGER NOT NULL,
            bet INTEGER NOT NULL,
            p2_paid INTEGER NOT NULL
        )
        """
    )
    await DB.commit()
    WORDCHAIN_TABLE_READY = True


async def close_wordchain_thread(thread: discord.Thread, delay: float) -> None:
    """끝난 끝말잇기 스레드를 잠시 뒤에 삭제해요. (삭제하려면 봇에게 '스레드 관리' 권한이 필요해요)"""
    await asyncio.sleep(delay)
    try:
        await thread.delete(reason="끝말잇기 종료")
        return
    except discord.NotFound:
        return   # 이미 지워졌어요.
    except (discord.Forbidden, discord.HTTPException) as exc:
        print(f"끝말잇기 스레드 삭제 실패 ({thread.id}) - 봇에게 '스레드 관리' 권한이 있는지 확인해 주세요: {exc!r}")
    # 삭제 권한이 없을 때만 대신 잠가 둬요.
    try:
        await thread.edit(archived=True, locked=True, reason="끝말잇기 종료")
    except (discord.Forbidden, discord.HTTPException):
        try:
            await thread.edit(archived=True, reason="끝말잇기 종료")
        except (discord.Forbidden, discord.HTTPException):
            pass


class WordChainGame:
    """끝말잇기 한 판. 신청(pending) → 시작 준비(starting) → 진행(active) → 종료(done) 순서로 진행돼요."""

    def __init__(
        self, thread: discord.Thread, guild_id: int, challenger_id: int,
        opponent_id: int | None, bet: int,
        practice: bool = False, difficulty: str = WORDCHAIN_BET_DIFFICULTY,
    ) -> None:
        self.thread = thread
        self.guild_id = guild_id
        self.p1_id = challenger_id
        self.vs_bot = opponent_id is None
        self.bot_id = bot.user.id if bot.user else 0
        self.p2_id = self.bot_id if opponent_id is None else opponent_id
        self.bet = bet
        self.practice = practice            # True 면 엔을 걸지 않는 연습 판이에요.
        self.difficulty = difficulty        # 우사기의 난이도
        self.state = "pending"
        self.used: set[str] = set()
        self.last_word: str | None = None
        self.start_syllable = (
            wordchain_choose_practice_start_syllable()
            if self.practice else wordchain_choose_start_syllable()
        )
        self.current_id = challenger_id
        self.turn_token = 0
        self.deadline = 0.0
        self.timer: asyncio.Task | None = None
        self.lock = asyncio.Lock()
        self.checking = False   # 사전 확인 중에는 같은 사람의 추가 메시지를 받지 않아요.
        self.prompt_head = ""                      # "OO님 차례예요!" 안내 문구
        self.prompt_msg: discord.Message | None = None   # 남은 시간을 계속 고쳐 쓰는 안내 메시지

    # ---------- 기본 도우미 ----------
    @property
    def participant_ids(self) -> set[int]:
        return {self.p1_id} if self.vs_bot else {self.p1_id, self.p2_id}

    def mention(self, user_id: int) -> str:
        return f"<@{user_id}>"

    async def say(self, **kwargs) -> discord.Message | None:
        try:
            return await self.thread.send(allowed_mentions=discord.AllowedMentions.none(), **kwargs)
        except (discord.Forbidden, discord.HTTPException) as exc:
            print(f"끝말잇기 메시지 전송 실패 ({self.thread.id}): {exc!r}")
            return None

    def register(self) -> None:
        WORDCHAIN_GAMES[self.thread.id] = self

    def unregister(self) -> None:
        WORDCHAIN_GAMES.pop(self.thread.id, None)

    # ---------- 베팅액 ----------
    async def escrow(self) -> str | None:
        """참여자의 베팅액을 먼저 걸어 둬요. 실패하면 이유를 돌려줘요."""
        if not await try_spend_coins(self.guild_id, self.p1_id, self.bet):
            return f"{self.mention(self.p1_id)}님의 엔이 부족해서 끝말잇기가 취소됐어요."
        if not self.vs_bot and not await try_spend_coins(self.guild_id, self.p2_id, self.bet):
            await add_coins(self.guild_id, self.p1_id, self.bet)
            return f"{self.mention(self.p2_id)}님의 엔이 부족해서 끝말잇기가 취소됐어요."
        return None

    async def forget_db_row(self) -> None:
        assert DB is not None
        await DB.execute("DELETE FROM wordchain_games WHERE thread_id=?", (self.thread.id,))
        await DB.commit()

    # ---------- 시작/취소 ----------
    async def activate(self) -> None:
        if not self.practice:
            assert DB is not None
            await ensure_wordchain_table()
            await DB.execute(
                "INSERT OR REPLACE INTO wordchain_games (thread_id, guild_id, p1_id, p2_id, bet, p2_paid) VALUES (?, ?, ?, ?, ?, ?)",
                (self.thread.id, self.guild_id, self.p1_id, self.p2_id, self.bet, 0 if self.vs_bot else 1),
            )
            await DB.commit()
        self.state = "active"
        if self.practice:
            title = f"🔤 끝말잇기 연습 시작! ({self.difficulty})"
            head = f"{self.mention(self.p1_id)} vs 우사기\n엔을 걸지 않는 연습 판이라 져도 잃는 게 없어요.\n\n"
        else:
            opponent = "우사기" if self.vs_bot else self.mention(self.p2_id)
            title = "🔤 끝말잇기 시작!"
            head = (
                f"{self.mention(self.p1_id)} vs {opponent}\n"
                f"베팅액 **{self.bet:,}엔** · 이기면 **{self.bet * 2:,}엔**을 가져가요.\n\n"
            )
        start_examples = wordchain_start_examples(self.start_syllable) if self.practice else []
        start_example_text = f" (예: {', '.join(start_examples)})" if start_examples else ""
        embed = make_embed(
            title,
            f"{head}"
            f"• 첫 단어는 **{self.start_syllable}**(으)로 시작하고, 이후에는 앞 단어의 마지막 글자로 이어 가요.{start_example_text} (두음법칙 가능: 리→이 등)\n"
            "• 첫 턴에는 상대가 이을 수 없는 한방 단어를 쓸 수 없어요.\n"
            "• 2글자 이상, 이미 나온 단어는 쓸 수 없어요.\n"
            f"• **{WORDCHAIN_TURN_SECONDS}초** 안에 다음 단어를 보내지 않으면 패배예요.\n"
            "• 참여자가 아닌 사람이 이 스레드에 채팅하면 바로 삭제돼요.\n"
            f"{wordchain_rule_text()}",
            discord.Color.blurple(),
        )
        await self.say(embed=embed)
        self.start_timer()      # 첫 차례도 제한 시간이 흘러가요.
        await self.prompt_turn()

    async def cancel(self, reason: str, announce: bool = True) -> None:
        if self.state not in ("pending", "starting"):
            return
        self.state = "done"
        self.unregister()
        if reason:
            if announce:
                await self.say(content=f"🚫 {reason}")
        asyncio.create_task(close_wordchain_thread(self.thread, 3))

    # ---------- 차례/타이머 ----------
    def cancel_timer(self) -> None:
        if self.timer is not None and self.timer is not asyncio.current_task():
            self.timer.cancel()
        self.timer = None

    def start_timer(self) -> None:
        self.cancel_timer()
        self.turn_token += 1
        token = self.turn_token
        self.deadline = time.time() + WORDCHAIN_TURN_SECONDS
        self.timer = asyncio.create_task(self.timeout_after(token))

    async def timeout_after(self, token: int) -> None:
        try:
            while True:
                remaining = self.deadline - time.time()
                if remaining <= 0:
                    break
                await asyncio.sleep(min(WORDCHAIN_COUNTDOWN_STEP, remaining))
                if self.state != "active" or token != self.turn_token:
                    return
                if self.deadline - time.time() > 0.5:
                    asyncio.create_task(self.refresh_prompt(token))   # 남은 시간을 고쳐 써요.
        except asyncio.CancelledError:
            return
        if self.state == "active" and token == self.turn_token:
            await self.finish(
                self.current_id,
                f"{self.mention(self.current_id)}님이 {WORDCHAIN_TURN_SECONDS}초 안에 단어를 보내지 못했어요.",
            )

    def prompt_content(self, remaining: float) -> str:
        """남은 시간을 글자로 직접 보여 줘요. (디스코드 시간 표시가 안 보이는 기기에서도 보여요)"""
        seconds = max(0, math.ceil(remaining))
        filled = max(0, min(10, round(seconds * 10 / WORDCHAIN_TURN_SECONDS)))
        return f"{self.prompt_head}\n⏰ 남은 시간 **{seconds}초** {'▰' * filled}{'▱' * (10 - filled)}"

    async def refresh_prompt(self, token: int) -> None:
        message = self.prompt_msg
        if message is None or self.state != "active" or token != self.turn_token:
            return
        remaining = self.deadline - time.time()
        if remaining <= 0:
            return
        try:
            await message.edit(content=self.prompt_content(remaining), allowed_mentions=discord.AllowedMentions.none())
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            pass

    def discard_prompt(self) -> None:
        """지난 차례의 안내 메시지는 지워서 스레드를 깔끔하게 유지해요."""
        message, self.prompt_msg = self.prompt_msg, None
        if message is not None:
            asyncio.create_task(self._delete_quietly(message))

    @staticmethod
    async def _delete_quietly(message: discord.Message) -> None:
        try:
            await message.delete()
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            pass

    async def prompt_turn(self) -> None:
        if self.state != "active" or self.current_id == self.bot_id:
            return
        if self.last_word is None:
            examples = wordchain_start_examples(self.start_syllable) if self.practice else []
            example_text = f" (예: {', '.join(examples)})" if examples else ""
            hint = f"**{self.start_syllable}**(으)로 시작하는 단어를 보내 주세요!{example_text}"
        else:
            starts = "/".join(wordchain_start_options(self.last_word[-1]))
            hint = f"**{starts}**(으)로 시작하는 단어를 보내 주세요!"
        self.prompt_head = f"{self.mention(self.current_id)}님 차례예요! {hint}"
        token = self.turn_token
        message = await self.say(content=self.prompt_content(self.deadline - time.time()))
        if message is not None:
            if self.state == "active" and token == self.turn_token:
                self.prompt_msg = message
            else:
                asyncio.create_task(self._delete_quietly(message))

    def check_word(self, word: str) -> str | None:
        """단어를 쓸 수 없으면 이유를, 쓸 수 있으면 None을 돌려줘요."""
        if len(word) < 2:
            return "2글자 이상의 단어를 보내 주세요."
        if self.last_word is None:
            if not word.startswith(self.start_syllable):
                examples = wordchain_start_examples(self.start_syllable) if self.practice else []
                example_text = f" (예: {', '.join(examples)})" if examples else ""
                return f"**{self.start_syllable}**(으)로 시작하는 단어를 보내 주세요.{example_text}"
        else:
            options = wordchain_start_options(self.last_word[-1])
            if word[0] not in options:
                return f"**{'/'.join(options)}**(으)로 시작하는 단어를 보내 주세요."
        if word in self.used:
            return "이미 나온 단어예요."
        problem = wordchain_local_problem(word)
        if problem is not None:
            return problem
        # 온라인 사전에서 새로 확인된 단어는 학습 후 다시 검사할 때 이 조건에 들어와요.
        if (
            not self.used
            and word in WORDCHAIN_ALL_INDEX.get(word[0], ())
            and not wordchain_opp_replies(word, set())
        ):
            return "첫 턴에는 상대가 이을 수 없는 한방 단어를 사용할 수 없어요. 다른 단어를 보내 주세요."
        return None

    def accept_word(self, word: str, player_id: int) -> None:
        """단어를 받아들이고 차례를 넘겨요. (기다리는 일 없이 바로 처리돼요)"""
        self.discard_prompt()
        self.used.add(word)
        self.last_word = word
        self.current_id = self.p2_id if player_id == self.p1_id else self.p1_id
        if self.current_id == self.bot_id and self.vs_bot:
            self.cancel_timer()
            self.turn_token += 1
        else:
            self.start_timer()

    # ---------- 메시지 처리 ----------
    async def handle_word(self, message: discord.Message) -> None:
        word = message.content.strip()
        if not WORDCHAIN_WORD_RE.fullmatch(word):
            return   # 한글 단어가 아닌 일반 채팅은 단어로 보지 않아요.
        need_lookup = False
        async with self.lock:
            if self.state != "active" or self.current_id != message.author.id or self.checking:
                return
            problem = self.check_word(word)
            if problem is None:
                if wordchain_is_known(word):
                    self.accept_word(word, message.author.id)
                else:
                    need_lookup = True      # 사전에 없는 단어는 표준국어대사전으로 한 번 더 확인해요.
                    self.checking = True
        if need_lookup:
            try:
                try:
                    problem = await wordchain_validate(word)
                except Exception as exc:  # noqa: BLE001 - 사전 확인이 고장 나도 게임은 계속돼야 해요.
                    print(f"끝말잇기 단어 확인 오류: {exc!r}")
                    problem = None
                async with self.lock:
                    if self.state != "active" or self.current_id != message.author.id:
                        return
                    if problem is None:
                        problem = self.check_word(word)   # 기다리는 사이 바뀐 것이 없는지 다시 확인해요.
                        if problem is None:
                            self.accept_word(word, message.author.id)
            finally:
                self.checking = False
        if problem is not None:
            # 스티커(반응)는 달지 않고, 이유만 짧게 알려 줘요.
            try:
                await message.reply(problem, mention_author=False, delete_after=8)
            except (discord.Forbidden, discord.HTTPException):
                pass
            return
        if self.vs_bot and self.current_id == self.bot_id:
            asyncio.create_task(self.bot_move())
        else:
            await self.prompt_turn()

    async def bot_move(self) -> None:
        config = WORDCHAIN_DIFFICULTIES.get(self.difficulty) or WORDCHAIN_DIFFICULTIES[WORDCHAIN_BET_DIFFICULTY]
        await asyncio.sleep(random.uniform(*config["delay"]))
        word = None
        async with self.lock:
            if self.state != "active" or self.current_id != self.bot_id or self.last_word is None:
                return
            last = self.last_word
            # 수를 고르는 계산은 다른 게임이 멈추지 않게 따로 돌려요.
            # 방어 단어 확장은 엔을 걸지 않는 연습 모드에만 적용해요.
            if self.practice:
                word = await asyncio.to_thread(
                    wordchain_choose_practice_word, last[-1], set(self.used), self.difficulty
                )
            else:
                word = await asyncio.to_thread(
                    wordchain_choose_word, last[-1], set(self.used), self.difficulty
                )
            if word is not None:
                self.accept_word(word, self.bot_id)
        if word is None:
            await self.finish(
                self.bot_id,
                f"우사기가 **{'/'.join(wordchain_start_options(last[-1]))}**(으)로 시작하는 단어를 떠올리지 못했어요.",
            )
            return
        await self.say(content=f"🐰 우사기: **{word}**")
        await self.prompt_turn()

    # ---------- 종료 ----------
    async def finish(self, loser_id: int, reason: str) -> None:
        if self.state != "active":
            return
        self.state = "done"      # 먼저 표시해서 같은 판이 두 번 정산되지 않게 해요.
        self.cancel_timer()
        self.prompt_msg = None
        winner_id = self.p2_id if loser_id == self.p1_id else self.p1_id
        winner_is_human = winner_id != self.bot_id
        if not self.practice:
            try:
                if winner_is_human:
                    await add_coins(self.guild_id, winner_id, self.bet * 2)
            finally:
                self.unregister()
                try:
                    await self.forget_db_row()
                except Exception as exc:  # noqa: BLE001 - 기록 삭제 실패가 정산을 막으면 안 돼요.
                    print(f"끝말잇기 기록 삭제 실패 ({self.thread.id}): {exc!r}")
        else:
            self.unregister()
        winner_text = self.mention(winner_id) if winner_is_human else "우사기"
        loser_text = self.mention(loser_id) if loser_id != self.bot_id else "우사기"
        if self.practice:
            money = "연습 판이라 엔은 오가지 않았어요."
            title = f"🏁 끝말잇기 연습 종료 ({self.difficulty})"
        elif winner_is_human:
            money = f"{winner_text}님이 **{self.bet * 2:,}엔**을 가져가요! (베팅액 {self.bet:,}엔)"
            title = "🏁 끝말잇기 종료"
        else:
            money = f"{loser_text}님이 베팅액 **{self.bet:,}엔**을 잃었어요."
            title = "🏁 끝말잇기 종료"
        embed = make_embed(
            title,
            f"{reason}\n\n🏆 승리: {winner_text}\n💥 패배: {loser_text}\n{money}\n"
            f"주고받은 단어: {len(self.used)}개\n\n"
            "이 스레드는 곧 삭제돼요.",
            discord.Color.gold(),
        )
        await self.say(embed=embed)
        asyncio.create_task(close_wordchain_thread(self.thread, 3))


class WordChainInviteView(discord.ui.View):
    def __init__(self, game: WordChainGame) -> None:
        super().__init__(timeout=WORDCHAIN_ACCEPT_SECONDS)
        self.game = game
        self.message: discord.Message | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.game.p2_id:
            await interaction.response.send_message("신청을 받은 사람만 선택할 수 있어요.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="수락", style=discord.ButtonStyle.success, emoji="✅")
    async def accept_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        game = self.game
        if game.state != "pending":
            await interaction.response.send_message("이미 끝난 신청이에요.", ephemeral=True)
            return
        game.state = "starting"
        self.stop()
        problem = await game.escrow()
        if problem is not None:
            await interaction.response.edit_message(
                embed=make_embed("🚫 끝말잇기 취소", problem, discord.Color.red()), view=None,
            )
            await game.cancel(problem, announce=False)
            return
        await interaction.response.edit_message(
            embed=make_embed("✅ 신청 수락", "베팅액을 걸고 끝말잇기를 시작해요!", discord.Color.green()), view=None,
        )
        await game.activate()

    @discord.ui.button(label="거절", style=discord.ButtonStyle.danger, emoji="✖️")
    async def decline_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        game = self.game
        if game.state != "pending":
            await interaction.response.send_message("이미 끝난 신청이에요.", ephemeral=True)
            return
        self.stop()
        await interaction.response.edit_message(
            embed=make_embed("🚫 신청 거절", f"{game.mention(game.p2_id)}님이 끝말잇기를 거절했어요.", discord.Color.red()),
            view=None,
        )
        await game.cancel(f"{game.mention(game.p2_id)}님이 신청을 거절했어요.", announce=False)

    async def on_timeout(self) -> None:
        if self.game.state == "pending":
            await self.game.cancel(f"{WORDCHAIN_ACCEPT_SECONDS}초 안에 수락하지 않아 신청이 취소됐어요.")
            if self.message is not None:
                try:
                    await self.message.edit(view=None)
                except discord.HTTPException:
                    pass


async def create_wordchain_thread(
    interaction: discord.Interaction, channel: discord.TextChannel, name: str,
) -> discord.Thread | None:
    """끝말잇기용 공개 스레드를 만들어요. 실패하면 안내 메시지를 보내고 None을 돌려줘요."""
    try:
        return await channel.create_thread(
            name=name[:100],
            type=discord.ChannelType.public_thread,
            auto_archive_duration=60,
            reason="끝말잇기 게임",
        )
    except (discord.Forbidden, discord.HTTPException) as exc:
        print(f"끝말잇기 스레드 생성 실패: {exc!r}")
        await interaction.followup.send(
            "스레드를 만들지 못했어요. 봇에게 '공개 스레드 만들기' 권한이 있는지 확인해 주세요.", ephemeral=True,
        )
        return None


@bot.tree.command(name="끝말잇기", description="엔을 걸고 끝말잇기를 해요.")
@app_commands.describe(
    user="끝말잇기를 할 상대",
    amount=f"베팅액을 입력해 주세요. (최소 {MIN_BET:,}엔)",
)
@app_commands.rename(user="유저", amount="베팅액")
@app_commands.guild_only()
async def slash_wordchain(
    interaction: discord.Interaction,
    user: discord.Member,
    amount: app_commands.Range[int, MIN_BET],
) -> None:
    if await reject_if_cannot_bet(interaction, amount):
        return
    assert interaction.guild is not None and isinstance(interaction.user, discord.Member)
    guild_id = interaction.guild.id
    author = interaction.user
    channel = interaction.channel
    if not isinstance(channel, discord.TextChannel):
        await interaction.response.send_message(
            "스레드 안이 아닌 일반 텍스트 채널에서 사용해 주세요.", ephemeral=True,
        )
        return
    vs_bot = user.bot
    if not vs_bot and user.id == author.id:
        await interaction.response.send_message("자기 자신과는 끝말잇기를 할 수 없어요.", ephemeral=True)
        return
    if not vs_bot and await get_coins(guild_id, user.id) < amount:
        await interaction.response.send_message(
            f"{user.display_name}님의 엔이 부족해서 **{amount:,}엔**을 걸 수 없어요.", ephemeral=True,
        )
        return

    await interaction.response.defer()
    opponent_name = "우사기" if vs_bot else user.display_name
    thread = await create_wordchain_thread(
        interaction, channel, f"끝말잇기 {author.display_name} vs {opponent_name}",
    )
    if thread is None:
        return

    game = WordChainGame(thread, guild_id, author.id, None if vs_bot else user.id, amount)
    game.register()
    for member in ([author] if vs_bot else [author, user]):
        try:
            await thread.add_user(member)
        except (discord.Forbidden, discord.HTTPException):
            pass

    if vs_bot:
        await interaction.followup.send(
            f"🔤 {author.mention}님이 우사기와 **{amount:,}엔**을 걸고 끝말잇기를 시작해요! → {thread.mention}",
            allowed_mentions=discord.AllowedMentions.none(),
        )
        problem = await game.escrow()
        if problem is not None:
            await game.say(content=f"🚫 {problem}")
            await game.cancel(problem, announce=False)
            return
        await game.activate()
        return

    await interaction.followup.send(
        f"🔤 {author.mention}님이 {user.mention}님에게 **{amount:,}엔**을 걸고 끝말잇기를 신청했어요! → {thread.mention}",
        allowed_mentions=discord.AllowedMentions(users=[user]),
    )
    view = WordChainInviteView(game)
    try:
        view.message = await thread.send(
            content=user.mention,
            embed=make_embed(
                "🔤 끝말잇기 신청",
                f"{author.mention}님이 {user.mention}님에게 끝말잇기를 신청했어요!\n"
                f"베팅액 **{amount:,}엔** · 이긴 사람이 **{amount * 2:,}엔**을 가져가요.\n"
                f"수락하면 두 사람 모두 {amount:,}엔씩 걸려요. {WORDCHAIN_ACCEPT_SECONDS}초 안에 선택해 주세요.",
                discord.Color.blurple(),
            ),
            view=view,
            allowed_mentions=discord.AllowedMentions(users=[user]),
        )
    except (discord.Forbidden, discord.HTTPException) as exc:
        print(f"끝말잇기 신청 메시지 전송 실패: {exc!r}")
        await game.cancel("신청 메시지를 보내지 못했어요.", announce=False)


@bot.tree.command(name="끝말잇기연습", description="엔을 걸지 않고 우사기와 끝말잇기를 연습해요.")
@app_commands.describe(difficulty="우사기의 난이도를 골라 주세요.")
@app_commands.rename(difficulty="난이도")
@app_commands.choices(
    difficulty=[
        app_commands.Choice(name="쉬움", value="쉬움"),
        app_commands.Choice(name="중간", value="중간"),
        app_commands.Choice(name="어려움", value="어려움"),
    ]
)
@app_commands.guild_only()
async def slash_wordchain_practice(
    interaction: discord.Interaction,
    difficulty: app_commands.Choice[str],
) -> None:
    assert interaction.guild is not None and isinstance(interaction.user, discord.Member)
    author = interaction.user
    channel = interaction.channel
    if not isinstance(channel, discord.TextChannel):
        await interaction.response.send_message(
            "스레드 안이 아닌 일반 텍스트 채널에서 사용해 주세요.", ephemeral=True,
        )
        return
    await interaction.response.defer()
    thread = await create_wordchain_thread(
        interaction, channel, f"끝말잇기 연습({difficulty.value}) {author.display_name}",
    )
    if thread is None:
        return
    game = WordChainGame(
        thread, interaction.guild.id, author.id, None, 0, practice=True, difficulty=difficulty.value,
    )
    game.register()
    try:
        await thread.add_user(author)
    except (discord.Forbidden, discord.HTTPException):
        pass
    await interaction.followup.send(
        f"🔤 {author.mention}님이 우사기와 끝말잇기 연습을 시작해요! (난이도: **{difficulty.value}**) → {thread.mention}",
        allowed_mentions=discord.AllowedMentions.none(),
    )
    await game.activate()


@bot.listen("on_message")
async def wordchain_on_message(message: discord.Message) -> None:
    """끝말잇기 스레드에서 참여자가 아닌 사람의 채팅은 지우고, 참여자의 단어는 게임에 반영해요."""
    if message.guild is None or message.author.bot:
        return
    game = WORDCHAIN_GAMES.get(message.channel.id)
    if game is None:
        return
    if message.author.id not in game.participant_ids:
        try:
            await message.delete()
        except (discord.Forbidden, discord.HTTPException) as exc:
            print(f"끝말잇기 스레드 메시지 삭제 실패 (메시지 관리 권한 필요): {exc!r}")
        return
    if game.state == "active":
        await game.handle_word(message)


@bot.listen("on_ready")
async def wordchain_recover_on_ready() -> None:
    """봇이 꺼지면서 끝난 끝말잇기가 있다면 걸려 있던 베팅액을 돌려줘요. (봇을 켤 때 한 번만)"""
    global WORDCHAIN_RECOVERED
    if WORDCHAIN_RECOVERED or DB is None:
        return
    WORDCHAIN_RECOVERED = True
    await ensure_wordchain_table()
    async with DB.execute("SELECT thread_id, guild_id, p1_id, p2_id, bet, p2_paid FROM wordchain_games") as cursor:
        rows = await cursor.fetchall()
    for row in rows:
        await add_coins(int(row["guild_id"]), int(row["p1_id"]), int(row["bet"]))
        if int(row["p2_paid"]):
            await add_coins(int(row["guild_id"]), int(row["p2_id"]), int(row["bet"]))
        thread = bot.get_channel(int(row["thread_id"]))
        if isinstance(thread, discord.Thread):
            try:
                await thread.send("봇이 재시작되어 이 끝말잇기는 취소됐어요. 걸었던 엔은 모두 돌려 드렸어요.")
            except (discord.Forbidden, discord.HTTPException):
                pass
            asyncio.create_task(close_wordchain_thread(thread, 3))
    if rows:
        await DB.execute("DELETE FROM wordchain_games")
        await DB.commit()
        print(f"진행 중이던 끝말잇기 {len(rows)}판의 베팅액을 돌려줬어요.")


_WORDCHAIN_DICT_CHECKED = False


@bot.listen("on_ready")
async def wordchain_dict_selftest_on_ready() -> None:
    """봇을 켤 때 한 번, 표준국어대사전 연결이 되는지 확인해서 콘솔에 알려줘요."""
    global _WORDCHAIN_DICT_CHECKED
    if _WORDCHAIN_DICT_CHECKED:
        return
    _WORDCHAIN_DICT_CHECKED = True
    if not STDICT_API_KEY:
        print("[끝말잇기] STDICT_API_KEY가 없어 사전 검사 없이 간단 검사만 해요. (.env에 키를 넣으면 이상한 단어를 막을 수 있어요)")
        return
    good, bad = await wordchain_dict_lookup("사과"), await wordchain_dict_lookup("퀴쿼튀")
    if good is True and bad is False:
        print("[끝말잇기] 표준국어대사전 연결 확인 완료 ✅")
    else:
        print(f"[끝말잇기] 표준국어대사전 점검 결과가 예상과 달라요 (사과={good}, 퀴쿼튀={bad}). 인증키와 응답 형식을 확인해 주세요.")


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


@bot.tree.command(name="정보", description="다른 멤버의 엔, EXP, 레벨, 출석 기록을 확인해요.")
@app_commands.describe(user="정보를 확인할 멤버")
@app_commands.rename(user="유저")
@app_commands.guild_only()
async def slash_user_info(interaction: discord.Interaction, user: discord.Member) -> None:
    if interaction.guild is None:
        await interaction.response.send_message("서버에서만 사용할 수 있는 기능이에요.", ephemeral=True)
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
    embed.add_field(name="🛒 상점 · 송금", value="`/상점` — 엔으로 역할이나 EXP를 사요.\n`/송금하기` — 다른 멤버에게 엔을 보내요.", inline=False)
    embed.add_field(
        name="🎰 엔 내기",
        value=f"`/도박` `/올인` `/가위바위보` `/홀짝` `/끝말잇기` — 엔을 걸고 이기면 두 배! (최소 {MIN_BET:,}엔)\n`/끝말잇기연습` — 엔 없이 우사기와 연습해요. (쉬움/중간/어려움)",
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
