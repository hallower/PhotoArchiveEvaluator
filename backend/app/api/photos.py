"""사진 라이브러리 API.

GET /api/photos              — 필터/정렬/페이지네이션 목록
GET /api/photos/{id}         — 단일 사진 + 평가 이력
GET /api/photos/{id}/thumb   — 썸네일 (생성·캐싱)
"""

from __future__ import annotations

import io
import logging
import os
import threading
import time
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import FileResponse
from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy import asc, desc, func, select
from sqlalchemy.orm import Session, aliased

from pydantic import BaseModel, Field

from ..auth.dependencies import require_auth
from ..config import settings
from ..evaluator.cluster import cluster_by_phash_cached, group_clusters
from ..nas.dsm import redact_sid
from ..nas.session import open_dsm_client
from ..storage.db import get_session
from ..storage.models import (
    AdvancedReview,
    Evaluation,
    Photo,
    PhotoPath,
    PhotoTag,
    Tag,
    UserScore,
)

log = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/photos",
    tags=["photos"],
    dependencies=[Depends(require_auth)],
)

THUMB_SIZES = {200, 400, 800}
DEFAULT_THUMB_SIZE = 400

_SORT_OPTIONS = {
    "-taken_at",
    "taken_at",
    "-score",
    "score",
    "-final",
    "final",
    "-prompt",
    "prompt",
    "-doc",
    "doc",
    "-id",
    "id",
}


