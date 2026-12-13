from __future__ import annotations

import asyncio
import json
import os
import random
import re
import shutil
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen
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
KOREAN_DICT_API_KEY = os.getenv("KOREAN_DICT_API_KEY", "").strip()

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
AFFECTION_DB_PATH = resolve_persistent_db_path(
    "AFFECTION_DB_PATH", "affection_data.sqlite3"
)

# 채널·카테고리·역할 ID는 코드에 고정하지 않고 서버별 설정 명령어로 저장합니다.
VOICE_PANEL_DESCRIPTION = "통화방이 필요하신가요? 아래 버튼을 눌러 새 방을 만들 수 있어요."
VOICE_PANEL_READY_GUILDS: set[int] = set()

# Windows에는 시간대 데이터가 없는 경우가 있어서, 없으면 한국 시간(UTC+9)으로 대체합니다.
try:
    KST = ZoneInfo("Asia/Seoul")
except ZoneInfoNotFoundError:
    KST = timezone(timedelta(hours=9))
UTC = timezone.utc

# 우사기야 대화에서 사용하는 우사기 고유의 짧은 외침입니다.
# 호감도 화면에 표시되는 레벨별 대사와는 별도로 유지합니다.
# 기본 대사 목록에서 매번 무작위로 골라 답합니다.
DEFAULT_DIALOGUES = [
    "우나",
    "이야하!",
    "뿌릿",
    "우나야하!",
    "울라~",
    "뿌르릿",
    "야하!!!!!!!",
    "하아?",
    "푸와!",
    "푸루야!",
    "츠츠 우라우라!",
    "우라라야하!",
    "후웅?",
    "야프!",
    "호아?",
    "루루루루루루!",
    "하아—앗!",
    "우~이야!",
    "푸루푸랏!",
    "우루우루우루!",
    "우기잇!",
    "샤아아아 우라라라라쎄!",
]

# 단순 키워드 차단 목록입니다. 필요한 경우 서버 운영자가 직접 추가할 수 있습니다.
# 자동 콘텐츠 심사 시스템은 아니므로 모든 민감한 표현을 완벽하게 걸러내지는 못합니다.
SENSITIVE_WORDS = [
    "자살", "자해", "성폭력", "성관계", "야동", "음란",
    "마약", "폭탄", "살해", "개인정보", "주민등록번호",
    "비밀번호", "계좌번호", "카드번호",
]

# 우사기에게 직접 말을 걸었을 때 호감도를 낮추는 표현들입니다.
# 공백이 섞여도 감지할 수 있도록 메시지에서 공백을 제거한 뒤 비교합니다.
NEGATIVE_AFFECTION_WORDS = [
    "똥", "망해라", "망해", "죽어라", "꺼져", "바보", "멍청",
    "쓰레기", "재수없어", "한심해", "싫어", "짜증나",
    # 아래는 추가한 표현들이에요.
    "닥쳐", "닥치고", "시끄러", "저리가", "꺼지라고", "사라져", "없어져",
    "죽어버려", "죽여버려", "뒈져",
    "멍충", "멍텅구리", "얼간이", "돌대가리", "머저리", "찌질",
    "못생", "못난", "미워", "미운", "밉다", "밉상", "싫다", "싫네", "싫음",
    "재수없다", "한심하", "꼴불견", "꼴보기싫", "역겨", "징그러", "토나와",
    "짱나", "빡쳐", "빡친다", "열받",
    "최악", "별로야", "별로다", "구려", "노잼", "재미없", "형편없", "쓸모없", "실망",
    "말걸지마", "말시키지마", "안놀아", "너랑안놀",
]

EXP_SHOP_ITEMS = [
    (1_000, 100, "100 EXP"),
    (5_000, 500, "500 EXP"),
    (10_000, 1_000, "1,000 EXP"),
]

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


def normalize_learned_text(text: str) -> str:
    """배운 말을 비교할 때 쓰는 정리 함수: 대소문자·반복 공백·끝의 문장부호(.!?)만 무시해요."""
    return re.sub(r"\s+", " ", text).strip().rstrip(" .!?。！？").casefold()


