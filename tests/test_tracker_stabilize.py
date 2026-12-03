"""Tracker 안정화 시험: 실패 화면 기록 / 중간 저장 / CAPTCHA 즉시 중단 / 재시도 없음.

가짜 브라우저와 가짜 시계만 씁니다. (Google Flights 접속 없음, 임시 폴더만 사용)
"""
import contextlib
import csv
import importlib.util
import io
import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from unittest import mock
from datetime import date, datetime, timedelta
from urllib.parse import unquote

import config
import main
import storage
import tracker_diag
from collectors import google_flights
from collectors.google_flights import GoogleFlightsCollector
from routes import load_routes
from search_conditions import SearchQuery

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TODAY = datetime.now(google_flights.KST).date()
NEXT = (TODAY.replace(day=1) + timedelta(days=40)).replace(day=1)      # 다음 달 1일
TimeoutError_ = google_flights.PlaywrightTimeoutError


class Clock:
    def __init__(self, start=1_000_000.0):
        self.t = start

    def time(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


class Site:
    """검색 기준일별 동작 목록. 같은 검색을 다시 열 때마다 다음 동작을 씁니다. (없으면 default)

    동작: ok / no_button / empty / unstable / dialog_fail / raise / blocked / blocked_late / dialog_blocked / empty_blocked
    """

    def __init__(self, clock, plan=None, default="ok"):
        self.clock, self.plan, self.default = clock, {k: list(v) for k, v in (plan or {}).items()}, default
        self.visits = []                   # (노선, 기준 출발일, 기준 귀국일, 동작)
        self.events = []                   # 열기/저장 순서 기록
        self.shots = []
        self.broken_records = False

    def open(self, url):
        m = re.search(r"from (\w+) to (\w+) on ([\d-]+) through ([\d-]+)", unquote(url))
        origin, dest, dep, ret = m.groups()
        queue = self.plan.get((dest, dep, ret), [])
        mode = queue.pop(0) if queue else self.default
        self.visits.append((dest, dep, ret, mode))
        self.events.append("open")
        return dest, date.fromisoformat(dep), date.fromisoformat(ret), mode


def label(price, dep, ret, extra=""):
    head = f"₩{price:,}" if price else "가격 없음"
    return f"{head}, {dep.month}월 {dep.day}일~{ret.month}월 {ret.day}일{extra}"


class Cells:
    def __init__(self, page, selected):
        self.page, self.selected = page, selected

    def evaluate_all(self, js):
        p = self.page
        empty = p.mode in ("empty", "empty_blocked")
        if self.selected:
            return [] if empty else [label(200000, p.dep, p.ret, ", 선택됨")]
        p.reads += 1
        if p.mode == "empty_blocked":
            p.late = True                  # 표를 읽는 동안 CAPTCHA 가 떴다고 가정
        out = []
        for i in range(-3, 4):
            for j in range(-3, 4):
                d, r = p.dep + timedelta(days=i), p.ret + timedelta(days=j)
                if r <= d:
                    continue
                price = None if empty else 200000
                if p.mode == "unstable" and (i, j) != (0, 0):
                    price = 200000 + p.reads          # 읽을 때마다 바뀜 (가격은 있음)
                out.append({"label": label(price, d, r), "row": str((r - TODAY).days), "col": str((d - TODAY).days)})
        return out


class Dialog:
    def __init__(self, page):
        self.page = page

    def filter(self, has=None):
        return self

    def wait_for(self, timeout=None):
        if self.page.mode in ("dialog_fail", "dialog_blocked"):
            self.page.site.clock.sleep(timeout / 1000)
            if self.page.mode == "dialog_blocked":
                self.page.late = True
            raise TimeoutError_("no dialog")

    def locator(self, selector):
        if selector.startswith("text="):
            class First:
                first = type("T", (), {"text_content": staticmethod(lambda timeout=None: "200000 대한민국 원")})()
            return First()
        return Cells(self.page, "선택됨" in selector)


class Button:
    def __init__(self, page):
        self.page = page

    def wait_for(self, timeout=None):
        if self.page.mode in ("no_button", "blocked_late"):
            self.page.site.clock.sleep(timeout / 1000)
            if self.page.mode == "blocked_late":
                self.page.late = True
            raise TimeoutError_("no button")

    def click(self):
        pass


class Body:
    def __init__(self, page):
        self.page = page

    def inner_text(self, timeout=None):
        return "unusual traffic" if self.page.late else "최저가 ₩200,000부터"


class Page:
    def __init__(self, site):
        self.site, self.late, self.reads, self.url, self.mode = site, False, 0, "about:blank", "ok"

    def goto(self, url, wait_until=None, timeout=None):
        self.dest, self.dep, self.ret, self.mode = self.site.open(url)
        self.late, self.reads = False, 0
        self.site.clock.sleep(5)
        if self.mode == "raise":
            raise RuntimeError("browser crashed")
        host = "https://www.google.com/sorry/index" if self.mode == "blocked" else "https://www.google.com/travel/flights/search"
        self.url = host + "?tfs=SECRET&q=" + url[-20:] + "#frag"

    def locator(self, selector):
        if selector == "body":
            return Body(self)
        return Dialog(self)

    def get_by_role(self, role, name=None):
        return Button(self)

    def title(self):
        if self.site.broken_records:
            raise RuntimeError("no title")
        return "인천 오사카 항공편 https://www.google.com/x?q=abc &hl=ko - Google 항공편"

    def screenshot(self, path=None, **kw):
        if self.site.broken_records:
            raise RuntimeError("no screenshot")
        self.site.shots.append(os.path.basename(path))
        with open(path, "wb") as f:
            f.write(b"jpg")


def fake_playwright(site):
    class Obj:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    @contextlib.contextmanager
    def start():
        context = Obj(new_page=lambda: Page(site), close=lambda: None)
        browser = Obj(new_context=lambda **kw: context, close=lambda: None)
        yield Obj(chromium=Obj(launch=lambda headless=True: browser))
    return start


class Base(unittest.TestCase):
    KEYS = ["HISTORY_DIR", "SEMANTICS_LOG", "LAST_RUN_FILE", "TRACKER_FAILURE_DIR", "TRACKER_SHOT_DIR",
            "TRACKER_FAILURE_CAPTURE", "PAGE_LOAD_DELAY_SEC"]

    def setUp(self):
        self.saved = {k: getattr(config, k) for k in self.KEYS}
        self.tmp = tempfile.mkdtemp()
        config.HISTORY_DIR = os.path.join(self.tmp, "history")
        config.SEMANTICS_LOG = os.path.join(self.tmp, "diag", "semantics.csv")
        config.LAST_RUN_FILE = os.path.join(self.tmp, "last_run.json")
        config.TRACKER_FAILURE_DIR = os.path.join(self.tmp, "diag", "failures")
        config.TRACKER_SHOT_DIR = os.path.join(self.tmp, "shots")
        config.TRACKER_FAILURE_CAPTURE = True
        self.clock = Clock(datetime.now().timestamp())
        self.originals = (google_flights.sync_playwright, google_flights.time, main.time.sleep)
        google_flights.time = self.clock
        main.time.sleep = self.clock.sleep

    def tearDown(self):
        google_flights.sync_playwright, google_flights.time, main.time.sleep = self.originals
        for k, v in self.saved.items():
            setattr(config, k, v)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def site(self, plan=None, default="ok"):
        site = Site(self.clock, plan, default)
        google_flights.sync_playwright = fake_playwright(site)
        return site

    def query(self, dest="KIX"):
        return SearchQuery.for_month("ICN", dest, NEXT.year, NEXT.month, 1, 7, False)

    def anchors(self, dest="KIX"):
        return [(d.isoformat(), r.isoformat()) for d, r in
                GoogleFlightsCollector._plan_anchors(self.query(dest).needed_pairs())]

    def plan_for(self, modes):
        a = self.anchors()
        return {("KIX", *a[i]): [mode] for i, mode in enumerate(modes)}

    def jsonl(self):
        out = []
        folder = config.TRACKER_FAILURE_DIR
        for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
            with open(os.path.join(folder, name), encoding="utf-8") as f:
                out += [json.loads(line) for line in f]
        return out

    def new_collector(self, observer=None, sink=None):
        collector = GoogleFlightsCollector(page_load_delay=0)
        collector.observer, collector.sink = observer, sink
        return collector


class Spy:
    """observer 대용: 알림만 모읍니다."""

    def __init__(self):
        self.failures = []

    def on_failure(self, page, failure):
        self.failures.append(failure)


class FailureCaptureTests(Base):
    def test_only_button_missing_and_empty_grid_are_reported(self):
        spy = Spy()
        self.site(self.plan_for(["ok", "no_button", "empty", "unstable", "dialog_fail"]))
        self.new_collector(spy).collect_query(self.query(), True)
        a = self.anchors()
        self.assertEqual([(f["type"], f["anchor_dep"], f["anchor_ret"]) for f in spy.failures],
                         [("NO_GRID_BUTTON", *a[1]), ("EMPTY_GRID", *a[2])])
        self.assertTrue(all(isinstance(f["seconds"], float) for f in spy.failures))

    def test_blocked_pages_are_never_reported_or_photographed(self):
        for mode in ("blocked", "blocked_late", "dialog_blocked", "empty_blocked"):
            recorder = tracker_diag.Recorder(config, "2026-12-01T15:00:00+09:00", True)
            site = self.site(self.plan_for(["ok", mode]))
            result = self.new_collector(recorder).collect_query(self.query(), True)
            self.assertTrue(result.blocked, mode)
            self.assertEqual(site.shots, [], mode)
        self.assertEqual(self.jsonl(), [])
        self.assertFalse(os.path.exists(config.TRACKER_SHOT_DIR))

    def test_screen_is_saved_for_both_failure_types(self):
        recorder = tracker_diag.Recorder(config, "2026-12-01T15:00:00+09:00", True)
        recorder.route = "ICN-KIX-x"
        site = self.site(self.plan_for(["no_button", "empty"]))
        self.new_collector(recorder).collect_query(self.query(), True)
        entries = self.jsonl()
        self.assertEqual([e["type"] for e in entries], ["NO_GRID_BUTTON", "EMPTY_GRID"])
        self.assertEqual(len(site.shots), 2)
        for e in entries:
            self.assertTrue(e["screenshot"].endswith(".jpg"))
            self.assertTrue(os.path.isfile(os.path.join(config.TRACKER_SHOT_DIR, e["screenshot"])))
            self.assertEqual(e["route"], "ICN-KIX-x")

    def test_recorder_does_not_change_collection(self):
        modes = ["ok", "no_button", "empty", "unstable", "ok"]
        self.site(self.plan_for(modes))
        plain = self.new_collector().collect_query(self.query(), True)
        self.site(self.plan_for(modes))
        watched = self.new_collector(tracker_diag.Recorder(config, "2026-12-01T15:00:00+09:00", True)).collect_query(self.query(), True)
        strip = lambda r: ([(x.departure_date, x.return_date, x.price, x.source_tag) for x in r.records], r.missing_pairs,
                           r.errors, r.page_loads, r.blocked, r.semantics_verified,
                           [(c["anchor_dep"], c["ok"], c["problem"]) for c in r.semantics_checks])
        self.assertEqual(strip(plain), strip(watched))

    def test_a_broken_observer_or_screenshot_never_stops_collection(self):
        class Boom:
            def on_failure(self, page, failure):
                raise RuntimeError("boom")

        self.site(self.plan_for(["no_button", "empty", "ok"]))
        self.assertTrue(self.new_collector(Boom()).collect_query(self.query(), True).records)
        site = self.site(self.plan_for(["no_button"]))
        site.broken_records = True
        self.assertTrue(self.new_collector(tracker_diag.Recorder(config, "2026-12-01T15:00:00+09:00", True))
                        .collect_query(self.query(), True).records)
        entry, = self.jsonl()
        self.assertEqual((entry["title"], entry["screenshot"], entry["screenshot_error"]), ("", "", "RuntimeError"))

    def test_probe_style_collectors_have_no_recorder_and_no_mid_save(self):
        collector = GoogleFlightsCollector()
        self.assertIsNone(collector.observer)
        self.assertIsNone(collector.sink)
        for name in ("probe.py", "search.py"):
            with open(os.path.join(ROOT, name), encoding="utf-8") as f:
                text = f.read()
            self.assertNotIn(".sink", text, name)
            self.assertNotIn(".observer", text, name)
            self.assertNotIn("tracker_diag", text, name)


class PrivacyTests(Base):
    def test_title_and_address_lose_query_information(self):
        self.assertEqual(tracker_diag.clean_url("https://www.google.com/travel/flights/search?tfs=AB&q=x#y"),
                         "https://www.google.com/travel/flights/search")
        self.assertEqual(tracker_diag.clean_url("https://user:pw@www.google.com/a?b=1"), "https://www.google.com/a")
        self.assertEqual(tracker_diag.clean_url("about:blank"), "")
        title = tracker_diag.clean_title("인천 항공편 https://a.b/c?q=1  &hl=ko q=ICN\n - Google " + "x" * 300)
        for bad in ("http", "q=", "hl=", "?", "\n"):
            self.assertNotIn(bad, title)
        self.assertLessEqual(len(title), 120)

    def test_text_record_has_only_the_expected_fields_and_no_query_text(self):
        recorder = tracker_diag.Recorder(config, "2026-12-01T15:00:00+09:00", True)
        recorder.route = "ICN-KIX-2026-12"
        self.site(self.plan_for(["no_button", "empty"]))
        self.new_collector(recorder).collect_query(self.query(), True)
        for e in self.jsonl():
            self.assertEqual(set(e), {"run_at", "run_id", "route", "type", "anchor_dep", "anchor_ret", "seconds",
                                      "title", "url", "screenshot"})
            self.assertEqual(e["url"], "https://www.google.com/travel/flights/search")
            text = json.dumps(e, ensure_ascii=False)
            for bad in ("SECRET", "q=", "tfs", "frag", "http://", "from ICN"):
                self.assertNotIn(bad, text)
            self.assertNotIn("?", e["title"])

    def test_screenshots_are_capped_per_type_and_in_total_but_every_failure_is_written(self):
        a = self.anchors()
        site = self.site({("KIX", *x): ["no_button" if i < 6 else "empty"] for i, x in enumerate(a)})
        recorder = tracker_diag.Recorder(config, "2026-12-01T15:00:00+09:00", True)
        recorder.route = "ICN-KIX-x"
        self.new_collector(recorder).collect_query(self.query(), True)
        entries = self.jsonl()
        self.assertEqual(len(entries), len(a))
        shot_types = [e["type"] for e in entries if e["screenshot"]]
        self.assertEqual((shot_types.count("NO_GRID_BUTTON"), shot_types.count("EMPTY_GRID")), (4, min(4, len(a) - 6)))
        self.assertLessEqual(len(site.shots), config.TRACKER_SHOTS_MAX)

    def test_screens_and_text_files_are_not_committed_by_mistake(self):
        with open(os.path.join(ROOT, ".gitignore"), encoding="utf-8") as f:
            self.assertIn("diag_shots/", f.read().split())


class MidSaveCollectorTests(Base):
    def collect(self, modes, default="ok"):
        site = self.site(self.plan_for(modes), default)
        batches = []

        def sink(records):
            batches.append([(r.departure_date, r.return_date, r.price, r.source_tag) for r in records])
            site.events.append("save")

        result = self.new_collector(None, sink).collect_query(self.query(), True)
        return site, batches, result

    def test_every_finished_search_is_saved_before_the_next_one_is_opened(self):
        site, batches, result = self.collect([])
        self.assertEqual(site.events, ["open", "save"] * len(self.anchors()))
        rows = [row for b in batches for row in b]
        self.assertEqual(len(rows), len({(d, r) for d, r, *_ in rows}))                      # 같은 조합을 두 번 넘기지 않음
        self.assertEqual(sorted(rows), sorted((x.departure_date, x.return_date, x.price, x.source_tag)
                                             for x in result.records))                       # 최종 records 와 같음

    def test_failed_searches_save_nothing_and_are_not_reopened(self):
        site, batches, result = self.collect(["ok", "no_button", "empty", "ok"])
        a = self.anchors()
        self.assertEqual(len(site.visits), len(a))                                           # 재시도 0회: 검색당 정확히 1번
        self.assertEqual(len({v[:3] for v in site.visits}), len(a))
        self.assertEqual(result.page_loads, len(a))
        self.assertEqual(len(batches), len(a) - 2)

    def test_a_crash_keeps_everything_saved_before_it(self):
        site = self.site(self.plan_for(["ok", "ok", "raise", "ok"]))
        batches = []
        with self.assertRaises(RuntimeError):
            self.new_collector(None, batches.append).collect_query(self.query(), True)
        self.assertEqual(len(batches), 2)
        self.assertEqual(len(site.visits), 3)                                                # 충돌 뒤 검색은 열지 않음

    def test_a_failing_save_does_not_stop_collection_and_is_reported(self):
        self.site(self.plan_for([]))
        calls = []

        def flaky(records):
            calls.append(len(records))
            if len(calls) == 2:
                raise OSError("disk full")

        result = self.new_collector(None, flaky).collect_query(self.query(), True)
        self.assertEqual(result.page_loads, len(self.anchors()))
        self.assertTrue(any("중간 저장 실패" in e for e in result.errors))
        self.assertEqual(len(result.records), sum(1 for _ in self.query().needed_pairs()))   # 최종 결과는 그대로 모두 있음

    def test_results_are_identical_with_and_without_mid_save(self):
        modes = ["ok", "no_button", "empty", "unstable", "ok"]
        self.site(self.plan_for(modes))
        plain = self.new_collector().collect_query(self.query(), True)
        self.site(self.plan_for(modes))
        saved = self.new_collector(None, lambda records: None).collect_query(self.query(), True)
        strip = lambda r: ([(x.departure_date, x.return_date, x.price, x.source_tag) for x in r.records],
                           r.missing_pairs, r.errors, r.page_loads, r.blocked, r.semantics_verified, r.price_semantics)
        self.assertEqual(strip(plain), strip(saved))


class CaptchaTests(Base):
    def test_no_request_is_made_after_a_captcha_whichever_step_it_appears_in(self):
        for mode in ("blocked", "blocked_late", "dialog_blocked", "empty_blocked"):
            site = self.site(self.plan_for(["ok", mode, "ok", "ok"]))
            batches = []
            result = self.new_collector(None, batches.append).collect_query(self.query(), True)
            self.assertTrue(result.blocked, mode)
            self.assertEqual(len(site.visits), 2, mode)                                       # 차단된 검색이 마지막
            self.assertEqual(len(batches), 1, mode)                                           # 그 전 검색 결과는 저장됨
            self.assertEqual(result.page_loads, 2, mode)
            self.assertTrue(any("CAPTCHA" in e for e in result.errors), mode)

    def test_a_missing_dialog_without_captcha_is_not_a_block(self):
        site = self.site(self.plan_for(["dialog_fail"]))
        result = self.new_collector().collect_query(self.query(), True)
        self.assertFalse(result.blocked)
        self.assertEqual(len(site.visits), len(self.anchors()))


class MainBase(Base):
    def run_main(self, plan=None, default="ok", expect_crash=False):
        site = self.site(plan, default)
        self.clock.t = datetime.now().timestamp()
        argv, sys.argv = sys.argv, ["main.py"]
        code, error = None, None
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                try:
                    code = main.main()
                except RuntimeError as e:
                    error = e
        finally:
            sys.argv = argv
        if not expect_crash:
            self.assertIsNone(error)
        return site, code, error

    def routes(self):
        return load_routes(datetime.now(main.KST).date())

    def route_anchors(self, route):
        q = SearchQuery.for_month(route.origin, route.destination, route.year, route.month, route.min_nights,
                                  route.max_nights, config.ALLOW_NEXT_MONTH_RETURN)
        q.depart_from = max(q.depart_from, datetime.now(main.KST).date())
        if q.depart_from > q.depart_to:
            return []
        return [(d.isoformat(), r.isoformat()) for d, r in GoogleFlightsCollector._plan_anchors(q.needed_pairs())]

    def mode_at(self, route_index, load_index, mode):
        route = self.routes()[route_index]
        return {(route.destination, *self.route_anchors(route)[load_index]): [mode]}

    def last_run(self):
        with open(config.LAST_RUN_FILE, encoding="utf-8") as f:
            return json.load(f)

    def read_rows(self, route):
        if not os.path.exists(route.history_file):
            return []
        with open(route.history_file, encoding="utf-8-sig", newline="") as f:
            return list(csv.DictReader(f))

    def raw(self, route):
        if not os.path.exists(route.history_file):
            return b""
        with open(route.history_file, "rb") as f:
            return f.read()

    def all_rows(self):
        return {r.slug: self.read_rows(r) for r in self.routes()}

    def active_routes(self):
        return [r for r in self.routes() if self.route_anchors(r)]


class MainRunTests(MainBase):
    def test_normal_run_is_complete_and_same_as_without_mid_save(self):
        plan = {}
        for ri in range(len(self.routes())):
            if self.route_anchors(self.routes()[ri]):
                plan.update(self.mode_at(ri, 1, "no_button"))
        self.run_main(plan)
        with_save = self.all_rows(), self.last_run()
        shutil.rmtree(config.HISTORY_DIR)
        original = GoogleFlightsCollector._save_progress
        GoogleFlightsCollector._save_progress = lambda *a, **k: None          # 중간 저장 없이 (예전 방식)
        try:
            self.run_main(plan)
        finally:
            GoogleFlightsCollector._save_progress = original
        without = self.all_rows(), self.last_run()

        def key(row):
            return tuple((k, v) for k, v in sorted(row.items()) if k != "collected_at")
        for slug in with_save[0]:
            self.assertEqual(sorted(map(key, with_save[0][slug])), sorted(map(key, without[0][slug])), slug)
            self.assertEqual(len(with_save[0][slug]), len({(r["departure_date"], r["return_date"]) for r in with_save[0][slug]}))
        volatile = {"started_at", "finished_at"}
        for a, b in zip(with_save[1]["routes"], without[1]["routes"]):
            self.assertEqual({k: v for k, v in a.items() if k not in volatile},
                             {k: v for k, v in b.items() if k not in volatile})
        self.assertTrue(with_save[1]["completed"])
        self.assertEqual({r["records_added_to_csv"] for r in with_save[1]["routes"] if r["records_collected"]},
                         {r["records_added_to_csv"] for r in without[1]["routes"] if r["records_collected"]})

    def test_summary_counts_match_the_rows_written(self):
        self.run_main()
        run = self.last_run()
        for route in self.routes():
            summary = next(s for s in run["routes"] if s["route"] == route.slug)
            rows = self.read_rows(route)
            self.assertEqual(summary["records_added_to_csv"], len(rows), route.slug)
            self.assertEqual(summary["records_collected"], len(rows), route.slug)
            self.assertEqual(summary["duplicates_skipped"], 0, route.slug)
            self.assertEqual(summary["total_rows_in_csv"], len(rows), route.slug)

    def test_existing_rows_are_kept_byte_for_byte_and_nothing_is_duplicated(self):
        route = self.active_routes()[0]
        os.makedirs(config.HISTORY_DIR, exist_ok=True)
        old = google_flights.PriceRecord("%04d-%02d-27" % (route.year, route.month),
                                         "%04d-%02d-28" % (route.year, route.month), 111111, "KRW",
                                         "google_flights", "2026-11-01T15:00:00+09:00", "round_trip_total")
        storage.append_records(route.history_file, [old], route.origin, route.destination)
        before = self.raw(route)
        self.run_main()
        after = self.raw(route)
        self.assertTrue(after.startswith(before))
        rows = self.read_rows(route)
        keys = [(r["collected_at"], r["departure_date"], r["return_date"]) for r in rows]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual(rows[0]["price"], "111111")
        self.assertEqual(after.count(b"collected_at"), 1)                          # 헤더가 중간에 또 쓰이지 않음

    def test_crash_in_a_later_route_keeps_finished_routes_and_the_partial_route(self):
        active = self.active_routes()
        ri = self.routes().index(active[1])
        _, _, error = self.run_main(self.mode_at(ri, 2, "raise"), expect_crash=True)
        self.assertIsInstance(error, RuntimeError)
        run = self.last_run()
        self.assertFalse(run["completed"])
        self.assertEqual([s["route"] for s in run["routes"]], [r.slug for r in self.routes()[:ri]])
        first = self.read_rows(active[0])
        self.assertEqual(len(first), run["routes"][0]["records_collected"])
        partial = self.read_rows(active[1])
        self.assertGreater(len(partial), 0)                                       # 끊기기 전 검색 2개 분량
        self.assertLess(len(partial), len(self.query_pairs(active[1])))
        keys = [(r["departure_date"], r["return_date"]) for r in partial]
        self.assertEqual(len(keys), len(set(keys)))
        later = [r for r in self.routes()[ri + 1:]]
        self.assertTrue(all(self.read_rows(r) == [] for r in later))               # 충돌 뒤 노선은 열지 않음

    def query_pairs(self, route):
        q = SearchQuery.for_month(route.origin, route.destination, route.year, route.month, route.min_nights,
                                  route.max_nights, config.ALLOW_NEXT_MONTH_RETURN)
        q.depart_from = max(q.depart_from, datetime.now(main.KST).date())
        return q.needed_pairs()

    def test_last_run_is_written_at_start_so_a_stale_summary_never_survives(self):
        storage.save_last_run(config.LAST_RUN_FILE, {"run_started_at": "2026-11-30T00:00:00+09:00", "routes": ["yesterday"]})
        active = self.active_routes()
        ri = self.routes().index(active[0])
        self.run_main(self.mode_at(ri, 0, "raise"), expect_crash=True)
        run = self.last_run()
        self.assertFalse(run["completed"])
        self.assertEqual(run["routes"], [])
        self.assertGreater(run["run_started_at"], "2026-12-01")

    def test_a_captcha_stops_the_whole_run_and_keeps_earlier_data(self):
        active = self.active_routes()
        ri = self.routes().index(active[1])
        site, code, _ = self.run_main(self.mode_at(ri, 3, "blocked"))
        run = self.last_run()
        self.assertEqual(code, 1)
        self.assertFalse(run["completed"])
        self.assertTrue(run["routes"][-1]["blocked"])
        self.assertEqual(run["routes"][-1]["route"], active[1].slug)
        self.assertEqual(site.visits[-1][3], "blocked")                            # 차단된 검색이 마지막 요청
        self.assertEqual(len(self.read_rows(active[1])), run["routes"][-1]["records_collected"])
        self.assertGreater(run["routes"][-1]["records_collected"], 0)
        self.assertTrue(all(self.read_rows(r) == [] for r in self.routes()[ri + 1:]))

    def test_every_search_is_opened_once_even_when_many_fail(self):
        site, _, _ = self.run_main(default="no_button")
        self.assertEqual(len({v[:3] for v in site.visits}), len(site.visits))      # 같은 검색을 두 번 열지 않음
        expected = sum(len(self.route_anchors(r)) for r in self.routes())
        self.assertEqual(len(site.visits), expected)
        self.assertEqual(self.last_run()["routes"][0]["page_loads"], len(self.route_anchors(self.routes()[0])))

    def test_the_save_hook_never_outlives_its_route(self):
        route = self.active_routes()[0]
        for mode in ("ok", "raise"):
            self.site({(route.destination, *a): [mode] for a in self.route_anchors(route)[:1]})
            collector = GoogleFlightsCollector(page_load_delay=0)
            with contextlib.redirect_stdout(io.StringIO()):
                try:
                    main.collect_route(collector, route, True, main.logging.getLogger("t"))
                except RuntimeError:
                    self.assertEqual(mode, "raise")
            self.assertIsNone(collector.sink, mode)

    def test_capture_switch_off_records_nothing(self):
        config.TRACKER_FAILURE_CAPTURE = False
        self.run_main(default="no_button")
        self.assertEqual(self.jsonl(), [])
        self.assertFalse(os.path.exists(config.TRACKER_SHOT_DIR))

    def test_a_failing_save_is_retried_at_the_end_of_the_route_without_duplicates(self):
        original, calls = storage.append_records, []

        def flaky(path, records, origin, destination):
            calls.append(path)
            if len(calls) == 2:
                raise OSError("disk full")
            return original(path, records, origin, destination)

        storage.append_records = flaky
        try:
            self.run_main()
        finally:
            storage.append_records = original
        run = self.last_run()
        first = self.active_routes()[0]
        summary = next(s for s in run["routes"] if s["route"] == first.slug)
        rows = self.read_rows(first)
        self.assertEqual(len(rows), summary["records_collected"])
        self.assertEqual(len(rows), len({(r["departure_date"], r["return_date"]) for r in rows}))
        self.assertTrue(any("중간 저장 실패" in e for e in summary["errors"]))


class StructureTests(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(ROOT, ".github", "workflows", "tracker.yml"), encoding="utf-8") as f:
            self.text = f.read()
        self.steps = re.split(r"\n      - name: ", self.text)[1:]
        self.names = [s.split("\n")[0] for s in self.steps]

    def step(self, name):
        return self.steps[self.names.index(name)]

    def test_there_is_no_retry_feature(self):
        self.assertIsNone(importlib.util.find_spec("retry_failed"))
        self.assertFalse([n for n in dir(config) if "RETRY" in n.upper()])
        self.assertNotIn("retry", self.text.lower())
        for name in ("main.py", os.path.join("collectors", "google_flights.py"), "tracker_diag.py"):
            with open(os.path.join(ROOT, name), encoding="utf-8") as f:
                self.assertNotIn("retry", f.read().lower().replace("retried", ""), name)

    def test_steps_and_their_order(self):
        self.assertEqual(self.names, [
            "Record job start", "Checkout", "Set up Python", "Install dependencies", "Collect prices (headless)",
            "Show collection summary", "Build dashboard", "Commit and push results", "Upload failure screenshots",
            "Fail the run if collection failed"])

    def test_collection_is_cut_before_the_job_limit_and_later_steps_still_run(self):
        collect = self.step("Collect prices (headless)")
        self.assertIn("continue-on-error: true", collect)
        self.assertIn("timeout --kill-after=20", collect)
        self.assertIn("1650", collect)
        self.assertIn("timeout-minutes: 30", self.text)
        self.assertLess(1650 + 20, 30 * 60)
        self.assertIn("steps.collect.outcome == 'failure'", self.step("Fail the run if collection failed"))

    def test_screenshots_are_uploaded_after_the_commit_and_never_block_it(self):
        upload = self.step("Upload failure screenshots")
        self.assertGreater(self.names.index("Upload failure screenshots"), self.names.index("Commit and push results"))
        for need in ("continue-on-error: true", "retention-days: 1", "path: diag_shots/", "!cancelled()",
                     "if-no-files-found: ignore", "timeout-minutes: 2"):
            self.assertIn(need, upload)
        commit = self.step("Commit and push results")
        self.assertIn("git add data docs", commit)
        self.assertNotIn("diag_shots", commit)
        self.assertNotIn("retention-days: 14", self.text)
        self.assertEqual(self.text.count("retention-days:"), 1)

    def test_screens_are_manual_run_only_and_off_by_default(self):
        self.assertIn("workflow_dispatch:", self.text)
        self.assertIn("capture_screenshots:", self.text)
        block = self.text.split("capture_screenshots:")[1].split("permissions:")[0]
        self.assertIn("type: boolean", block)
        self.assertIn("default: false", block)
        upload_if = next(l for l in self.step("Upload failure screenshots").splitlines() if l.strip().startswith("if:"))
        for need in ("github.event_name == 'workflow_dispatch'", "inputs.capture_screenshots == true", "!cancelled()"):
            self.assertIn(need, upload_if)
        collect = self.step("Collect prices (headless)")
        env_line = next(l for l in collect.splitlines() if "TRACKER_CAPTURE_SHOTS" in l and "${{" in l)
        for need in ("github.event_name == 'workflow_dispatch'", "inputs.capture_screenshots == true", "'1' || ''"):
            self.assertIn(need, env_line)
        self.assertEqual(self.text.count("TRACKER_CAPTURE_SHOTS"), 1)          # 다른 단계로 새지 않음

    def test_screen_upload_failure_cannot_touch_the_commit_or_the_run_result(self):
        upload = self.step("Upload failure screenshots")
        self.assertIn("continue-on-error: true", upload)                         # 업로드 실패가 job 실패로 번지지 않음
        order = self.names
        self.assertLess(order.index("Commit and push results"), order.index("Upload failure screenshots"))
        self.assertNotIn("if:", self.step("Commit and push results"))
        self.assertNotIn("upload", self.step("Fail the run if collection failed").lower())
        self.assertNotIn("diag_shots", self.step("Fail the run if collection failed"))


class ShotSwitchTests(MainBase):
    """화면 저장 스위치: 예약 / 수동+끔 / 수동+켬 / CAPTCHA / 저장 실패. 글 기록과 CSV 는 어느 경우에도 같아야 함."""

    def run_with_env(self, env, plan=None, default="no_button"):
        clean = {k: v for k, v in os.environ.items() if k not in ("TRACKER_CAPTURE_SHOTS", "GITHUB_EVENT_NAME")}
        with mock.patch.dict(os.environ, {**clean, **env}, clear=True):
            return self.run_main(plan, default)

    def shot_files(self):
        folder = config.TRACKER_SHOT_DIR
        return sorted(os.listdir(folder)) if os.path.isdir(folder) else []

    def test_switch_truth_table(self):
        on = {"TRACKER_CAPTURE_SHOTS": "1"}
        self.assertTrue(tracker_diag.shots_enabled({**on, "GITHUB_EVENT_NAME": "workflow_dispatch"}))
        self.assertTrue(tracker_diag.shots_enabled(on))                              # 내 PC 에서 직접 켠 경우
        self.assertFalse(tracker_diag.shots_enabled({**on, "GITHUB_EVENT_NAME": "schedule"}))
        for value in ("", "0", "true", "yes", "1 ", "on"):
            self.assertFalse(tracker_diag.shots_enabled({"TRACKER_CAPTURE_SHOTS": value,
                                                         "GITHUB_EVENT_NAME": "workflow_dispatch"}), value)
        self.assertFalse(tracker_diag.shots_enabled({"GITHUB_EVENT_NAME": "workflow_dispatch"}))
        self.assertFalse(tracker_diag.shots_enabled({}))

    def test_recorder_default_is_text_only(self):
        recorder = tracker_diag.Recorder(config, "2026-12-01T15:00:00+09:00")
        recorder.route = "ICN-KIX-x"
        site = self.site(self.plan_for(["no_button", "empty"]))
        self.new_collector(recorder).collect_query(self.query(), True)
        self.assertEqual(site.shots, [])
        self.assertFalse(os.path.exists(config.TRACKER_SHOT_DIR))
        self.assertEqual([e["type"] for e in self.jsonl()], ["NO_GRID_BUTTON", "EMPTY_GRID"])
        self.assertTrue(all(e["screenshot"] == "" and "screenshot_error" not in e for e in self.jsonl()))

    def test_scheduled_run_writes_text_only_even_if_the_flag_leaks(self):
        for env in ({"GITHUB_EVENT_NAME": "schedule"}, {"GITHUB_EVENT_NAME": "schedule", "TRACKER_CAPTURE_SHOTS": "1"}):
            shutil.rmtree(config.TRACKER_FAILURE_DIR, ignore_errors=True)
            site, _, _ = self.run_with_env(env)
            self.assertGreater(len(self.jsonl()), 0, env)
            self.assertEqual(site.shots, [], env)
            self.assertEqual(self.shot_files(), [], env)

    def test_manual_run_with_screens_off_writes_text_only(self):
        for env in ({"GITHUB_EVENT_NAME": "workflow_dispatch", "TRACKER_CAPTURE_SHOTS": ""},
                    {"GITHUB_EVENT_NAME": "workflow_dispatch"}):
            shutil.rmtree(config.TRACKER_FAILURE_DIR, ignore_errors=True)
            site, _, _ = self.run_with_env(env)
            self.assertGreater(len(self.jsonl()), 0, env)
            self.assertEqual(site.shots, [], env)
            self.assertEqual(self.shot_files(), [], env)

    def test_manual_run_with_screens_on_captures_and_references_the_files(self):
        site, _, _ = self.run_with_env({"GITHUB_EVENT_NAME": "workflow_dispatch", "TRACKER_CAPTURE_SHOTS": "1"})
        entries = self.jsonl()
        self.assertGreater(len(entries), 0)
        files = self.shot_files()
        self.assertTrue(0 < len(files) <= config.TRACKER_SHOTS_MAX)
        self.assertEqual(sorted(e["screenshot"] for e in entries if e["screenshot"]), files)

    def test_text_and_csv_are_identical_whether_screens_are_on_or_off(self):
        def snapshot(env):
            shutil.rmtree(config.HISTORY_DIR, ignore_errors=True)
            shutil.rmtree(config.TRACKER_FAILURE_DIR, ignore_errors=True)
            self.run_with_env(env)
            rows = {k: [tuple((a, b) for a, b in sorted(r.items()) if a != "collected_at") for r in v]
                    for k, v in self.all_rows().items()}
            text = [{k: v for k, v in e.items() if k not in ("screenshot", "run_at", "seconds")} for e in self.jsonl()]
            return rows, text
        off = snapshot({"GITHUB_EVENT_NAME": "workflow_dispatch"})
        on = snapshot({"GITHUB_EVENT_NAME": "workflow_dispatch", "TRACKER_CAPTURE_SHOTS": "1"})
        self.assertEqual(off, on)

    def test_captcha_stops_at_once_without_a_picture_even_with_screens_on(self):
        active = self.active_routes()
        ri = self.routes().index(active[0])
        site, code, _ = self.run_with_env({"GITHUB_EVENT_NAME": "workflow_dispatch", "TRACKER_CAPTURE_SHOTS": "1"},
                                          self.mode_at(ri, 1, "blocked"), default="ok")
        self.assertEqual(code, 1)
        self.assertEqual(site.visits[-1][3], "blocked")
        self.assertEqual(site.shots, [])
        self.assertEqual(self.shot_files(), [])
        self.assertFalse(self.last_run()["completed"])
        self.assertTrue(self.last_run()["routes"][-1]["blocked"])
        self.assertTrue(all(self.read_rows(r) == [] for r in self.routes()[ri + 1:]))

    def test_a_screen_that_cannot_be_saved_does_not_hurt_text_or_csv(self):
        with open(os.path.join(self.tmp, "blocker"), "w") as f:                     # 폴더 자리에 파일 -> 저장 불가
            f.write("x")
        config.TRACKER_SHOT_DIR = os.path.join(self.tmp, "blocker")
        site, code, _ = self.run_with_env({"GITHUB_EVENT_NAME": "workflow_dispatch", "TRACKER_CAPTURE_SHOTS": "1"})
        entries = self.jsonl()
        self.assertGreater(len(entries), 0)
        self.assertTrue(all(e["screenshot"] == "" and e.get("screenshot_error") for e in entries))
        run = self.last_run()
        self.assertTrue(run["completed"])
        for route in self.routes():
            summary = next(s for s in run["routes"] if s["route"] == route.slug)
            self.assertEqual(len(self.read_rows(route)), summary["records_collected"], route.slug)


if __name__ == "__main__":
    unittest.main()
