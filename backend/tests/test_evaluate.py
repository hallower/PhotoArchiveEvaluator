"""평가 워커의 정상 경로, 미학 점수 재보정, 묶어 보기 목록."""

from __future__ import annotations

from io import BytesIO
from types import SimpleNamespace as NS

import numpy as np
from PIL import Image

from app.ai.base import CaptionResult, ScoreResult, TagResult
from app.ai.embed import EmbeddingResult
from app.evaluator.rescore import recalibrate_aesthetic
from app.evaluator.worker import EvaluatorWorker
from app.storage.models import EvalJob, Evaluation, Photo


def rotated_jpeg() -> bytes:
    exif = Image.Exif()
    exif[0x0112] = 6  # 시계 방향 90도
    out = BytesIO()
    Image.new("RGB", (40, 30), "gray").save(out, format="JPEG", exif=exif)
    return out.getvalue()


def test_models_share_one_decoded_upright_image(factory, add_photo):
    pid = add_photo("/photo/a.jpg")
    with factory() as s:
        s.add(EvalJob(photo_id=pid, kind="basic", state="pending"))
        s.commit()
    seen = []
    vec = EmbeddingResult(np.array([1, 0], dtype=np.float32).tobytes(), 2, "siglip2", "v")
    w = EvaluatorWorker(
        factory,
        score_model=NS(score=lambda i: seen.append(i) or ScoreResult(50, 5, 1, "aes", "1")),
        embed_model=NS(embed_image=lambda i: seen.append(i) or vec, embed_text=lambda t: vec),
        caption_model=NS(caption=lambda i: seen.append(i) or CaptionResult("c", "en", "b", "1")),
        tag_model=NS(tag_from_embedding=lambda v: TagResult([], "t", "1")),
    )
    w._read_for_photo = lambda *a: rotated_jpeg()
    assert w.run() == 1
    assert len(seen) == 3 and seen[0] is seen[1] is seen[2]
    assert (seen[0].mode, seen[0].size) == ("RGB", (30, 40))
    with factory() as s:
        assert s.query(EvalJob).one().state == "done"
        assert s.query(Evaluation).count() == 3


def test_recalibrate_updates_only_wrong_scores(factory, add_photo):
    pid = add_photo("/photo/a.jpg")
    with factory() as s:
        for raw, score in ((5.0, 50.0), (8.0, 1.0), (None, 7.0)):
            s.add(Evaluation(photo_id=pid, model_id="aesthetic-predictor-v2.5", model_version="1",
                             raw_score=raw, ai_score=score))
        s.commit()
    assert recalibrate_aesthetic(factory) == 1
    assert recalibrate_aesthetic(factory) == 0
    with factory() as s:
        assert [e.ai_score for e in s.query(Evaluation).order_by(Evaluation.id)] == [50, 100, 7]


def test_cluster_list_pages(factory, client, add_photo):
    hashes = ["0" * 16, "0" * 16, "f" * 16]
    ids = [add_photo(f"/photo/{i}.jpg") for i in range(3)]
    with factory() as s:
        for pid, h in zip(ids, hashes, strict=True):
            s.get(Photo, pid).phash = h
            s.add(Evaluation(photo_id=pid, model_id="aes", model_version="1", ai_score=90))
        s.commit()
    q = "/api/photos?cluster=true&sort=id&limit=1&offset="
    first, second = (client.get(f"{q}{n}").json() for n in (0, 1))
    assert first["total"] == second["total"] == 2
    assert first["items"][0]["type"] == "cluster" and first["items"][0]["count"] == 2
    assert second["items"][0]["id"] == ids[2]
