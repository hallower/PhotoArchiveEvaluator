"""스캔이 지운 사진을 되살리지 않는지, 실패를 성공으로 기록하지 않는지."""

from __future__ import annotations

import io
from datetime import datetime, timezone

import pytest
from PIL import Image

from app.scanner._runner import run_scan
from app.scanner.walker import FileEntry
from app.storage.models import EvalJob, ExcludedFile, Photo, PhotoPath, ScanJob

NAS = "dsm:u@nas:5000"
T0 = datetime(2024, 5, 1, tzinfo=timezone.utc)


def jpeg(color: int) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), (color, 0, 0)).save(buf, "JPEG")
    return buf.getvalue()


class FakeWalker:
    nas_id = NAS

    def __init__(self, files: dict[str, bytes]):
        self.files = dict(files)
        self.mtime = {p: T0 for p in files}
        self.failed_dirs: list[str] = []
        self.reads: list[str] = []

    def walk(self, root):
        for path in sorted(self.files):
            if path.startswith(root.rstrip("/") + "/"):
                yield FileEntry(path, len(self.files[path]), self.mtime.get(path, T0))

    def read(self, path):
        self.reads.append(path)
        return self.files[path]


@pytest.fixture
def scan(factory):
    def _scan(walker, root="/photo"):
        with factory() as s:
            return s.get(ScanJob, run_scan(factory, walker, root))

    return _scan


def _active(factory):
    with factory() as s:
        return sorted(
            p.path for p in s.query(PhotoPath).join(Photo).filter(Photo.state == "active")
        )


def _photo_id(factory, path):
    with factory() as s:
        return s.query(PhotoPath).filter_by(path=path).one().photo_id


def test_deleted_photo_stays_deleted_even_when_moved(factory, client, scan):
    w = FakeWalker({"/photo/a/1.jpg": jpeg(10), "/photo/a/2.jpg": jpeg(200)})
    assert scan(w).new_photos == 2
    client.request("DELETE", "/api/photos", json={"ids": [_photo_id(factory, "/photo/a/1.jpg")]})

    w.reads.clear()
    assert scan(w).new_photos == 0
    assert w.reads == []  # 제외된 파일은 내려받지도 않는다

    w.files["/photo/b/1.jpg"] = w.files.pop("/photo/a/1.jpg")
    assert scan(w).new_photos == 0
    w.reads.clear()
    scan(w)
    assert w.reads == [] and _active(factory) == ["/photo/a/2.jpg"]


def test_edited_file_is_a_new_photo(factory, client, scan):
    w = FakeWalker({"/photo/a/1.jpg": jpeg(10)})
    scan(w)
    client.request("DELETE", "/api/photos", json={"ids": [_photo_id(factory, "/photo/a/1.jpg")]})
    w.files["/photo/a/1.jpg"] = jpeg(99)
    w.mtime["/photo/a/1.jpg"] = datetime(2025, 1, 1, tzinfo=timezone.utc)
    assert scan(w).new_photos == 1
    with factory() as s:
        assert s.query(ExcludedFile).count() == 0


def test_deleted_folder_excludes_only_that_place(factory, client, scan):
    w = FakeWalker({"/photo/a/1.jpg": jpeg(10)})
    scan(w)
    r = client.request("DELETE", "/api/settings/scanned-paths", json={"nas_id": NAS, "path": "/photo/a"})
    assert r.json()["deleted_photos"] == 1
    assert scan(w).new_photos == 0
    w.files["/photo/b/1.jpg"] = w.files["/photo/a/1.jpg"]
    assert scan(w).new_photos == 1
    assert _active(factory) == ["/photo/b/1.jpg"]


def test_restore(factory, client, scan, monkeypatch):
    started = []
    monkeypatch.setattr("app.scanner.dispatch.start_scan", lambda _f, item: started.append(item) or True)
    w = FakeWalker({"/photo/a/1.jpg": jpeg(10), "/photo/a/sub/2.jpg": jpeg(200)})
    scan(w)
    ids = [_photo_id(factory, p) for p in w.files]
    client.request("DELETE", "/api/photos", json={"ids": ids})
    assert [f["count"] for f in client.get("/api/settings/excluded").json()["folders"]] == [1, 1]
    r = client.post("/api/settings/excluded/restore", json={"nas_id": NAS, "path": "/photo/a"})
    assert r.json() == {"restored": 1, "scan_started": True}
    assert started == [{"kind": "dsm", "path": "/photo/a"}]
    assert scan(w).new_photos == 1
    assert _active(factory) == ["/photo/a/1.jpg"]
    with factory() as s:
        assert s.query(EvalJob).filter_by(state="pending").count() == 1
