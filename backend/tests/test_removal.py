"""라이브러리 제거가 표시된 범위만 지우는지."""

from __future__ import annotations

from app.storage.models import Photo, PhotoPath, UserScore

NAS = "dsm:u@nas:5000"


def _delete(client, path, nas_id=NAS):
    r = client.request("DELETE", "/api/settings/scanned-paths", json={"nas_id": nas_id, "path": path})
    assert r.status_code == 200, r.text
    return r.json()


def test_folder_delete_matches_listed_count(factory, add_photo, client):
    direct = add_photo("/photo/2018_01/a.jpg")
    nested = add_photo("/photo/2018_01/best/b.jpg")
    lookalike = add_photo("/photo/2018x01/c.jpg")
    sibling = add_photo("/photo/2018_01b/d.jpg")
    both = add_photo("/photo/2018_01/e.jpg", "/photo/other/e.jpg")
    with factory() as s:
        s.add(UserScore(photo_id=nested, score=90))
        s.commit()

    listed = {i["path"]: i["photo_count"] for i in client.get("/api/settings/scanned-paths").json()["dsm"]}
    r = _delete(client, "/photo/2018_01")
    assert r["deleted_paths"] == listed["/photo/2018_01"] == 2
    assert r["deleted_photos"] == 1
    with factory() as s:
        assert {p.id for p in s.query(Photo)} == {nested, lookalike, sibling, both}
        assert s.get(UserScore, nested) is not None
        assert s.get(Photo, direct) is None


def test_local_windows_folder(factory, add_photo, client):
    a = add_photo("C:\\pics\\a.jpg", nas_id="local")
    b = add_photo("C:\\pics\\sub\\b.jpg", nas_id="local")
    assert _delete(client, "C:\\pics", "local")["deleted_photos"] == 1
    with factory() as s:
        assert s.get(Photo, a) is None and s.get(Photo, b) is not None


def test_large_folder(factory, client):
    from datetime import datetime

    n = 33_000  # SQLite 변수 한도(32766)보다 많이
    with factory() as s:
        s.execute(Photo.__table__.insert(), [
            {"id": i, "sha256": str(i), "size_bytes": 1, "mime_type": "image/jpeg", "state": "active"}
            for i in range(1, n + 1)
        ])
        s.execute(PhotoPath.__table__.insert(), [
            {"photo_id": i, "nas_id": NAS, "path": f"/photo/big/{i}.jpg", "size_bytes": 1,
             "mtime": datetime(2020, 1, 1)} for i in range(1, n + 1)
        ])
        s.commit()
    assert _delete(client, "/photo/big")["deleted_photos"] == n


def test_removing_last_path_marks_missing(factory, add_photo, client):
    pid = add_photo("/photo/a.jpg", "/photo/b.jpg")
    ids = [p["id"] for p in client.get(f"/api/photos/{pid}").json()["paths"]]
    url = f"/api/photos/{pid}/paths"
    assert client.request("DELETE", url, json={"path_ids": ids[:1]}).json()["remaining_paths"] == 1
    assert client.request("DELETE", url, json={"path_ids": ids[1:]}).json()["remaining_paths"] == 0
    with factory() as s:
        assert s.get(Photo, pid).state == "missing"
