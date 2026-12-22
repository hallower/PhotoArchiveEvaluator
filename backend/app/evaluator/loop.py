"""연속 평가 워커.

main.py의 lifespan에서 시작되는 daemon 스레드 풀. eval_jobs(state='pending')이 있으면
처리하고, 없으면 짧게 sleep 후 재시도.

다중 워커 동시 처리:
- 단일 EvaluatorWorker 인스턴스를 N개 스레드가 공유 (DSM 세션·모델 공유)
- _process_one의 race-safe UPDATE로 잡 청구 충돌 방지
- worker.py의 _gpu_lock으로 GPU forward 직렬화 — 다운로드/DB는 병렬

워커 수는 settings의 eval.max_workers로 조정. 기본 2 (단일 GPU + I/O 오버랩 sweet spot).

NAS 연결·로그인·GPU 오류(evaluator/pause.py)가 나면 잡을 되돌리고 쉰다. 멈춘 이유는
paused_reason()으로 화면에 보여 준다.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable

from sqlalchemy.orm import Session

from ..settings_store import get_max_workers
from ..storage.db import SessionLocal
from . import reembed
from .pause import NAS_BACKOFF_SEC, EvaluationPaused
from .worker import EvaluatorWorker

log = logging.getLogger(__name__)

IDLE_SLEEP_SEC = 5
START_DELAY_SEC = 20

_threads: list[threading.Thread] = []
_worker: EvaluatorWorker | None = None

# 쉬는 스레드들을 한꺼번에 깨우기 위한 조건 변수. _wake_gen이 바뀌면 깨어난다.
_cond = threading.Condition()
_stopping = False
_wake_gen = 0
_paused_reason: str | None = None
_gpu_dead = False


def start(session_factory: Callable[[], Session]) -> None:
    global _worker, _stopping, _paused_reason, _gpu_dead
    if is_running():
        return
    with _cond:
        _stopping = False
        _paused_reason = None
        _gpu_dead = False
    _threads.clear()

    with SessionLocal() as s:
        n = get_max_workers(s)

    _worker = EvaluatorWorker(session_factory)
    for i in range(n):
        t = threading.Thread(
            target=_thread_loop,
            args=(_worker, session_factory),
            daemon=True,
            name=f"eval-worker-{i}",
        )
        t.start()
        _threads.append(t)
    log.info("evaluator loop started: %d worker(s)", n)


def stop() -> None:
    # NAS 연결은 공유 클라이언트(nas/session.py)라 여기서 닫지 않는다.
    global _stopping
    with _cond:
        _stopping = True
        _cond.notify_all()
    log.info("evaluator loop stopping")


def is_running() -> bool:
    return any(t.is_alive() for t in _threads)


def wake() -> None:
    """쉬고 있는 워커를 바로 깨운다. 워커 수는 늘리지 않는다."""
    global _wake_gen
    with _cond:
        _wake_gen += 1
        _cond.notify_all()


def paused_reason() -> str | None:
    """환경 문제로 평가가 멈춰 있으면 그 이유."""
    return _paused_reason


def _rest(seconds: float | None) -> bool:
    """seconds 동안 쉰다(None이면 종료될 때까지). 종료 중이면 True."""
    with _cond:
        gen = _wake_gen
        _cond.wait_for(
            lambda: _stopping or (seconds is not None and _wake_gen != gen), timeout=seconds
        )
        return _stopping


def _step(worker: EvaluatorWorker, session_factory: Callable[[], Session]) -> float | None:
    """한 장 처리하고 다음까지 쉴 시간(초)을 돌려준다. None이면 재시작 전까지 쉰다."""
    global _paused_reason, _gpu_dead
    if _gpu_dead:
        return None
    try:
        with session_factory() as s:
            got = worker._process_one(s)
        if not got:
            # 평가 큐가 비었을 때만 기존 사진을 새 임베딩 모델로 재임베딩
            with session_factory() as s:
                got = reembed.process_one(worker, s)
    except EvaluationPaused as exc:
        if exc.reason != _paused_reason:
            log.warning("evaluation paused: %s", exc.reason)
        _paused_reason = exc.reason
        if exc.fatal:
            _gpu_dead = True
            return None
        return NAS_BACKOFF_SEC
    except Exception:  # noqa: BLE001
        log.exception("evaluator iteration failed")
        return IDLE_SLEEP_SEC
    if _paused_reason is not None and not _gpu_dead:
        log.info("evaluation resumed")
        _paused_reason = None
    return 0 if got else IDLE_SLEEP_SEC


def _thread_loop(worker: EvaluatorWorker, session_factory: Callable[[], Session]) -> None:
    if _rest(START_DELAY_SEC):
        return
    while not _stopping:
        pause = _step(worker, session_factory)
        if pause == 0:
            continue
        if _rest(pause):
            break