def contains_sensitive(text: str) -> bool:
    compact = re.sub(r"\s+", "", text).casefold()
    return any(word.casefold() in compact for word in SENSITIVE_WORDS)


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
AFFECTION_DB: aiosqlite.Connection | None = None
AFFECTION_LOCK = asyncio.Lock()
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
            usagi_chat_channel_id INTEGER,
            gamble_delay_seconds INTEGER,
            join_log_channel_id INTEGER,
            leave_log_channel_id INTEGER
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
        "usagi_chat_channel_id": "INTEGER",
        "gamble_delay_seconds": "INTEGER",
        "join_log_channel_id": "INTEGER",
        "leave_log_channel_id": "INTEGER",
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
        CREATE TABLE IF NOT EXISTS learned_responses (
            guild_id INTEGER NOT NULL,
            trigger_key TEXT NOT NULL,
            trigger_text TEXT NOT NULL,
            response TEXT NOT NULL,
            teacher_name TEXT NOT NULL,
            teacher_id INTEGER NOT NULL,
            PRIMARY KEY (guild_id, trigger_key)
        )
        """
    )
    # 우사기가 배운 말은 서버 구분 없이 모든 서버에서 공유합니다.
    await DB.execute(
        """
        CREATE TABLE IF NOT EXISTS global_learned_responses (
            trigger_key TEXT PRIMARY KEY,
            trigger_text TEXT NOT NULL,
            response TEXT NOT NULL,
            teacher_name TEXT NOT NULL,
            teacher_id INTEGER NOT NULL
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

    async with DB.execute(
        "SELECT 1 FROM bot_data_migrations WHERE migration_key=?",
        ("global_learned_responses_v1",),
    ) as cursor:
        learned_migration_done = await cursor.fetchone()
    if learned_migration_done is None:
        # 구버전의 서버별 학습 데이터를 전역 테이블로 한 번만 옮깁니다.
        # 동일 단어가 여러 서버에 있으면 guild_id가 작은 기존 기록을 보존합니다.
        await DB.execute(
            """
            INSERT OR IGNORE INTO global_learned_responses
                (trigger_key, trigger_text, response, teacher_name, teacher_id)
            SELECT trigger_key, trigger_text, response, teacher_name, teacher_id
            FROM learned_responses
            ORDER BY guild_id ASC, trigger_key ASC
            """
        )
        await DB.execute(
            "INSERT INTO bot_data_migrations (migration_key, applied_at) VALUES (?, ?)",
            ("global_learned_responses_v1", datetime.now(UTC).isoformat()),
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
    # 우사기와의 호감도는 사용자별로 저장하며 서버와 무관하게 유지됩니다.
    await DB.execute(
        """
        CREATE TABLE IF NOT EXISTS affection (
            user_id INTEGER PRIMARY KEY,
            points INTEGER NOT NULL DEFAULT 0,
            last_change_date TEXT,
            daily_gain_date TEXT,
            daily_gain_count INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    # 기존 DB에도 하루 획득 횟수 필드를 안전하게 추가합니다.
    async with DB.execute("PRAGMA table_info(affection)") as cursor:
        affection_columns = {str(row["name"]) for row in await cursor.fetchall()}
    if "daily_gain_date" not in affection_columns:
        await DB.execute("ALTER TABLE affection ADD COLUMN daily_gain_date TEXT")
    if "daily_gain_count" not in affection_columns:
        await DB.execute(
            "ALTER TABLE affection ADD COLUMN daily_gain_count INTEGER NOT NULL DEFAULT 0"
        )

    # 호감도는 경제/출석 데이터와 별도의 SQLite 파일에 저장합니다.
    # 최초 실행 시 기존 bot_data.sqlite3의 호감도를 한 번만 이전해 기존 점수를 보존합니다.
    global AFFECTION_DB
    affection_file = Path(AFFECTION_DB_PATH)
    affection_file.parent.mkdir(parents=True, exist_ok=True)
    AFFECTION_DB = await aiosqlite.connect(str(affection_file))
    AFFECTION_DB.row_factory = aiosqlite.Row
    await AFFECTION_DB.execute("PRAGMA journal_mode=WAL")
    await AFFECTION_DB.execute(
        """
        CREATE TABLE IF NOT EXISTS affection (
            user_id INTEGER PRIMARY KEY,
            points INTEGER NOT NULL DEFAULT 0,
            last_change_date TEXT,
            daily_gain_date TEXT,
            daily_gain_count INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    await AFFECTION_DB.execute(
        """
        CREATE TABLE IF NOT EXISTS storage_migrations (
            migration_key TEXT PRIMARY KEY,
            applied_at TEXT NOT NULL
        )
        """
    )
    async with AFFECTION_DB.execute(
        "SELECT 1 FROM storage_migrations WHERE migration_key=?",
        ("legacy_affection_v1",),
    ) as cursor:
        affection_migration_done = await cursor.fetchone()
    if affection_migration_done is None:
        async with DB.execute(
            "SELECT user_id, points, last_change_date, daily_gain_date, daily_gain_count FROM affection"
        ) as cursor:
            old_affection_rows = await cursor.fetchall()
        if old_affection_rows:
            await AFFECTION_DB.executemany(
                """
                INSERT OR IGNORE INTO affection
                    (user_id, points, last_change_date, daily_gain_date, daily_gain_count)
                VALUES (?, ?, ?, ?, ?)
                """,
                [
                    (
                        int(row["user_id"]), int(row["points"]),
                        row["last_change_date"], row["daily_gain_date"],
                        int(row["daily_gain_count"] or 0),
                    )
                    for row in old_affection_rows
                ],
            )
        await AFFECTION_DB.execute(
            "INSERT INTO storage_migrations (migration_key, applied_at) VALUES (?, ?)",
            ("legacy_affection_v1", datetime.now(UTC).isoformat()),
        )
    await AFFECTION_DB.commit()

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
    "어떤 일로 찾아주셨나요? 내용을 남겨 주시면 운영진이 확인할게요."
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


async def get_affection_points(user_id: int) -> int:
    """별도 affection_data.sqlite3에 저장된 사용자의 호감도를 반환합니다."""
    assert AFFECTION_DB is not None
    await AFFECTION_DB.execute(
        "INSERT OR IGNORE INTO affection (user_id, points) VALUES (?, 0)",
        (user_id,),
    )
    await AFFECTION_DB.commit()
    async with AFFECTION_DB.execute(
        "SELECT points FROM affection WHERE user_id=?",
        (user_id,),
    ) as cursor:
        row = await cursor.fetchone()
    return max(0, min(100, int(row["points"]))) if row else 0


async def change_affection_daily(user_id: int, is_negative: bool) -> tuple[int, int, bool]:
    """별도 DB에 호감도를 저장합니다. 긍정 대화는 하루 최대 15회 +1입니다."""
    assert AFFECTION_DB is not None
    async with AFFECTION_LOCK:
        today = datetime.now(KST).date().isoformat()
        await AFFECTION_DB.execute(
            "INSERT OR IGNORE INTO affection (user_id, points) VALUES (?, 0)",
            (user_id,),
        )
        async with AFFECTION_DB.execute(
            "SELECT points, daily_gain_date, daily_gain_count FROM affection WHERE user_id=?",
            (user_id,),
        ) as cursor:
            row = await cursor.fetchone()

        old_points = max(0, min(100, int(row["points"])))

        # 부정 표현에 따른 감점은 하루 획득 제한과 별도로 적용합니다.
        if is_negative:
            new_points = max(0, old_points - 1)
            actual_delta = new_points - old_points
            await AFFECTION_DB.execute(
                "UPDATE affection SET points=?, last_change_date=? WHERE user_id=?",
                (new_points, today, user_id),
            )
            await AFFECTION_DB.commit()
            return actual_delta, new_points, True

        gains_today = int(row["daily_gain_count"] or 0) if row["daily_gain_date"] == today else 0
        if gains_today >= 15:
            return 0, old_points, False

        if old_points >= 100:
            return 0, old_points, True

        new_points = min(100, old_points + 1)
        await AFFECTION_DB.execute(
            """UPDATE affection
               SET points=?, last_change_date=?, daily_gain_date=?, daily_gain_count=?
               WHERE user_id=?""",
            (new_points, today, today, gains_today + 1, user_id),
        )
        await AFFECTION_DB.commit()
        return new_points - old_points, new_points, True


def affection_level(points: int) -> tuple[int, str, str, int | None]:
    """호감도 점수를 5단계 관계와 우사기의 대사로 변환합니다."""
    points = max(0, min(100, points))
    if points < 20:
        return 1, "낯선 사람", "푸르르", 20
    if points < 40:
        return 2, "약간 아는 사람", "쓰쓰우라우라!", 40
    if points < 60:
        return 3, "친구", "우라!!", 60
    if points < 80:
        return 4, "친한 친구", "우라!!야하!!", 80
    return 5, "베스트프렌드", "야하—앗!", None


async def increment_stat(table: str, column: str, guild_id: int, user_id: int) -> None:
    """서버별 랭킹 통계를 1 증가시킵니다. 테이블/컬럼은 내부 상수만 전달합니다."""
    assert DB is not None
    allowed = {
        ("bot_usage_stats", "uses"),
        ("chat_stats", "messages"),
        ("quiz_stats", "answered"),
    }
    if (table, column) not in allowed:
        raise ValueError("허용되지 않은 통계 항목입니다.")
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
        raise ValueError("허용되지 않은 랭킹 항목입니다.")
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
            "🎉 {user}님, 레벨 업을 축하합니다!",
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
        "usagi_chat_channel_id": row["usagi_chat_channel_id"],
        "gamble_delay_seconds": row["gamble_delay_seconds"],
        "join_log_channel_id": row["join_log_channel_id"],
        "leave_log_channel_id": row["leave_log_channel_id"],
    }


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
            "\n일부 연동 역할 또는 봇보다 높은 역할은 Discord 권한상 제거할 수 없어 유지했어요."
            if remaining_unmanaged else ""
        )
        await interaction.response.send_message(
            f"✅ 인증이 완료됐어요! {role.mention} 역할을 지급했어요.\n기존 역할도 정리해 뒀어요.{extra_note}",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class UnaBot(commands.Bot):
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
    if not configured_