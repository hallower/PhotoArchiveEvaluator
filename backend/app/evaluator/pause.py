"""평가를 잠시 멈춰야 하는 환경 오류와, 사진 한 장의 오류를 구분한다.

NAS가 꺼졌거나 GPU가 죽었으면 어떤 사진을 넣어도 실패한다. 이것을 사진의 실패로 세면
잡마다 3회 시도를 순식간에 소진해 대기 중이던 큐 전체가 failed가 된다. 이런 오류는
잡을 대기열로 되돌리고 루프가 쉬게 한다.
"""

from __future__ import annotations

import httpx

from ..nas.dsm import DSMError, redact_sid
from ..nas.session import NASNotConfigured

NAS_BACKOFF_SEC = 60


class EvaluationPaused(Exception):
    """환경 문제로 평가를 계속할 수 없음. fatal이면 서버를 재시작해야 풀린다."""

    def __init__(self, reason: str, *, fatal: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.fatal = fatal


def as_pause(exc: BaseException) -> EvaluationPaused | None:
    """환경 오류면 EvaluationPaused로 바꿔 돌려준다. 사진 탓일 수 있는 오류면 None."""
    if isinstance(exc, EvaluationPaused):
        return exc
    detail = redact_sid(str(exc))[:300]
    if isinstance(exc, NASNotConfigured):
        return EvaluationPaused(f"NAS 설정이 없습니다: {detail}")
    if isinstance(exc, DSMError) and exc.category == "auth":
        return EvaluationPaused(f"NAS에 로그인할 수 없습니다: {detail}")
    # 연결 자체가 안 되는 경우만. ReadTimeout은 큰 파일 하나의 문제일 수 있어 사진 실패로 센다
    # (NAS가 정말 꺼졌다면 다음 시도는 연결 오류가 된다).
    if isinstance(exc, (httpx.NetworkError, httpx.ConnectTimeout, httpx.PoolTimeout)):
        return EvaluationPaused(f"NAS에 연결할 수 없습니다: {detail or type(exc).__name__}")
    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 503:
        return EvaluationPaused("NAS가 준비되지 않았습니다 (HTTP 503)")
    # CUDA 컨텍스트가 깨지면(launch failure 등) 프로세스가 끝날 때까지 모든 GPU 호출이 실패한다.
    # 메모리 부족("CUDA out of memory")은 큰 사진 하나의 문제일 수 있으므로 여기 포함하지 않는다.
    if isinstance(exc, RuntimeError) and "CUDA error" in str(exc):
        return EvaluationPaused(
            f"GPU 오류 — 서버를 재시작하세요: {detail.splitlines()[0]}", fatal=True
        )
    return None
