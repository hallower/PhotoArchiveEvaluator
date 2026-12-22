"""로컬 폴더 스캔: 사라진 사진 판정, 열 수 없는 큰 이미지, 오래된 스캔 기록 정리."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from app.scanner._runner import purge_finished_scans
from app.scanner.local import LocalScanner, LocalWalker
from app.storage.models import EvalJob, Photo, ScanJob


def jpeg(color: str) -> bytes:
    out = BytesIO()
    Image.new("RGB", (40, 30), color).save(out, format="JPEG")
    return out.getvalue()


@pytest.fixture
def folder(tmp_path):
    root = tmp_path / "photos"
    (root / "sub").mkdir(parents=True)
    (root / "a.jpg").write_bytes(jpeg("red"))
    (root / "sub" / "b.JPG").write_bytes(jpeg("blue"))
    return root


def states(factory):
    with factory() as s:
        return sorted(p.state for p in s.query(Photo))


def test_deleted_local_photo_becomes_missing_and_returns(factory, folder):
    LocalScanner(factory).scan(folder)
    assert states(factory) == ["active", "active"]
    kept = (folder / "sub" / "b.JPG").read_bytes()
    (folder / "sub" / "b.JPG").unlink()
    LocalScanner(factory).scan(folder)
    assert states(factory) == ["active", "missing"]
    (folder / "sub" / "b.JPG").write_bytes(kept)
    LocalScanner(factory).scan(folder)
    assert states(factory) == ["active", "active"]


def test_empty_root_is_treated_as_unplugged_drive(factory, folder):
    LocalScanner(factory).scan(folder)
    (folder / "a.jpg").unlink()
    (folder / "sub" / "b.JPG").unlink()
    LocalScanner(factory).scan(folder)
    assert states(factory) == ["active", "active"]


def test_unlistable_subfolder_is_not_judged(factory, folder, monkeypatch):
    LocalScanner(factory).scan(folder)
    real = LocalWalker.walk

    def walk(self, root):
        for e in real(self, root):
            if Path(e.path).parent == folder:
                yield e
        self.failed_dirs.append(str(folder / "sub"))

    monkeypatch.setattr(LocalWalker, "walk", walk)
    LocalScanner(factory).scan(folder)
    assert states(factory) == ["active", "active"]


def test_oversized_image_is_registered_once(factory, folder, monkeypatch):
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 100)  # 1200화소 이미지가 한도의 2배를 넘게
    reads = []
    real = LocalWalker.read
    monkeypatch.setattr(LocalWalker, "read", lambda self, p: reads.append(p) or real(self, p))
    LocalScanner(factory).scan(folder)
    LocalScanner(factory).scan(folder)
    assert len(reads) == 2
    with factory() as s:
        assert s.query(Photo).count() == s.query(EvalJob).count() == 2


def test_purge_keeps_recent_and_failed_scans(factory):
    old = datetime.now(timezone.utc) - timedelta(days=31)
    new = datetime.now(timezone.utc)
    with factory() as s:
        for state, at in (("done", old), ("interrupted", old), ("done", new), ("failed", old)):
            s.add(ScanJob(state=state, folders="[]", finished_at=at))
        s.commit()
    assert purge_finished_scans(factory) == 2
    with factory() as s:
        assert sorted(j.state for j in s.query(ScanJob)) == ["done", "failed"]