@router.get("")
def list_photos(
    session: Session = Depends(get_session),
    limit: int = Query(50, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    min_score: float | None = Query(80.0),
    max_score: float | None = Query(None),
    camera: str | None = None,
    q: str | None = Query(None, description="키워드: camera/lens/path 부분 일치"),
    has_advanced: bool | None = Query(
        None, description="True=고급 평가 있는 것만, False=없는 것만, None=전체"
    ),
    cluster: bool = Query(
        False, description="True면 pHash 기반으로 유사 사진을 묶어서 반환"
    ),
    cluster_distance: int = Query(
        8, ge=0, le=32, description="클러스터링 hamming 임계값 (0=동일, 8=기본, 클수록 느슨)"
    ),
    sort: str = "-taken_at",
) -> dict:
    if sort not in _SORT_OPTIONS:
        sort = "-taken_at"

    # 점수 종류별로 사진마다 최신 evaluation 1행을 붙인다. 전체 evaluations를 GROUP BY 하지
    # 않고, 활성 사진마다 (photo_id, model_id) 인덱스로 최신 id를 찾는다(상관 서브쿼리) —
    # evaluations가 사진 수의 몇 배로 쌓여도 활성 사진 수에만 비례한다.
    def _latest_eval_id(model_cond):
        return (
            select(func.max(Evaluation.id))
            .where(Evaluation.photo_id == Photo.id, model_cond)
            .correlate(Photo)
            .scalar_subquery()
        )

    # 미학(aesthetic) 점수: clip-prompt / clip-documentary 가 아닌 최신 1행
    e = aliased(Evaluation)
    aest_id = _latest_eval_id(Evaluation.model_id.notin_(("clip-prompt", "clip-documentary")))
    # prompt 점수: model_id == 'clip-prompt' 의 최신 1행
    pe = aliased(Evaluation)
    prompt_id = _latest_eval_id(Evaluation.model_id == "clip-prompt")
    # documentary 점수: model_id == 'clip-documentary' 의 최신 1행
    de = aliased(Evaluation)
    doc_id = _latest_eval_id(Evaluation.model_id == "clip-documentary")

    # 고급 평가 횟수: 카드에 배지로 표시하기 위한 사진별 카운트
    adv_sub = (
        select(
            AdvancedReview.photo_id.label("photo_id"),
            func.count(AdvancedReview.id).label("adv_count"),
        )
        .group_by(AdvancedReview.photo_id)
        .subquery()
    )

    final_score = func.coalesce(UserScore.score, e.ai_score)

    base = (
        select(
            Photo.id,
            Photo.sha256,
            Photo.phash,
            Photo.taken_at,
            Photo.camera_make,
            Photo.camera_model,
            Photo.lens_model,
            Photo.iso,
            Photo.aperture,
            Photo.shutter,
            Photo.focal_mm,
            Photo.gps_lat,
            Photo.gps_lon,
            Photo.width,
            Photo.height,
            Photo.size_bytes,
            e.ai_score,
            e.raw_score,
            e.model_id.label("eval_model_id"),
            pe.ai_score.label("prompt_score"),
            pe.raw_score.label("prompt_raw"),
            de.ai_score.label("documentary_score"),
            de.raw_score.label("documentary_raw"),
            UserScore.score.label("user_score"),
            final_score.label("final_score"),
            func.coalesce(adv_sub.c.adv_count, 0).label("advanced_review_count"),
        )
        .select_from(Photo)
        .outerjoin(e, e.id == aest_id)
        .outerjoin(pe, pe.id == prompt_id)
        .outerjoin(de, de.id == doc_id)
        .outerjoin(UserScore, UserScore.photo_id == Photo.id)
        .outerjoin(adv_sub, adv_sub.c.photo_id == Photo.id)
        .where(Photo.state == "active")
    )

    if min_score is not None:
        # 사용자 점수가 있으면 그것을 임계값 비교에 사용
        base = base.where(final_score >= min_score)
    if max_score is not None:
        base = base.where(final_score <= max_score)
    if camera:
        base = base.where(Photo.camera_model == camera)
    if q:
        # 키워드: camera_model / lens_model / 사진 경로(photo_paths) 부분 일치 (OR)
        like = f"%{q}%"
        path_subq = select(PhotoPath.photo_id).where(PhotoPath.path.like(like))
        base = base.where(
            (Photo.camera_model.like(like))
            | (Photo.lens_model.like(like))
            | (Photo.id.in_(path_subq))
        )
    if has_advanced is True:
        base = base.where(adv_sub.c.adv_count > 0)
    elif has_advanced is False:
        base = base.where(
            (adv_sub.c.adv_count.is_(None)) | (adv_sub.c.adv_count == 0)
        )

    sort_col = {
        "-taken_at": desc(Photo.taken_at),
        "taken_at": asc(Photo.taken_at),
        "-score": desc(e.ai_score),
        "score": asc(e.ai_score),
        "-final": desc(final_score),
        "final": asc(final_score),
        "-prompt": desc(pe.ai_score),
        "prompt": asc(pe.ai_score),
        "-doc": desc(de.ai_score),
        "doc": asc(de.ai_score),
        "-id": desc(Photo.id),
        "id": asc(Photo.id),
    }[sort]

    def _row_to_photo(r) -> dict:
        return {
            "type": "photo",
            "id": r.id,
            "sha256": r.sha256,
            "taken_at": r.taken_at.isoformat() if r.taken_at else None,
            "camera_make": r.camera_make,
            "camera_model": r.camera_model,
            "lens_model": r.lens_model,
            "iso": r.iso,
            "aperture": r.aperture,
            "shutter": r.shutter,
            "focal_mm": r.focal_mm,
            "gps_lat": r.gps_lat,
            "gps_lon": r.gps_lon,
            "width": r.width,
            "height": r.height,
            "size_bytes": r.size_bytes,
            "score": r.ai_score,
            "raw_score": r.raw_score,
            "eval_model_id": r.eval_model_id,
            "prompt_score": r.prompt_score,
            "prompt_raw": r.prompt_raw,
            "documentary_score": r.documentary_score,
            "documentary_raw": r.documentary_raw,
            "user_score": r.user_score,
            "final_score": r.final_score,
            "advanced_review_count": int(r.advanced_review_count or 0),
            "thumb_url": f"/api/photos/{r.id}/thumb",
        }

    if not cluster:
        # 동점(같은 촬영일·점수)일 때 순서가 매번 달라지면 페이지 사이에 중복·누락이 생긴다.
        paged = base.order_by(sort_col, desc(Photo.id)).offset(offset).limit(limit)
        total = session.execute(select(func.count()).select_from(base.subquery())).scalar() or 0
        rows = session.execute(paged).all()
        return {
            "items": [_row_to_photo(r) for r in rows],
            "total": total,
            "limit": limit,
            "offset": offset,
        }

    # 클러스터 모드: 필터링된 전체 행을 가져와 pHash로 묶고, 그 다음 sort/page.
    # 정렬은 클러스터 단위로 적용 (대표 = 가장 높은 final_score 멤버).
    all_rows = session.execute(base.order_by(sort_col, desc(Photo.id))).all()
    cluster_map = cluster_by_phash_cached(
        ((r.id, r.phash) for r in all_rows), max_distance=cluster_distance
    )
    groups = group_clusters(cluster_map)
    rows_by_id = {r.id: r for r in all_rows}
    # 멤버를 현재 정렬 순서대로 두고 점수로 안정 정렬 — 동점이면 정렬 순서를 따른다.
    sort_pos = {r.id: i for i, r in enumerate(all_rows)}

    def _final_or_zero(r) -> float:
        return float(r.final_score) if r.final_score is not None else 0.0

    items_full: list[dict] = []
    seen_roots: set[int] = set()
    # all_rows는 sort 기준으로 이미 정렬됨 — 처음 등장 순서가 곧 출력 순서.
    for r in all_rows:
        root = cluster_map.get(r.id, r.id)
        if root in seen_roots:
            continue
        seen_roots.add(root)
        member_ids = groups.get(root, [r.id])
        if len(member_ids) <= 1:
            items_full.append(_row_to_photo(r))
            continue
        members_rows = sorted(
            (rows_by_id[mid] for mid in member_ids if mid in rows_by_id),
            key=lambda mr: sort_pos[mr.id],
        )
        members_rows.sort(key=_final_or_zero, reverse=True)
        members_serialized = [_row_to_photo(mr) for mr in members_rows]
        items_full.append(
            {
                "type": "cluster",
                "cluster_id": int(root),
                "count": len(members_serialized),
                "members": members_serialized,
            }
        )

    total = len(items_full)
    items_paged = items_full[offset : offset + limit]
    return {
        "items": items_paged,
        "total": total,
        "limit": limit,
        "offset": offset,
        "clustered": True,
    }


@router.get("/score-distribution")
def score_distribution(
    bins: int = Query(20, ge=5, le=50, description="히스토그램 구간 수"),
    session: Session = Depends(get_session),
) -> dict:
    """라이브러리의 final_score(=user_score ?? aesthetic ai_score) 분포.

    설정 페이지의 임계값 선택을 돕기 위한 히스토그램 데이터. 0–100 스케일 기준.
    """
    aest_sub = (
        select(Evaluation.photo_id, func.max(Evaluation.id).label("eval_id"))
        .where(Evaluation.model_id.notin_(("clip-prompt", "clip-documentary")))
        .group_by(Evaluation.photo_id)
        .subquery()
    )
    e = aliased(Evaluation)
    final_score = func.coalesce(UserScore.score, e.ai_score)

    rows = session.execute(
        select(final_score)
        .select_from(Photo)
        .outerjoin(aest_sub, aest_sub.c.photo_id == Photo.id)
        .outerjoin(e, e.id == aest_sub.c.eval_id)
        .outerjoin(UserScore, UserScore.photo_id == Photo.id)
        .where(Photo.state == "active")
    ).all()

    scores = [float(r[0]) for r in rows if r[0] is not None]
    bin_edges = [round(i * 100.0 / bins, 4) for i in range(bins + 1)]
    counts = [0] * bins
    for s in scores:
        if s < 0:
            idx = 0
        elif s >= 100:
            idx = bins - 1
        else:
            idx = int(s * bins / 100.0)
            if idx >= bins:
                idx = bins - 1
        counts[idx] += 1

    return {
        "bins": bins,
        "edges": bin_edges,
        "counts": counts,
        "total": len(scores),
        "unscored": sum(1 for r in rows if r[0] is None),
        "min": min(scores) if scores else None,
        "max": max(scores) if scores else None,
        "mean": (sum(scores) / len(scores)) if scores else None,
    }


@router.get("/search")
def semantic_search(
    q: str,
    limit: int = Query(50, ge=1, le=500),
    session: Session = Depends(get_session),
) -> dict:
    """텍스트 쿼리(한국어 가능) → 텍스트 임베딩 → 저장된 이미지 임베딩과 cosine similarity.

    임베딩 행렬은 메모리에 캐시된다(ai/vector_search.py). SigLIP 2 재임베딩 과도기에는
    아직 CLIP 임베딩만 있는 사진도 함께 찾는다.
    """
    query = q.strip()
    if not query:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "empty query")

    from ..ai.vector_search import search as vector_search

    hits = vector_search(session, query, limit)
    if not hits:
        return {"items": [], "total": 0, "query": query}
    top_ids = [pid for pid, _ in hits]
    top_sims = [sim for _, sim in hits]

    # 사진 정보 hydrate (id 순 보존)
    photos = session.execute(select(Photo).where(Photo.id.in_(top_ids))).scalars().all()
    by_id = {p.id: p for p in photos}

    items: list[dict] = []
    for pid, sim in zip(top_ids, top_sims, strict=True):
        p = by_id.get(pid)
        if p is None:
            continue
        items.append(
            {
                "id": p.id,
                "similarity": sim,
                "taken_at": p.taken_at.isoformat() if p.taken_at else None,
                "camera_model": p.camera_model,
                "width": p.width,
                "height": p.height,
                "thumb_url": f"/api/photos/{p.id}/thumb",
            }
        )

    return {"items": items, "total": len(items), "query": query}


