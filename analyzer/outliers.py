"""
analyzer/outliers.py - '이상값으로 표시한 관측' 목록 (data/outliers.csv)

- 원본 CSV 는 고치거나 지우지 않습니다. 어떤 수집 실행을 믿지 않는지만 이 목록에 따로 적습니다.
- 목록의 한 줄 = (출발지, 목적지, 수집 시각) 한 번의 수집.
  departure_date / return_date 를 비우면 그 수집의 행 전체, 둘 다 적으면 그 일정의 행 하나만 표시합니다.
- 화면의 추천 / 최저가 / 가격 흐름 계산에서만 뺍니다. 기존 판정 엔진(analyzer/deals.py)의 입력은 바꾸지 않습니다.
- 표시를 취소하려면 목록에서 그 줄을 지우면 됩니다.
"""
import csv
import os

DEFAULT_FILE = os.path.join("data", "outliers.csv")


def load(cfg) -> set:
    """{(origin, destination, collected_at, departure_date, return_date)}. 날짜 두 칸이 빈 줄은 그 수집 전체. 파일이 없으면 빈 집합."""
    path = getattr(cfg, "OUTLIERS_FILE", DEFAULT_FILE)
    try:
        with open(path, encoding="utf-8-sig", newline="") as f:
            return {(r["origin"], r["destination"], r["collected_at"],
                     r.get("departure_date") or "", r.get("return_date") or "") for r in csv.DictReader(f)}
    except FileNotFoundError:
        return set()


def is_flagged(row, flagged) -> bool:
    run = (row.get("origin"), row.get("destination"), row.get("collected_at"))
    return (*run, "", "") in flagged or (*run, row.get("departure_date"), row.get("return_date")) in flagged
