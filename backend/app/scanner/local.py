"""로컬 디스크 폴더 스캐너.

LocalWalker(파일 시스템 walk + read)를 _runner.run_scan에 전달한다.
DSM 어댑터(scanner/dsm.py)는 동일 흐름을 DSMWalker로 사용.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy.orm import Session

from ._runner import run_scan
from .walker import FileEntry

log = logging.getLogger(__name__)

JPG_SUFFIXES = {".jpg", ".jpeg"}


class LocalWalker:
    nas_id: str

    def __init__(self, nas_id: str = "local") -> None:
        self.nas_id = nas_id

    def walk(self, root: str) -> Iterator[FileEntry]:
        for p in Path(root).rglob("*"):
            try:
                if not (p.is_file() and p.suffix.lower() in JPG_SUFFIXES):
                    continue
                st = p.stat()
            except OSError as exc:
                log.warning("walk error %s: %s", p, exc)
                continue
            yield FileEntry(
                path=str(p),
                size_bytes=st.st_size,
                mtime=datetime.fromtimestamp(int(st.st_mtime), tz=timezone.utc),
            )

    def read(self, path: str) -> bytes:
        return Path(path).read_bytes()


_ACTIVE_SCANS: set[tuple[str, str]] = set()
_ACTIVE_GUARD = threading.Lock()


class LocalScanner:
    """로컬 폴더 스캐너. 외부 API는 기존과 동일하게 유지."""

    def __init__(
        self,
        session_factory: Callable[[], Session],
        nas_id: str = "local",
    ) -> None:
        self._session_factory = session_factory
        self._walker = LocalWalker(nas_id=nas_id)

    @property
    def nas_id(self) -> str:
        return self._walker.nas_id

    def scan(self, root: str | Path) -> int:
        # 같은 폴더를 동시에 두 번 스캔하면 같은 사진을 함께 삽입하다 한쪽이 실패한다.
        key = (self.nas_id, str(Path(root).resolve()))
        with _ACTIVE_GUARD:
            if key in _ACTIVE_SCANS:
                log.info("local scan already running, skip duplicate: %s", key[1])
                return -1
            _ACTIVE_SCANS.add(key)
        try:
            return run_scan(self._session_factory, self._walker, str(root))
        finally:
            with _ACTIVE_GUARD:
                _ACTIVE_SCANS.discard(key)
