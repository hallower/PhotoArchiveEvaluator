"""백업: 중복 실행 방지, 오래된 사본 정리, NAS 실패 표시, 자동 백업 주기."""

from __future__ import annotations

import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.api import backup
from app.config import settings
from app.nas.session import NASNotConfigured
from app.settings_store import BACKUP_AUTO_DAYS, set_value
from app.storage.models import Backup


class FakeNas:
    def __init__(self):
        self.files: set[str] = set()

    def delete_file(self, path: str) -> None:
        self.files.remove(path)


@pytest.fixture
def nas(factory, monkeypatch):
    fake = FakeNas()
    monkeypatch.setattr(backup, "get_shared_client", lambda: fake)
    monkeypatch.setattr(backup, "_ensure_dsm_dir", lambda client, path: None)
    monkeypatch.setattr(backup, "_upload_to_dsm", lambda client, f, dest: fake.files.add(dest))
    return fake


def run_backup(factory) -> Backup:
    bid = backup.start_backup()
    assert bid is not None
    assert backup._running.acquire(timeout=30)
    backup._running.release()
    with factory() as s:
        return s.get(Backup, bid)


def add_row(factory, path=None, state="done", age=timedelta(0)) -> None:
    with factory() as s:
        s.add(Backup(state=state, nas_path=path, started_at=datetime.now(timezone.utc) - age))
        s.commit()


def test_keeps_only_recent_copies_per_location(factory, nas, tmp_path):
    local = tmp_path / "keep.sqlite"
    local.write_bytes(b"x")
    add_row(factory, f"local:{local}")
    for i in range(6):
        path = f"{backup.BACKUP_DIR_ON_NAS}/old{i}.sqlite"
        nas.files.add(path)
        add_row(factory, path)
    done = run_backup(factory)
    assert (done.state, done.error) == ("done", None)
    assert len(nas.files) == backup.KEEP_COPIES
    assert done.nas_path in nas.files
    assert f"{backup.BACKUP_DIR_ON_NAS}/old0.sqlite" not in nas.files
    assert local.exists()


@pytest.mark.parametrize("exc,noted", [(OSError("nas down"), True), (NASNotConfigured("none"), False)])
def test_local_fallback_is_a_usable_copy_and_says_why(factory, monkeypatch, add_photo, exc, noted):
    def fail():
        raise exc

    monkeypatch.setattr(backup, "get_shared_client", fail)
    add_photo("/photo/a.jpg")
    done = run_backup(factory)
    assert done.state == "done"
    assert (done.error is not None) == noted
    con = sqlite3.connect(done.nas_path.removeprefix("local:"))
    assert con.execute("select count(*) from photos").fetchone() == (1,)
    con.close()
    Path(done.nas_path.removeprefix("local:")).unlink()


def test_second_backup_is_rejected_while_running(factory, client, nas, monkeypatch):
    monkeypatch.setattr(backup, "_run_backup", lambda bid: time.sleep(0.5))
    assert client.post("/api/backup").status_code == 202
    assert client.post("/api/backup").status_code == 409
    assert backup._running.acquire(timeout=30)
    backup._running.release()


def test_restart_marks_running_backup_failed_and_removes_snapshot(factory):
    leftover = settings.data_dir / "db_dump_20200101_000000.sqlite"
    leftover.write_bytes(b"x")
    add_row(factory, state="running")
    assert backup.recover_interrupted() == 1
    assert not leftover.exists()
    with factory() as s:
        assert s.query(Backup).one().state == "failed"


@pytest.mark.parametrize("days,state,age,starts", [
    (0, None, None, False),
    (1, None, None, True),
    (7, "done", timedelta(days=6), False),
    (7, "done", timedelta(days=8), True),
    (7, "failed", timedelta(hours=1), False),
    (7, "failed", timedelta(hours=7), True),
])
def test_auto_backup_interval(factory, monkeypatch, days, state, age, starts):
    with factory() as s:
        set_value(s, BACKUP_AUTO_DAYS, str(days))
    if state:
        add_row(factory, state=state, age=age)
    monkeypatch.setattr(backup, "start_backup", lambda: 1)
    assert backup.maybe_auto_backup() is starts
