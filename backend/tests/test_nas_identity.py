"""NAS 주소·계정이 바뀌어도 원본을 다시 내려받지 않고 기존 경로를 이어받는지."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.nas import identity
from app.nas.dsm import DSMClient
from app.storage.models import ExcludedFile, PhotoPath

OLD, NEW = "dsm:u@old:5000", "dsm:u@new:5000"
MTIME = datetime(2020, 1, 1)
UNIX = int(MTIME.replace(tzinfo=timezone.utc).timestamp())


class Nas:
    def __init__(self, files):
        self.files = files

    def stat_files(self, paths):
        return {p: self.files[p] for p in paths if p in self.files}


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(identity, "_checked", set())


def nas_ids(factory):
    with factory() as s:
        return sorted((p.path, p.nas_id) for p in s.query(PhotoPath))


def test_takes_over_paths_of_the_same_nas(factory, add_photo):
    for i in range(10):
        add_photo(f"/photo/{i}.jpg", nas_id=OLD)
    with factory() as s:  # 바뀐 뒤의 스캔이 이미 새 nas_id로 등록한 경로
        pid = s.query(PhotoPath).filter_by(path="/photo/0.jpg").one().photo_id
        s.add(PhotoPath(photo_id=pid, nas_id=NEW, path="/photo/0.jpg", size_bytes=10, mtime=MTIME))
        s.add(ExcludedFile(nas_id=OLD, path="/photo/x.jpg", size_bytes=1, mtime=MTIME, sha256="x"))
        s.commit()
    nas = Nas({f"/photo/{i}.jpg": (10, UNIX) for i in range(9)})  # 하나는 그 사이 지워짐
    assert identity.adopt_moved_paths(factory, nas, NEW) == 9
    assert nas_ids(factory) == [(f"/photo/{i}.jpg", NEW) for i in range(10)]
    with factory() as s:
        assert s.query(ExcludedFile).one().nas_id == NEW


@pytest.mark.parametrize("files", [
    {},
    {f"/photo/{i}.jpg": (99, UNIX) for i in range(5)},
    {f"/photo/{i}.jpg": (10, UNIX + 60) for i in range(5)},
])
def test_leaves_a_different_nas_alone(factory, add_photo, files):
    for i in range(5):
        add_photo(f"/photo/{i}.jpg", nas_id=OLD)
    assert identity.adopt_moved_paths(factory, Nas(files), NEW) == 0
    assert {n for _, n in nas_ids(factory)} == {OLD}


def test_stat_files_skips_missing_entries(monkeypatch):
    c = DSMClient("http://nas:5000")
    monkeypatch.setattr(c, "_call", lambda *a, **k: {"files": [
        {"path": "/photo/a.jpg", "additional": {"size": 10, "time": {"mtime": UNIX}}},
        {"path": "/photo/b.jpg", "code": 408},
    ]})
    assert c.stat_files(["/photo/a.jpg", "/photo/b.jpg"]) == {"/photo/a.jpg": (10, UNIX)}