@router.get("/{photo_id}")
def get_photo(photo_id: int, session: Session = Depends(get_session)) -> dict:
    photo = session.get(Photo, photo_id)
    if photo is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "photo not found")

    evals = (
        session.execute(
            select(Evaluation)
            .where(Evaluation.photo_id == photo_id)
            .order_by(Evaluation.created_at.desc())
        )
        .scalars()
        .all()
    )
    paths = (
        session.execute(
            select(PhotoPath.id, PhotoPath.path, PhotoPath.nas_id, PhotoPath.last_seen_at, PhotoPath.size_bytes)
            .where(PhotoPath.photo_id == photo_id)
            .order_by(PhotoPath.id)
        ).all()
    )

    user_score = session.execute(
        select(UserScore).where(UserScore.photo_id == photo_id)
    ).scalar_one_or_none()

    tag_rows = session.execute(
        select(Tag.name, PhotoTag.confidence)
        .join(PhotoTag, PhotoTag.tag_id == Tag.id)
        .where(PhotoTag.photo_id == photo_id)
        .order_by(PhotoTag.confidence.desc())
    ).all()

    return {
        "id": photo.id,
        "sha256": photo.sha256,
        "phash": photo.phash,
        "size_bytes": photo.size_bytes,
        "width": photo.width,
        "height": photo.height,
        "mime_type": photo.mime_type,
        "taken_at": photo.taken_at.isoformat() if photo.taken_at else None,
        "camera_make": photo.camera_make,
        "camera_model": photo.camera_model,
        "lens_model": photo.lens_model,
        "iso": photo.iso,
        "aperture": photo.aperture,
        "shutter": photo.shutter,
        "focal_mm": photo.focal_mm,
        "gps_lat": photo.gps_lat,
        "gps_lon": photo.gps_lon,
        "state": photo.state,
        "first_seen_at": photo.first_seen_at.isoformat() if photo.first_seen_at else None,
        "last_seen_at": photo.last_seen_at.isoformat() if photo.last_seen_at else None,
        "paths": [
            {
                "id": p.id,
                "nas_id": p.nas_id,
                "path": p.path,
                "size_bytes": p.size_bytes,
                "last_seen_at": p.last_seen_at.isoformat(),
            }
            for p in paths
        ],
        "evaluations": [
            {
                "id": ev.id,
                "model_id": ev.model_id,
                "model_version": ev.model_version,
                "ai_score": ev.ai_score,
                "raw_score": ev.raw_score,
                "confidence": ev.confidence,
                "caption": ev.caption,
                "created_at": ev.created_at.isoformat(),
            }
            for ev in evals
        ],
        "user_score": user_score.score if user_score else None,
        "user_note": user_score.note if user_score else None,
        "tags": [{"name": n, "confidence": c} for n, c in tag_rows],
        "thumb_url": f"/api/photos/{photo.id}/thumb",
    }


