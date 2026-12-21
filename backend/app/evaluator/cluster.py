"""pHash 기반 사진 클러스터링.

라이브러리 목록에서 시각적으로 비슷한 사진(예: 같은 장면 연속 촬영)을 묶어
한 카드로 표시하는 용도. pHash(64-bit)의 hamming distance가 임계값 이하인
쌍을 union-find로 합친다.

성능
- O(N²) 비교. 행 블록 단위 numpy XOR + np.bitwise_count(popcount)로 처리.
- 8천 장 ~0.3초, 5.7만 장 ~10초(CPU). 그 이상 규모에서는 bucketing(BK-tree, LSH) 검토.
- 라이브러리 목록은 cluster_by_phash_cached를 쓴다 — 정렬만 바꾸면 재계산하지 않는다.
"""

from __future__ import annotations

import threading
from collections import OrderedDict, defaultdict
from typing import Iterable

import numpy as np


def _hex_to_uint64(hex_str: str) -> int | None:
    """16-char hex pHash → uint64 정수. 실패 시 None."""
    try:
        v = int(hex_str, 16)
    except (TypeError, ValueError):
        return None
    if v < 0 or v >= (1 << 64):
        return None
    return v


def cluster_by_phash(
    items: Iterable[tuple[int, str | None]],
    max_distance: int = 8,
) -> dict[int, int]:
    """입력 (photo_id, phash_hex)들을 pHash hamming 임계값으로 클러스터링.

    반환: {photo_id → cluster_root_photo_id}. phash가 없는 항목은 자기 자신이 root
    (즉, 단독 클러스터로 처리).
    """
    photo_ids: list[int] = []
    hashes: list[int] = []
    no_phash: list[int] = []
    for pid, ph in items:
        if ph is None:
            no_phash.append(pid)
            continue
        v = _hex_to_uint64(ph)
        if v is None:
            no_phash.append(pid)
            continue
        photo_ids.append(pid)
        hashes.append(v)

    parent: dict[int, int] = {pid: pid for pid in photo_ids}
    parent.update({pid: pid for pid in no_phash})

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    n = len(photo_ids)
    if n >= 2:
        arr = np.array(hashes, dtype=np.uint64)
        # 행 블록 × (그 뒤의 모든 해시)를 한 번에 비교한다. 블록 크기는 메모리
        # (block × n × 9바이트)와 numpy 호출 횟수 사이의 절충.
        block = max(1, min(256, 8_000_000 // n))
        for start in range(0, n - 1, block):
            rows = arr[start : start + block]
            dist = np.bitwise_count(rows[:, None] ^ arr[None, start:])
            ri, cj = np.nonzero(dist <= max_distance)
            keep = cj > ri  # 자기 자신과 이미 본 (j<i) 쌍 제외 — 열은 start부터 시작
            for i, j in zip((ri[keep] + start).tolist(), (cj[keep] + start).tolist()):
                union(photo_ids[i], photo_ids[j])

    return {pid: find(pid) for pid in parent}


_CACHE_SIZE = 4
_cache: OrderedDict[tuple, dict[int, int]] = OrderedDict()
_cache_lock = threading.Lock()


def cluster_by_phash_cached(
    items: Iterable[tuple[int, str | None]],
    max_distance: int = 8,
) -> dict[int, int]:
    """cluster_by_phash와 같은 결과. 같은 사진 집합·임계값이면 이전 결과를 재사용한다.

    목록에서 정렬만 바꾸면 사진 집합은 그대로라 다시 묶을 필요가 없다. 키는 (임계값,
    정렬된 (id, phash) 튜플) 자체라 사진이 하나라도 추가·삭제·변경되면 새로 계산한다.
    반환된 dict는 공유되므로 호출자는 수정하지 않는다.
    """
    key = (max_distance, tuple(sorted(items)))
    with _cache_lock:
        hit = _cache.get(key)
        if hit is not None:
            _cache.move_to_end(key)
            return hit
    result = cluster_by_phash(key[1], max_distance=max_distance)
    with _cache_lock:
        _cache[key] = result
        _cache.move_to_end(key)
        while len(_cache) > _CACHE_SIZE:
            _cache.popitem(last=False)
    return result


def group_clusters(
    cluster_map: dict[int, int],
) -> dict[int, list[int]]:
    """{photo_id → root}를 {root → [photo_id...]}로 변환."""
    groups: dict[int, list[int]] = defaultdict(list)
    for pid, root in cluster_map.items():
        groups[root].append(pid)
    return groups
