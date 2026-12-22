"""설정 저장과 사용자 점수."""

from __future__ import annotations

from app.api import settings as settings_api
from app.storage.models import UserScore


def test_changing_a_prompt_rescoring_only_that_slot(client, monkeypatch):
    asked = []
    monkeypatch.setattr(settings_api, "request_rescore", asked.append)
    before = client.get("/api/settings").json()
    body = {"eval_prompt": before["eval_prompt"], "documentary_prompt": "street life"}
    assert client.put("/api/settings", json=body).json()["prompt_rescored"] is True
    assert asked == ["documentary"]
    assert client.get("/api/settings").json()["documentary_prompt"] == "street life"
    assert client.put("/api/settings", json=body).json()["prompt_rescored"] is False
    client.put("/api/settings", json={"documentary_prompt": " "})
    after = client.get("/api/settings").json()
    assert after["documentary_prompt"] == before["default_documentary_prompt"]


def test_changing_score_keeps_note(factory, client, add_photo):
    url = f"/api/photos/{add_photo('/photo/a.jpg')}/score"
    assert client.put(url, json={"score": 70, "note": "keep"}).status_code == 204
    assert client.put(url, json={"score": 80}).status_code == 204
    with factory() as s:
        row = s.query(UserScore).one()
        assert (row.score, row.note) == (80, "keep")
    client.put(url, json={"score": 80, "note": None})
    with factory() as s:
        assert s.query(UserScore).one().note is None
