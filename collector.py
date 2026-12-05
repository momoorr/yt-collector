"""공개 API 수집 연습용 스크립트: 중복 방지 · 실패 로그 · 재실행 안전

하는 일
1. 키워드로 YouTube Data API(공식 API)를 검색한다.
2. 결과의 고유 ID, 제목, 채널, 게시 시각을 SQLite에 저장한다.
3. 이미 저장된 ID는 다시 저장하지 않는다(중복 방지).
4. 요청 실패, 빈 결과, 형식이 이상한 항목은 collector.log에 남긴다.
5. 끝에 '수집 N건, 중복 건너뜀 M건, 실패 K건'을 출력한다.

실행 예: python collector.py -k 파이썬 -k 데이터분석
API 키는 코드에 쓰지 않고 환경변수 YOUTUBE_API_KEY로만 받는다.
"""
import argparse
import json
import logging
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

API_URL = "https://www.googleapis.com/youtube/v3/search"
DB_PATH = "collector.db"
LOG_PATH = "collector.log"
MAX_RETRIES = 3  # 일시적인 오류일 때 최대 몇 번 시도할지

log = logging.getLogger("collector")


class FetchError(Exception):
    """API 요청이 끝내 실패했을 때 쓰는 오류."""


def setup_logging(path=LOG_PATH):
    """로그를 파일에 남긴다. 이미 설정돼 있으면 다시 설정하지 않는다."""
    log.setLevel(logging.INFO)
    if not log.handlers:
        handler = logging.FileHandler(path, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(handler)


def open_db(path):
    """DB를 열고 테이블이 없으면 만든다. video_id가 PRIMARY KEY라서 같은 ID는 한 번만 들어간다."""
    conn = sqlite3.connect(path)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS videos (
            video_id     TEXT PRIMARY KEY,
            title        TEXT NOT NULL,
            channel      TEXT,
            published_at TEXT,
            keyword      TEXT NOT NULL,
            collected_at TEXT NOT NULL
        )"""
    )
    conn.commit()
    return conn


def _error_reason(err):
    """HTTP 오류 본문에서 사유(예: quotaExceeded)를 꺼낸다. 못 꺼내면 빈 문자열."""
    try:
        body = json.loads(err.read().decode("utf-8"))
        return body["error"]["errors"][0]["reason"]
    except Exception:
        return ""


def fetch_videos(keyword, api_key, max_results=10,
                 opener=urllib.request.urlopen, sleep=time.sleep):
    """API를 호출해 응답(dict)을 돌려준다. 일시적 오류는 재시도하고, 끝내 실패하면 FetchError."""
    params = {"part": "snippet", "q": keyword, "type": "video",
              "maxResults": max_results, "key": api_key}
    url = API_URL + "?" + urllib.parse.urlencode(params)
    last_error = "알 수 없는 오류"
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            with opener(url, timeout=10) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as err:
            reason = _error_reason(err)
            last_error = f"HTTP {err.code} {reason}".strip()
            if err.code in (400, 401, 403, 404):
                # 키가 틀렸거나 할당량을 넘은 경우라서 다시 해도 소용없다.
                log.warning("재시도하지 않는 오류 keyword=%s %s", keyword, last_error)
                break
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as err:
            last_error = f"{type(err).__name__}"
        log.warning("요청 실패(%d/%d) keyword=%s %s", attempt, MAX_RETRIES, keyword, last_error)
        if attempt < MAX_RETRIES:
            sleep(2 ** attempt)  # 2초, 4초 간격으로 다시 시도
    # 주소(url)에는 API 키가 들어 있어서 로그나 오류 메시지에 쓰지 않는다.
    raise FetchError(last_error)


def parse_items(data):
    """응답에서 저장할 영상 목록을 뽑는다. 필수 값이 없는 항목은 세어서 돌려준다."""
    videos, bad = [], 0
    for item in data.get("items", []):
        video_id = (item.get("id") or {}).get("videoId")
        snippet = item.get("snippet") or {}
        if not video_id or not snippet.get("title"):
            bad += 1
            log.warning("필수 값이 없어 건너뜀: id=%s", video_id)
            continue
        videos.append({
            "video_id": video_id,
            "title": snippet["title"],
            "channel": snippet.get("channelTitle"),
            "published_at": snippet.get("publishedAt"),
        })
    return videos, bad


def save_videos(conn, videos, keyword):
    """영상을 저장하고 (신규 건수, 중복 건수)를 돌려준다."""
    new = dup = 0
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for v in videos:
        # INSERT OR IGNORE: 이미 있는 ID면 저장하지 않고 넘어간다.
        cur = conn.execute(
            "INSERT OR IGNORE INTO videos"
            "(video_id, title, channel, published_at, keyword, collected_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (v["video_id"], v["title"], v["channel"], v["published_at"], keyword, now),
        )
        if cur.rowcount == 1:
            new += 1
        else:
            dup += 1
    conn.commit()
    return new, dup


def run(keywords, conn, api_key, max_results=10, fetcher=fetch_videos):
    """키워드마다 수집하고 합계를 돌려준다. 한 키워드가 실패해도 다음 키워드로 계속 간다."""
    stats = {"collected": 0, "duplicates": 0, "failed": 0}
    for kw in keywords:
        try:
            data = fetcher(kw, api_key, max_results)
        except FetchError as err:
            stats["failed"] += 1
            log.error("수집 실패 keyword=%s reason=%s", kw, err)
            continue
        videos, bad = parse_items(data)
        stats["failed"] += bad
        if not videos and not bad:
            log.warning("빈 결과 keyword=%s", kw)
        new, dup = save_videos(conn, videos, kw)
        stats["collected"] += new
        stats["duplicates"] += dup
        log.info("keyword=%s 신규=%d 중복=%d 형식오류=%d", kw, new, dup, bad)
    return stats


def mock_fetcher(path):
    """인터넷 없이 시험하려고 파일의 JSON을 응답처럼 돌려준다."""
    def fetch(keyword, api_key, max_results):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return fetch


def main(argv=None):
    parser = argparse.ArgumentParser(description="공개 API 수집 연습용 스크립트")
    parser.add_argument("-k", "--keyword", action="append", required=True,
                        help="검색 키워드. 여러 번 쓸 수 있다.")
    parser.add_argument("--max-results", type=int, default=10, help="키워드당 개수(1~50)")
    parser.add_argument("--db", default=DB_PATH)
    parser.add_argument("--mock", help="인터넷 대신 이 JSON 파일을 응답으로 쓴다(시험용)")
    args = parser.parse_args(argv)
    if not 1 <= args.max_results <= 50:
        print("--max-results는 1에서 50 사이여야 합니다.")
        return 2

    setup_logging()
    api_key = os.environ.get("YOUTUBE_API_KEY", "")
    if not args.mock and not api_key:
        print("환경변수 YOUTUBE_API_KEY가 필요합니다. README를 확인하세요.")
        return 2

    fetcher = mock_fetcher(args.mock) if args.mock else fetch_videos
    conn = open_db(args.db)
    try:
        stats = run(args.keyword, conn, api_key, args.max_results, fetcher)
    finally:
        conn.close()
    print(f"수집 {stats['collected']}건, 중복 건너뜀 {stats['duplicates']}건, 실패 {stats['failed']}건")
    return 1 if stats["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
