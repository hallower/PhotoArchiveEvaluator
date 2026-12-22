"""NAS·GPU가 멈췄을 때 평가 큐가 통째로 실패하지 않는지."""

from __future__ import annotations

import httpx
import pytest

from app.evaluator import loop
from app.evaluator.pause import EvaluationPaused, as_pause
from app.evaluator.worker import EvaluatorWorker, count_unevaluated
from app.nas.dsm import DSMError
from app.nas.session import NASNotConfigured
from app.storage.models import EvalJob, Evaluation, Photo


@pytest.fixture
def queued(factory, add_photo):
    ids = [add_photo(f"/photo/a/{i}.jpg") for i in range(5)]
    with factory() as s:
        s.add_all(EvalJob(photo_id=i, kind="basic", state="pending") for i in ids)
        s.commit()
    return ids


def _worker(factory, exc):
    w = EvaluatorWorker(factory)

    def boom(*_a):
        raise exc

    w._read_for_photo = boom
    return w


def _jobs(factory):
    with factory() as s:
        return [(j.state, j.attempts) for j in s.query(EvalJob).order_by(EvalJob.id)]


@pytest.mark.parametrize(
    "exc",
    [
        httpx.ConnectError("[WinError 10051] unreachable"),
        httpx.ConnectTimeout("timed out"),
        NASNotConfigured("no config"),
        DSMError(400, category="auth"),
        RuntimeError("CUDA error: unspecified launch failure\nSearch for ..."),
    ],
)
def test_environment_error_keeps_queue(factory, queued, exc):
    w = _worker(factory, exc)
    for _ in range(20):
        with factory() as s, pytest.raises(EvaluationPaused):
            w._process_one(s)
    assert _jobs(factory) == [("pending", 0)] * 5


def test_photo_error_still_fails_after_three_attempts(factory, queued):
    w = _worker(factory, ValueError("broken data stream"))
    while True:
        with factory() as s:
            if not w._process_one(s):
                break
    assert _jobs(factory) == [("failed", 3)] * 5


def test_out_of_memory_is_a_photo_error():
    assert as_pause(RuntimeError("CUDA out of memory. Tried to allocate")) is None


def test_gpu_error_stops_until_restart(factory, queued, monkeypatch):
    monkeypatch.setattr(loop, "_gpu_dead", False)
    monkeypatch.setattr(loop, "_paused_reason", None)
    w = _worker(factory, RuntimeError("CUDA error: unspecified launch failure"))
    assert loop._step(w, factory) is None
    w._read_for_photo = lambda *_a: pytest.fail("must not touch the GPU again")
    assert loop._step(w, factory) is None
    assert "GPU" in loop.paused_reason()


def test_retry_failed_requeues_only_unevaluated(factory, add_photo, client):
    failed, evaluated, lost, gone = (add_photo(f"/photo/{n}.jpg") for n in "abcd")
    with factory() as s:
        for pid in (failed, evaluated, gone):
            s.add(EvalJob(photo_id=pid, kind="basic", state="failed", attempts=3))
        s.add(Evaluation(photo_id=evaluated, model_id="aesthetic", model_version="1", ai_score=50))
        s.get(Photo, gone).state = "missing"
        s.commit()
        assert count_unevaluated(s) == 2
    assert client.get("/api/eval/queue").json()["failed"] == 2
    assert client.post("/api/eval/retry-failed").json() == {"requeued": 2}
    with factory() as s:
        pending = {j.photo_id: j.attempts for j in s.query(EvalJob).filter_by(state="pending")}
        assert pending == {failed: 0, lost: 0}
        assert count_unevaluated(s) == 0
