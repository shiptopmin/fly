"""
tracker_diag.py - 정기 Tracker 의 실패 순간 기록 (화면 캡처, 페이지 제목, 주소)

- 대상은 수집기가 알려 주는 두 가지 실패뿐입니다: 날짜 표 버튼 없음 / 날짜 표가 비어 있음.
  차단·CAPTCHA 화면은 수집기가 먼저 걸러 내므로 여기로 오지 않습니다(기록하지 않음).
- 글 기록(data/diagnostics/tracker_failures/YYYY-MM.jsonl)은 저장소에 남습니다.
  주소는 '사이트와 경로'만, 제목은 주소·검색 조건 조각을 뺀 120자까지만 적습니다.
  페이지 본문이나 HTML 은 저장하지 않습니다. (노선과 검색 기준일은 별도 항목으로 기록)
- 화면 캡처(diag_shots/)는 '수동 실행에서 화면 저장을 명시적으로 켠 경우'에만 만듭니다(shots_enabled).
  예약 실행에서는 환경 변수가 있어도 만들지 않습니다. 커밋하지 않고 Actions 보관(1일)으로만 올리며, 장수에 상한이 있습니다.
- 기록이 실패해도 수집은 멈추지 않습니다(수집기 쪽에서 예외를 삼킴). 가격이나 CSV 는 건드리지 않습니다.
"""
import collections
import json
import os
import re
from urllib.parse import urlsplit


def clean_url(url) -> str:
    """검색 조건(?뒤)과 조각(#뒤)을 버리고 '프로토콜://사이트/경로'만 남깁니다."""
    parts = urlsplit(url or "")
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return ""
    return f"{parts.scheme}://{parts.hostname}{parts.path}"[:200]


def clean_title(title) -> str:
    """제목에 섞인 주소와 검색 조건 조각을 빼고 한 줄 120자로 줄입니다."""
    text = re.sub(r"https?://\S+", " ", title or "")
    text = re.sub(r"[?&][\w%.\-]+=[^\s&]*", " ", text)
    text = re.sub(r"\b(?:q|tfs|tfu|hl|gl|curr)=[^\s&]*", " ", text)
    return " ".join(text.split())[:120]


def shots_enabled(environ=None) -> bool:
    """화면 캡처를 해도 되는 실행인지. 둘 다 맞아야 합니다.
    - TRACKER_CAPTURE_SHOTS 가 정확히 "1" (워크플로의 수동 실행 입력이 켜진 경우에만 "1" 로 넘어옴)
    - 예약 실행(GITHUB_EVENT_NAME == "schedule")이 아님
    """
    env = os.environ if environ is None else environ
    return env.get("TRACKER_CAPTURE_SHOTS", "") == "1" and env.get("GITHUB_EVENT_NAME", "") != "schedule"


class Recorder:
    """수집기의 observer. 실행 한 번에 하나씩 만듭니다. capture_shots 가 꺼져 있으면 글 기록만 남깁니다."""

    def __init__(self, cfg, run_started_at: str, capture_shots: bool = False):
        self.cfg = cfg
        self.capture_shots = bool(capture_shots)
        self.run_started_at = run_started_at
        self.route = ""
        self.shots = 0
        self.shots_by_type = collections.Counter()

    def on_failure(self, page, failure: dict):
        entry = {"run_at": self.run_started_at, "run_id": os.environ.get("GITHUB_RUN_ID", ""),
                 "route": self.route, **failure, "title": "", "url": "", "screenshot": ""}
        try:
            entry["title"] = clean_title(page.title())
        except Exception:       # noqa: BLE001 - 읽지 못하면 빈 값으로 남김
            pass
        try:
            entry["url"] = clean_url(page.url)
        except Exception:       # noqa: BLE001
            pass
        kind = failure["type"]
        if self.capture_shots and self.shots < self.cfg.TRACKER_SHOTS_MAX and self.shots_by_type[kind] < self.cfg.TRACKER_SHOTS_PER_TYPE:
            name = (f"{entry['run_id'] or 'local'}_{self.shots + 1:02d}_{self.route}_"
                    f"{failure['anchor_dep']}_{kind}.jpg")
            try:
                os.makedirs(self.cfg.TRACKER_SHOT_DIR, exist_ok=True)
                page.screenshot(path=os.path.join(self.cfg.TRACKER_SHOT_DIR, name), type="jpeg", quality=60,
                                full_page=False, timeout=5_000)
                entry["screenshot"] = name
                self.shots += 1
                self.shots_by_type[kind] += 1
            except Exception as e:      # noqa: BLE001
                entry["screenshot_error"] = type(e).__name__
        self._write(entry)

    def _write(self, entry):
        os.makedirs(self.cfg.TRACKER_FAILURE_DIR, exist_ok=True)
        path = os.path.join(self.cfg.TRACKER_FAILURE_DIR, f"{self.run_started_at[:7]}.jsonl")
        with open(path, "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
