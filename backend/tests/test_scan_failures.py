"""스캔 실패가 성공으로 기록되지 않는지, 재스캔 주기와 재시도가 맞게 도는지."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app import scheduler
from app.nas.credentials import DSMConfig
from app.nas.dsm import DSMClient, DSMError
from app.scanner import dispatch, dsm
from app.scanner._runner import mark_missing, run_scan
from app.settings_store import LAST_FULL_RESCAN, SCAN_DSM_PATHS, get, get_paths_list, set_value
from app.storage.models import EvalJob, Photo, ScanJob

from .test_scan import NAS, FakeWalker, jpeg

DOWN = httpx.ConnectError("unreachable")


@pytest.fixture
def scanner(factory):
    return dsm.DSMScanner(factory, DSMConfig("http://nas:5000", "u"), "pw")


@pytest.fixture
def inline_threads(monkeypatch):
    class T:
        def __init__(self, target, args=(), kwargs=None, **_):
            self.run = lambda: target(*args, **(kwargs or {}))

        def start(self):
            self.run()

    monkeypatch.setattr(dispatch.threading, "Thread", T)


def _jobs(factory):
    with factory() as s:
        return s.query(ScanJob).order_by(ScanJob.id).all()


def _failing(files, exc, fail_from=0):
    w = FakeWalker(files)
    read, n = w.read, iter(range(10**6))
    w.read = lambda p: read(p) if next(n) < fail_from else (_ for _ in ()).throw(exc)
    return w


@pytest.mark.parametrize("exc", [DSMError(400, category="auth"), DOWN])
def test_nas_loss_fails_the_scan(factory, exc):
    w = _failing({f"/photo/a/{i}.jpg": jpeg(i * 8) for i in range(12)}, exc, fail_from=2)
    with pytest.raises(type(exc)):
        run_scan(factory, w, "/photo")
    job = _jobs(factory)[0]
    assert job.state == "failed" and job.new_photos == 2 and job.error


def test_single_bad_file_is_reported_but_scan_finishes(factory):
    files = {"/photo/a/1.jpg": jpeg(0), "/photo/a/2.jpg": jpeg(90), "/photo/a/3.jpg": jpeg(200)}
    w = FakeWalker(files)
    read = w.read
    w.read = lambda p: read(p) if "2" not in p else (_ for _ in ()).throw(httpx.ReadTimeout("slow"))
    run_scan(factory, w, "/photo")
    job = _jobs(factory)[0]
    assert (job.state, job.new_photos, job.discovered) == ("done", 2, 3)
    assert "파일 1개" in job.error


def test_login_failure_leaves_one_failed_job(factory, scanner, monkeypatch):
    def fail():
        raise DOWN

    monkeypatch.setattr(dsm, "get_shared_client", fail)
    for _ in range(3):
        with pytest.raises(httpx.ConnectError):
            scanner.scan("/photo/a")
    jobs = _jobs(factory)
    assert [j.state for j in jobs] == ["failed"]
    assert json.loads(jobs[0].folders) == [{"kind": "dsm", "path": "/photo/a"}]


def test_walk_stops_on_login_failure_and_distrusts_missing_share(monkeypatch):
    c = DSMClient("http://nas:5000")

    def listing(code, category="general"):
        def _f(*_a, **_k):
            raise DSMError(code, category=category)

        return _f

    monkeypatch.setattr(c, "list_folder", listing(400, "auth"))
    with pytest.raises(DSMError):
        list(c.walk("/photo/a", failed=[]))

    monkeypatch.setattr(c, "list_folder", listing(408))
    monkeypatch.setattr(c, "list_shares", lambda: [{"name": "photo"}])
    failed: list[str] = []
    list(c.walk("/photo/a", failed=failed))
    assert failed == []  # 폴더만 없어짐
    monkeypatch.setattr(c, "list_shares", lambda: [{"name": "home"}])
    list(c.walk("/photo/a", failed=failed))
    assert failed == ["/photo/a"]  # 공유 폴더가 통째로 안 보임 — 사라졌다고 보지 않는다


def test_returning_photo_is_evaluated(factory):
    w = FakeWalker({"/photo/a/1.jpg": jpeg(10)})
    run_scan(factory, w, "/photo")
    with factory() as s:
        s.query(EvalJob).one().state = "failed"
        s.query(Photo).one().state = "missing"
        s.commit()
    run_scan(factory, w, "/photo")
    with factory() as s:
        assert s.query(Photo).one().state == "active"
        assert sorted(j.state for j in s.query(EvalJob)) == ["failed", "pending"]


def test_full_rescan_covers_saved_roots_and_stops_when_nas_is_down(
    factory, add_photo, scanner, monkeypatch, inline_threads
):
    for i in range(4):
        add_photo(f"/photo/x/{i}/a.jpg")
    with factory() as s:
        set_value(s, SCAN_DSM_PATHS, json.dumps(["photo/y"]))
    monkeypatch.setattr(dispatch, "make_dsm_scanner", lambda _f: scanner)
    seen = []

    def down(path, report=None):
        seen.append(path)
        raise DOWN

    monkeypatch.setattr(scanner, "scan", down)
    assert scheduler.maybe_auto_rescan(factory) is True
    assert len(seen) == 1  # 폴더마다 실패를 반복하지 않는다
    with factory() as s:
        assert get(s, LAST_FULL_RESCAN) is None
        assert s.query(Photo).filter_by(state="missing").count() == 0

    seen.clear()
    monkeypatch.setattr(scanner, "scan", lambda path, report=None: seen.append(path) or 1)
    assert scheduler.maybe_auto_rescan(factory) is True
    assert seen == ["/photo/x/0", "/photo/x/1", "/photo/x/2", "/photo/x/3", "/photo/y"]
    # 방금 전체 재스캔이 끝났다
    assert scheduler.maybe_auto_rescan(factory) is False


def test_small_scan_does_not_postpone_full_rescan(factory, monkeypatch):
    now = datetime.now(timezone.utc)
    with factory() as s:
        s.add(ScanJob(state="done", folders="[]", finished_at=now))
        s.commit()
        set_value(s, LAST_FULL_RESCAN, (now - timedelta(hours=30)).isoformat())
    calls = []
    monkeypatch.setattr(
        scheduler, "scan_saved_paths",
        lambda _f: calls.append(1) or {"started": {"local": 0, "dsm": 3}},
    )
    assert scheduler.maybe_auto_rescan(factory) is True and calls


def test_job_list_has_folders_and_relocate_can_be_retried(factory, client, monkeypatch):
    folders = json.dumps([{"kind": "relocate", "path": "/photo"}])
    with factory() as s:
        s.add(ScanJob(state="failed", folders=folders))
        s.commit()
    job = client.get("/api/scan/jobs").json()[0]
    assert '"relocate"' in job["folders"]

    url = f"/api/scan/jobs/{job['id']}/retry"
    monkeypatch.setattr(dispatch, "make_dsm_scanner", lambda _f: None)
    assert client.post(url).status_code == 409
    started = []
    monkeypatch.setattr(dispatch, "make_dsm_scanner", lambda _f: "scanner")
    monkeypatch.setattr(
        "app.scanner.relocate.start_relocate", lambda _f, sc, root: started.append((sc, root)) or 7
    )
    assert client.post(url).status_code == 202
    assert started == [("scanner", "/photo")]


def test_manual_scan_is_remembered(factory, client, tmp_path, monkeypatch):
    monkeypatch.setattr("app.api.scan.LocalScanner.scan", lambda *_a: None)
    for _ in range(2):
        assert client.post("/api/scan/local", json={"folder": str(tmp_path)}).status_code == 202
    with factory() as s:
        assert get_paths_list(s, "scan.local.paths") == [str(tmp_path.resolve())]


def test_mark_missing_needs_every_path_gone(factory, add_photo):
    since = datetime(2024, 1, 1)
    gone = add_photo("/photo/a/1.jpg")
    unread = add_photo("/photo/a/2.jpg")
    under_failed = add_photo("/photo/a/locked/3.jpg")
    elsewhere = add_photo("/photo/a/4.jpg", "/other/4.jpg")
    with factory() as s:
        n = mark_missing(s, NAS, ["/photo"], since, ["/photo/a/locked"], {"/photo/a/2.jpg"})
        assert n == 1
        states = {p.id: p.state for p in s.query(Photo)}
    assert states == {gone: "missing", unread: "active", under_failed: "active", elsewhere: "active"}