class _UserScoreIn(BaseModel):
    score: float = Field(ge=0.0, le=100.0)
    note: str | None = None


class _BulkDeleteIn(BaseModel):
    ids: list[int] = Field(default_factory=list)


@router.delete("", status_code=status.HTTP_200_OK)
def bulk_delete(body: _BulkDeleteIn, session: Session = Depends(get_session)) -> dict:
    """photos를 다중 삭제. **DB 레코드만** 삭제 (paths/eval/embedding/thumbs cascade).

    원본 파일(로컬·NAS)은 절대 삭제하지 않는다 — 사용자 정책.
    """
    if not body.ids:
        return {"deleted": 0}

    deleted = session.execute(
        Photo.__table__.delete().where(Photo.id.in_(body.ids))
    ).rowcount or 0
    session.commit()

    # 썸네일 캐시도 정리 (best-effort)
    for pid in body.ids:
        for size in (200, 400, 800):
            cache = settings.thumb_dir / f"{pid}_{size}.jpg"
            if cache.exists():
                try:
                    cache.unlink()
                except OSError:
                    pass

    return {"deleted": int(deleted)}


class _PathDeleteIn(BaseModel):
    path_ids: list[int] = Field(default_factory=list)


@router.delete("/{photo_id}/paths", status_code=status.HTTP_200_OK)
def delete_paths(
    photo_id: int,
    body: _PathDeleteIn,
    session: Session = Depends(get_session),
) -> dict:
    """photo_paths 행을 삭제 (DB만 — 원본 파일은 절대 보존).

    photo의 모든 path가 사라지면 photo.state='missing'으로 표시.
    """
    if not body.path_ids:
        return {"deleted": 0}

    rows = session.execute(
        select(PhotoPath)
        .where(PhotoPath.photo_id == photo_id, PhotoPath.id.in_(body.path_ids))
    ).scalars().all()

    for pp in rows:
        session.delete(pp)
    session.commit()

    remaining = session.execute(
        select(func.count(PhotoPath.id)).where(PhotoPath.photo_id == photo_id)
    ).scalar() or 0
    if remaining == 0:
        photo = session.get(Photo, photo_id)
        if photo:
            photo.state = "missing"
            session.commit()

    return {
        "deleted": len(rows),
        "remaining_paths": int(remaining),
    }


