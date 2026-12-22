"""nas_login 스크립트가 서버가 쓸 주소를 저장하는지. 키체인과 NAS는 가짜를 쓴다."""

from __future__ import annotations

import pytest
from click.testing import CliRunner

from app.nas import credentials
from app.nas.dsm import DSMError
from scripts import nas_login


@pytest.fixture
def keychain(monkeypatch):
    store: dict[tuple[str, str], str] = {(credentials.KEYRING_SERVICE, "u"): "pw"}
    monkeypatch.setattr(credentials.keyring, "get_password", lambda s, u: store.get((s, u)))
    monkeypatch.setattr(credentials.keyring, "set_password", lambda s, u, p: store.update({(s, u): p}))
    monkeypatch.setattr(credentials.keyring, "delete_password", lambda s, u: store.pop((s, u), None))
    return store


class Nas:
    needs_otp = False
    wrong_password = False
    device_id = "device-token"
    _sid = "session-id"

    def __init__(self, url):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    def login(self, user, pw, otp_code=None, **kw):
        if self.wrong_password:
            raise DSMError(400, category="auth")
        if self.needs_otp and not otp_code:
            raise DSMError(403, category="auth")

    def list_shares(self):
        return []


@pytest.mark.parametrize("needs_otp", [False, True])
def test_saves_address_for_the_server(factory, keychain, monkeypatch, needs_otp):
    monkeypatch.setattr(Nas, "needs_otp", needs_otp)
    monkeypatch.setattr(nas_login, "DSMClient", Nas)
    r = CliRunner().invoke(nas_login.main, ["--url", "http://n:5000", "--user", "u"], input="123456\n")
    assert r.exit_code == 0, r.output
    with factory() as s:
        assert credentials.load_config(s) == credentials.DSMConfig("http://n:5000", "u", needs_otp)
    assert ("device-token" in keychain.values()) == needs_otp


def test_wrong_password_saves_nothing_and_does_not_retry(factory, keychain, monkeypatch):
    monkeypatch.setattr(Nas, "wrong_password", True)
    monkeypatch.setattr(nas_login, "DSMClient", Nas)
    r = CliRunner().invoke(nas_login.main, ["--url", "http://n:5000", "--user", "u"])
    assert r.exit_code == 1 and "OTP 인증" not in r.output
    with factory() as s:
        assert credentials.load_config(s) is None
