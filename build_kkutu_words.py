#!/usr/bin/env python3
"""끄투 단어사전(kkutu_words.txt) 만들기.

원작 끄투(JJoriping/KKuTu)의 db.sql 안에 있는 kkutu_ko 표에서 한국어 단어를 뽑아 kkutu_words.txt 로 저장해요.
실행할 때마다 GitHub 에서 가장 최신 db.sql 을 새로 받아오므로, 이 스크립트를 다시 돌리면 단어사전이 최신으로 바뀌어요.

    python build_kkutu_words.py                 # 최신 db.sql 을 내려받아 kkutu_words.txt 를 만들어요.
    python build_kkutu_words.py --sql db.sql    # 이미 받아 둔 db.sql 로 만들어요.
    python build_kkutu_words.py --out 경로.txt   # 저장 위치를 바꿔요.

만들어진 파일 모양
    단어<TAB>b   ← 우사기가 직접 낼 수 있는 일반 명사
    단어         ← 사람이 보내면 받아주는 단어(우사기는 먼저 쓰지 않아요)
"""
from __future__ import annotations

import argparse
import re
import sys
import urllib.request
from pathlib import Path

DB_URL = "https://raw.githubusercontent.com/JJoriping/KKuTu/master/db.sql"
HANGUL = re.compile(r"[가-힣]+")

# kkutu_ko.type 은 뜻마다 품사 번호를 쉼표로 이은 값이에요. (예: "1", "1,1", "0,8")
# 5(동사)·6(형용사)·4(조사 등)·10·12·13·22·24(보조 용언·어미 꼴)·14와 INJEONG(사람이 추가한 말)은 끝말잇기용 명사가 아니라서 빼요.
ALLOWED_TYPES = {"0", "1", "2", "3", "7", "8", "9", "11", "15", "16", "17", "18", "19", "20", "23", "26"}
# 우사기가 직접 낼 수 있는 일반 명사는 품사에 '1'(명사)이 있고, flag 가 0 또는 1 인 단어예요.
BOT_TYPE = "1"
BOT_FLAGS = {0, 1}

# 사용자가 추가 요청한 일상 명사는 사전을 다시 만들어도 유지해요.
MANUAL_NOUN_WORDS = {"마가렛", "마들렛", "마들렌"}


def download(url: str) -> bytes:
    print(f"내려받는 중: {url}")
    request = urllib.request.Request(url, headers={"User-Agent": "usagi-kkutu-builder"})
    with urllib.request.urlopen(request, timeout=300) as response:
        return response.read()


def read_kkutu_ko_rows(text: str) -> list[list[str]]:
    lines = text.split("\n")
    start = next((i for i, line in enumerate(lines) if line.startswith("COPY kkutu_ko ")), None)
    if start is None:
        sys.exit("db.sql 에서 kkutu_ko 표를 찾지 못했어요.")
    rows: list[list[str]] = []
    for line in lines[start + 1:]:
        if line == "\\.":
            break
        rows.append(line.split("\t"))
    return rows


def build(rows: list[list[str]]) -> dict[str, bool]:
    """단어 -> 우사기가 낼 수 있는지 여부."""
    words: dict[str, bool] = {}
    for row in rows:
        if len(row) < 5:
            continue
        word, types, flag = row[0], row[1].split(","), row[4]
        if len(word) < 2 or not HANGUL.fullmatch(word):
            continue
        if not ALLOWED_TYPES.intersection(types):
            continue
        usable = BOT_TYPE in types and flag.isdigit() and int(flag) in BOT_FLAGS
        words[word] = words.get(word, False) or usable
    for word in MANUAL_NOUN_WORDS:
        words[word] = True
    return words


def main() -> None:
    parser = argparse.ArgumentParser(description="끄투 단어사전 만들기")
    parser.add_argument("--sql", help="이미 내려받은 db.sql 파일 경로 (없으면 GitHub 에서 최신본을 받아요)")
    parser.add_argument("--out", default=str(Path(__file__).with_name("kkutu_words.txt")), help="저장할 파일 경로")
    args = parser.parse_args()

    raw = Path(args.sql).read_bytes() if args.sql else download(DB_URL)
    words = build(read_kkutu_ko_rows(raw.decode("utf-8")))
    header = (
        "# 끄투(KKuTu) 단어사전 - JJoriping/KKuTu 의 db.sql (kkutu_ko 표)에서 뽑은 한국어 단어 목록이에요. (GPL-3.0)\n"
        "# 한 줄에 단어 하나예요. 뒤에 탭과 b 가 붙은 단어는 우사기가 직접 낼 수 있는 일반적인 명사예요.\n"
        "# build_kkutu_words.py 로 다시 만들 수 있어요.\n"
    )
    with open(args.out, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(header)
        for word in sorted(words):
            handle.write(f"{word}\tb\n" if words[word] else f"{word}\n")
    print(f"완료: {len(words):,}개 (우사기용 {sum(words.values()):,}개) → {args.out}")


if __name__ == "__main__":
    main()