@router.put("/{photo_id}/score", status_code=status.HTTP_204_NO_CONTENT)
def set_user_score(
    photo_id: int,
    body: _UserScoreIn,
    session: Session = Depends(get_session),
) -> None:
    photo = session.get(Photo, photo_id)
    if photo is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "photo not found")
    existing = session.execute(
        select(UserScore).where(UserScore.photo_id == photo_id)
    ).scalar_one_or_none()
    if existing:
        existing.score = body.score
        existing.note = body.note
    else:
        session.add(UserScore(photo_id=photo_id, score=body.score, note=body.note))
    session.commit()


@router.delete("/{photo_id}/score", status_code=status.HTTP_204_NO_CONTENT)
def clear_user_score(photo_id: int, session: Session = Depends(get_session)) -> None:
    session.execute(
        UserScore.__table__.delete().where(UserScore.photo_id == photo_id)
    )
    session.commit()


@router.get("/{photo_id}/similar")
def find_similar(
    photo_id: int,
    limit: int = Query(20, ge=1, le=100),
    max_distance: int = Query(12, ge=1, le=32, description="Hamming 거리 상한 (0=동일, 64=완전 다름)"),
    session: Session = Depends(get_session),
) -> dict:
    """pHash 기반 유사 사진 (Hamming distance 오름차순)."""
    target = session.get(Photo, photo_id)
    if target is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "photo not found")
    if not target.phash:
        return {"items": [], "total": 0, "note": "no phash for this photo"}

    target_int = int(target.phash, 16)
    rows = session.execute(
        select(Photo.id, Photo.phash, Photo.taken_at, Photo.camera_model)
        .where(Photo.phash.is_not(None), Photo.id != photo_id, Photo.state == "active")
    ).all()
    scored: list[tuple[int, int, str | None, str | None]] = []
    for pid, phash, taken_at, camera in rows:
        try:
            dist = bin(int(phash, 16) ^ target_int).count("1")
        except (TypeError, ValueError):
            continue
        if dist <= max_distance:
            scored.append((pid, dist, taken_at, camera))
    scored.sort(key=lambda x: x[1])
    items = [
        {
            "id": pid,
            "hamming": dist,
            "taken_at": ta.isoformat() if ta else None,
            "camera_model": cam,
            "thumb_url": f"/api/photos/{pid}/thumb",
        }
        for pid, dist, ta, cam in scored[:limit]
    ]
    return {"items": items, "total": len(items), "max_distance": max_distance}


