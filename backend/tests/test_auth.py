"""비밀번호 변경, 로그인 실패 제한, API 문서 비공개."""

from __future__ import annotations

import bcrypt
import pytest
from fastapi.testclient import TestClient

from app.auth import router as auth
from app.auth import store
from app.main import app

PW, NEW = "old-password", "new-password"


@pytest.fixture
def browser(factory, monkeypatch):
    """접속 IP를 정해 로그인하지 않은 브라우저를 만든다."""
    monkeypatch.setattr(store, "_gen_cache", None)
    monkeypatch.setattr(auth, "_fails", {})
    monkeypatch.setattr(auth, "_known_ips", set())
    # 로그인을 수십 번 하므로 해시 비용만 낮춘다 (검증 과정은 그대로)
    monkeypatch.setattr(
        auth, "hash_password", lambda p: bcrypt.hashpw(p.encode(), bcrypt.gensalt(4)).decode()
    )
    make = lambda ip: TestClient(app, client=(ip, 1))  # noqa: E731
    assert make("127.0.0.1").post("/api/auth/setup", json={"password": PW}).status_code == 204
    return make


def login(c, password=PW) -> int:
    return c.post("/api/auth/login", json={"password": password}).status_code


def test_change_password_logs_out_other_devices(browser):
    me, other = browser("10.0.0.1"), browser("10.0.0.2")
    assert login(me) == login(other) == 200
    url = "/api/auth/change-password"
    assert me.post(url, json={"current": "wrong", "new": NEW}).status_code == 400
    assert me.post(url, json={"current": PW, "new": "short"}).status_code == 422
    assert me.post(url, json={"current": PW, "new": NEW}).status_code == 204
    assert me.get("/api/me").status_code == 200
    assert other.get("/api/me").status_code == 401
    assert login(other) == 401
    assert login(other, NEW) == 200


def test_change_password_requires_login(browser):
    r = browser("10.0.0.1").post("/api/auth/change-password", json={"current": PW, "new": NEW})
    assert r.status_code == 401


def test_attackers_cannot_lock_out_the_owner(browser):
    owner = browser("10.0.0.1")
    assert login(owner) == 200
    for n in range(auth._FAIL_LIMIT_ALL):
        assert login(browser(f"10.0.1.{n}"), "wrong") == 401
    assert login(browser("10.0.2.1")) == 429
    assert login(owner) == 200
    assert login(browser("127.0.0.1")) == 200


def test_repeated_failures_from_one_ip_are_blocked(browser):
    c = browser("127.0.0.1")
    assert [login(c, "wrong") for _ in range(6)] == [401] * 5 + [429]


def test_api_docs_are_closed(browser):
    c = browser("10.0.0.1")
    assert "swagger" not in c.get("/docs").text.lower()
    assert "/api/photos" not in c.get("/openapi.json").text