@router.get("/{photo_id}/thumb")
def get_thumb(
    photo_id: int,
    size: int = Query(DEFAULT_THUMB_SIZE),
    session: Session = Depends(get_session),
) -> FileResponse:
    if size not in THUMB_SIZES:
        size = DEFAULT_THUMB_SIZE

    cache_path = settings.thumb_dir / f"{photo_id}_{size}.jpg"
    if not cache_path.exists() and _undecodable_recently(photo_id):
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "source image cannot be decoded")
    if not cache_path.exists():
        # 같은 사진·크기를 동시에 요청하면 한 번만 만든다(나머지는 기다렸다가 캐시를 씀).
        with _THUMB_LOCKS[hash((photo_id, size)) % len(_THUMB_LOCKS)]:
            if not cache_path.exists():
                _build_thumb(session, photo_id, size, cache_path)
    return FileResponse(cache_path, media_type="image/jpeg")


# 사진별 생성 lock (striped — 메모리 고정)
_THUMB_LOCKS = [threading.Lock() for _ in range(64)]
# NAS 일시 오류(502·타임아웃·세션 갱신 순간 등)는 한 번 더 시도한다.
_THUMB_SOURCE_ATTEMPTS = 2
# 원본을 읽었지만 이미지로 열 수 없는 사진(손상·잘린 JPEG 등) — 다시 받아도 같으므로
# 한동안 원본을 다시 내려받지 않고 바로 415.
_UNDECODABLE_TTL = 30 * 60
_undecodable: dict[int, float] = {}


def _undecodable_recently(photo_id: int) -> bool:
    t = _undecodable.get(photo_id)
    return t is not None and time.monotonic() - t < _UNDECODABLE_TTL


def _mark_undecodable(photo_id: int, exc: Exception) -> None:
    if len(_undecodable) > 10_000:
        _undecodable.clear()
    _undecodable[photo_id] = time.monotonic()
    log.warning("thumb: source of photo %d cannot be decoded: %s", photo_id, exc)


def _build_thumb(session: Session, photo_id: int, size: int, cache_path: Path) -> None:
    # 같은 사진이 여러 경로에 있을 수 있다(파일 이동 후 재스캔) — 최근 확인된 경로부터,
    # 없는 경로는 건너뛴다.
    paths = session.execute(
        select(PhotoPath)
        .where(PhotoPath.photo_id == photo_id)
        .order_by(PhotoPath.last_seen_at.desc(), PhotoPath.id.desc())
    ).scalars().all()
    if not paths:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "photo path not found")

    src = None
    transient: Exception | None = None
    undecodable: Exception | None = None
    for attempt in range(_THUMB_SOURCE_ATTEMPTS):
        transient = None
        for pp in paths:
            try:
                src = _open_source_image(session, pp, size)
                break
            except FileNotFoundError:
                continue
            except _Undecodable as exc:
                undecodable = exc  # 받았지만 이미지가 아니다 — 다시 받아도 같다
                continue
            except Exception as exc:  # noqa: BLE001 — NAS/네트워크 일시 오류
                transient = exc
        if src is not None or transient is None:
            break
        if attempt + 1 < _THUMB_SOURCE_ATTEMPTS:
            time.sleep(0.5)
    if src is None:
        if transient is not None:
            # 이전에는 기록 없이 500이 나가 원인을 알 수 없었다 — 앱 로그에 남기고 503.
            log.warning(
                "thumb source read failed for %d: %s: %s",
                photo_id, type(transient).__name__, redact_sid(str(transient)),
            )
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "source temporarily unavailable",
                headers={"Retry-After": "5"},
            )
        if undecodable is not None:
            _mark_undecodable(photo_id, undecodable)
            raise HTTPException(
                status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "source image cannot be decoded"
            )
        raise HTTPException(status.HTTP_410_GONE, "source file missing")

    # 임시 파일에 쓴 뒤 교체 — 쓰는 도중의 빈/잘린 파일을 다른 요청이 내보내지 않게.
    tmp_path = cache_path.with_suffix(f".{threading.get_ident()}.tmp")
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        with src as img:
            img = ImageOps.exif_transpose(img).convert("RGB")
            img.thumbnail((size, size), Image.LANCZOS)
            img.save(tmp_path, "JPEG", quality=82, optimize=True)
        os.replace(tmp_path, cache_path)
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        # 헤더는 열렸지만 픽셀 디코딩에서 실패(잘린 파일 등) — 다시 받아도 같다.
        _mark_undecodable(photo_id, exc)
        raise HTTPException(
            status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "source image cannot be decoded"
        ) from exc
    finally:
        tmp_path.unlink(missing_ok=True)


class _Undecodable(Exception):
    """원본은 읽었지만 이미지로 디코딩할 수 없다 (손상·잘린 파일 등) — 일시 오류가 아님."""


def _open_source_image(session: Session, pp: PhotoPath, size: int):
    """원본을 읽어(로컬 / DSM) 디코딩된 PIL Image로 돌려준다.

    읽기 실패(파일 없음, 네트워크)와 디코딩 실패를 구분한다 — 후자는 _Undecodable.
    JPEG는 draft로 목표 크기에 가깝게 축소 디코딩해 큰 원본도 빠르고 메모리를 덜 쓴다.
    """
    if pp.nas_id == "local":
        path = Path(pp.path)
        if not path.exists():
            raise FileNotFoundError(str(path))
        data = path.read_bytes()
    elif pp.nas_id.startswith("dsm:"):
        with open_dsm_client(session) as client:
            data = client.download(pp.path)
    else:
        raise FileNotFoundError(f"unsupported nas_id: {pp.nas_id}")
    try:
        img = Image.open(io.BytesIO(data))
        img.draft("RGB", (size, size))
        img.load()
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
        raise _Undecodable(f"{type(exc).__name__}: {exc}") from exc
    return img
