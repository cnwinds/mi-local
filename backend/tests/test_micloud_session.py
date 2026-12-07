"""Session renewal, persistence and auth-status handling for MiCloud."""
import base64
import json
import os
import time

import pytest
import requests

from homehub.micloud import AUTH_HTTP, SESSION_EXPIRED, CloudError, MiCloud


class FakeResp:
    def __init__(self, status=200, text="", cookies=None, headers=None, history=None):
        self.status_code = status
        self.text = text
        self.cookies = cookies or {}
        self.headers = headers or {}
        self.history = history or []


class FakeHttp:
    def __init__(self, sequence):
        self.sequence = list(sequence)
        self.calls = []
        self.cookies = _CookieJar()

    def get(self, *a, **k):
        self.calls.append(("GET", a[0] if a else "", k.get("cookies")))
        item = self.sequence.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def post(self, *a, **k):
        self.calls.append(("POST", a[0] if a else "", k.get("cookies")))
        return self.sequence.pop(0)


class _CookieJar:
    def set(self, *a, **k):
        pass


def _session(**extra):
    sec = base64.b64encode(os.urandom(16)).decode()
    data = {"user_id": "1", "pass_token": "p", "service_token": "s", "ssecurity": sec, "region": "cn",
            "device_id": "dev123456789012"}
    data.update(extra)
    return data


def test_existing_login_without_device_id_is_left_alone():
    """Inventing a deviceId for an old passToken can make Xiaomi reject renew."""
    cloud = MiCloud({"user_id": "1", "pass_token": "p", "service_token": "s", "ssecurity": "x", "region": "cn"})
    assert "device_id" not in cloud.data
    assert cloud.logged_in


def test_qr_login_keeps_new_device_id_pending_until_success():
    saved = []
    cloud = MiCloud({}, on_persist=saved.append)
    cloud._login_http = FakeHttp([FakeResp(200, '&&&START&&&{"qr":"q","lp":"http://lp","loginUrl":"u","timeout":60}')])
    info = cloud.start_qr_login("cn")
    assert info["qr_url"] == "q"
    assert "device_id" not in cloud.data
    assert cloud._pending_device_id
    assert not saved


def test_qr_login_does_not_persist_new_device_id_over_live_session():
    cloud = MiCloud(_session(device_id=None))
    cloud.data.pop("device_id", None)
    cloud._login_http = FakeHttp([FakeResp(200, '&&&START&&&{"qr":"q","lp":"http://lp","loginUrl":"u","timeout":60}')])
    cloud.start_qr_login("cn")
    assert "device_id" not in cloud.data
    assert cloud.logged_in and cloud.data.get("pass_token") == "p"


def test_session_expired_when_user_left_without_service_token():
    cloud = MiCloud({"user_id": "1", "region": "cn", "device_id": "x"})
    assert cloud.session_expired and not cloud.logged_in


def test_renew_unknown_body_keeps_the_login():
    cloud = MiCloud(_session(), on_persist=lambda _d: None)
    cloud._http = FakeHttp([FakeResp(200, '&&&START&&&{"code":10031,"desc":"busy"}')])
    with pytest.raises(CloudError, match="登录续期失败"):
        cloud.renew()
    assert cloud.logged_in and cloud.data["pass_token"] == "p"


def test_renew_login_form_means_the_pass_token_is_dead():
    cloud = MiCloud(_session(), on_persist=lambda _d: None)
    cloud._http = FakeHttp([FakeResp(200, '&&&START&&&{"_sign":"abc","sid":"xiaomiio"}')])
    with pytest.raises(CloudError, match=SESSION_EXPIRED):
        cloud.renew()
    assert cloud.session_expired


def test_renew_failure_drops_tokens_and_persists():
    saved = []
    cloud = MiCloud(_session(), on_persist=saved.append)
    cloud._http = FakeHttp([FakeResp(200, '&&&START&&&{"code":70016,"desc":"fail"}')])
    with pytest.raises(CloudError, match=SESSION_EXPIRED):
        cloud.renew()
    assert cloud.session_expired
    assert "service_token" not in cloud.data and "pass_token" not in cloud.data
    assert cloud.data.get("user_id") == "1"
    assert cloud.data.get("device_id") == "dev123456789012"
    assert saved and "service_token" not in saved[-1]


def test_renew_success_persists_new_tokens_and_c_user_id():
    saved = []
    cloud = MiCloud(_session(), on_persist=saved.append)
    login_body = '&&&START&&&' + json.dumps({
        "code": 0, "ssecurity": cloud.data["ssecurity"], "location": "https://sts.example/sts",
        "passToken": "new-pass", "cUserId": "c-1",
    })
    cloud._http = FakeHttp([
        FakeResp(200, login_body),
        FakeResp(200, "", cookies={"serviceToken": "new-service", "cUserId": "c-1"}),
    ])
    cloud.renew()
    assert cloud.logged_in
    assert cloud.data["service_token"] == "new-service"
    assert cloud.data["pass_token"] == "new-pass"
    assert cloud.data["c_user_id"] == "c-1"
    assert saved[-1]["service_token"] == "new-service"


def test_renew_without_stored_device_id_omits_cookie():
    cloud = MiCloud(_session(device_id=None))
    cloud.data.pop("device_id", None)
    login_body = '&&&START&&&' + json.dumps({
        "code": 0, "ssecurity": cloud.data["ssecurity"], "location": "https://sts.example/sts",
    })
    http = FakeHttp([
        FakeResp(200, login_body),
        FakeResp(200, "", cookies={"serviceToken": "s2"}),
    ])
    cloud._http = http
    cloud.renew()
    assert "deviceId" not in (http.calls[0][2] or {})


def test_clear_login_keeps_device_id():
    cloud = MiCloud(_session(), on_persist=lambda _d: None)
    cloud.clear_login()
    assert not cloud.logged_in and not cloud.session_expired
    assert cloud.data == {"device_id": "dev123456789012"}


def test_failed_sts_does_not_look_like_session_expired():
    cloud = MiCloud({"region": "cn"})
    cloud._lp_url = "http://lp"
    cloud._lp_deadline = 1e18
    cloud._pending_region = "cn"
    cloud._pending_device_id = "pending-new"
    body = '&&&START&&&' + json.dumps({
        "userId": 9, "passToken": "p", "ssecurity": "sec", "location": "https://sts.example/sts",
    })
    cloud._login_http = FakeHttp([
        FakeResp(200, body),
        FakeResp(200, "", cookies={}),  # no serviceToken
    ])
    with pytest.raises(CloudError, match="没有拿到登录凭证"):
        cloud.wait_qr_login()
    assert not cloud.session_expired
    assert cloud.data == {"region": "cn"}
    # The attempt's device id stays pending; it is not written into the account.
    assert cloud._pending_device_id == "pending-new"
    assert "device_id" not in cloud.data


def test_successful_qr_login_commits_pending_device_id():
    saved = []
    cloud = MiCloud({}, on_persist=saved.append)
    cloud._lp_url = "http://lp"
    cloud._lp_deadline = 1e18
    cloud._pending_region = "cn"
    cloud._pending_device_id = "pending-dev"
    body = '&&&START&&&' + json.dumps({
        "userId": 9, "passToken": "p", "ssecurity": "c2Vj", "location": "https://sts.example/sts",
        "cUserId": "c9",
    })
    # ssecurity must be valid base64 for later calls; login only stores it
    cloud._login_http = FakeHttp([
        FakeResp(200, body),
        FakeResp(200, "", cookies={"serviceToken": "svc", "cUserId": "c9"}),
    ])
    assert cloud.wait_qr_login() is True
    assert cloud.logged_in
    assert cloud.data["device_id"] == "pending-dev"
    assert cloud.data["c_user_id"] == "c9"
    assert cloud._pending_device_id is None
    assert saved[-1]["service_token"] == "svc"


@pytest.mark.parametrize("status", AUTH_HTTP)
def test_call_retries_auth_http_including_426(status):
    cloud = MiCloud(_session())
    renewed = []

    def fake_renew():
        renewed.append(True)
        cloud.data["service_token"] = "s2"

    cloud._renew_unlocked = fake_renew  # type: ignore
    cloud._http = FakeHttp([
        FakeResp(status, "no"),
        FakeResp(200, base64.b64encode(b"not-json").decode()),
    ])
    with pytest.raises(Exception):
        cloud.call("/v2/homeroom/gethome", {})
    assert renewed == [True]


def test_qr_start_without_poll_url_keeps_the_previous_waiter():
    cloud = MiCloud({})
    cloud._login_gen = 4
    cloud._lp_url = "http://old"
    cloud._lp_deadline = 1e18
    body = '&&&START&&&' + json.dumps({"qr": "https://example/qr", "loginUrl": "https://example/login"})
    cloud._login_http = FakeHttp([FakeResp(200, body)])
    with pytest.raises(CloudError, match="无法发起扫码登录"):
        cloud.start_qr_login("cn")
    assert cloud._login_gen == 4
    assert cloud._lp_url == "http://old"


def test_failed_qr_start_keeps_the_previous_waiter():
    cloud = MiCloud({})
    cloud._login_gen = 4
    cloud._lp_url = "http://old"
    cloud._lp_deadline = 1e18
    cloud._login_http = FakeHttp([FakeResp(500, "no")])
    with pytest.raises(CloudError, match="HTTP 500"):
        cloud.start_qr_login("cn")
    assert cloud._login_gen == 4
    assert cloud._lp_url == "http://old"


def test_qr_wait_survives_a_dropped_connection(monkeypatch):
    monkeypatch.setattr("homehub.micloud.time.sleep", lambda _s: None)
    cloud = MiCloud({})
    cloud._lp_url = "http://lp"
    cloud._lp_deadline = 1e18
    cloud._pending_region = "cn"
    cloud._pending_device_id = "dev"
    body = '&&&START&&&' + json.dumps({
        "userId": 9, "passToken": "p", "ssecurity": "c2Vj", "location": "https://sts.example/sts",
    })
    cloud._login_http = FakeHttp([
        requests.ConnectionError("reset"),
        FakeResp(200, body),
        FakeResp(200, "", cookies={"serviceToken": "svc"}),
    ])
    assert cloud.wait_qr_login() is True
    assert cloud.data["service_token"] == "svc"


def test_stale_qr_wait_does_not_commit():
    cloud = MiCloud({})
    cloud._login_gen = 2
    cloud._lp_url = "http://lp"
    cloud._lp_deadline = 1e18
    cloud._pending_device_id = "pending"
    cloud._pending_region = "cn"
    assert cloud.wait_qr_login(1) is False
    assert not cloud.logged_in
    assert "user_id" not in cloud.data


def test_renew_reads_service_token_set_on_the_redirect():
    cloud = MiCloud(_session(), on_persist=lambda _d: None)
    login_body = '&&&START&&&' + json.dumps({
        "code": 0, "ssecurity": cloud.data["ssecurity"], "location": "https://sts.example/sts",
        "cUserId": "c-r",
    })
    redirect = FakeResp(302, "", cookies={"serviceToken": "from-redirect", "cUserId": "c-r"})
    cloud._http = FakeHttp([
        FakeResp(200, login_body),
        FakeResp(200, "ok", cookies={}, history=[redirect]),
    ])
    cloud.renew()
    assert cloud.data["service_token"] == "from-redirect"
    assert cloud.data["c_user_id"] == "c-r"


def test_service_token_set_for_two_domains_is_still_read():
    jar = requests.cookies.RequestsCookieJar()
    jar.set("serviceToken", "svc", domain="sts.api.io.mi.com")
    jar.set("serviceToken", "svc", domain="api.io.mi.com")
    cloud = MiCloud({})
    cloud._login_http = FakeHttp([FakeResp(200, "", cookies=jar)])
    token, _ = cloud._read_service_token("https://sts.example/sts", cloud._login_http)
    assert token == "svc"


def test_qr_wait_ignores_a_non_object_poll(monkeypatch):
    monkeypatch.setattr("homehub.micloud.time.sleep", lambda _s: None)
    cloud = MiCloud({})
    cloud._lp_url = "http://lp"
    cloud._lp_deadline = 1e18
    cloud._pending_region = "cn"
    cloud._pending_device_id = "dev"
    body = '&&&START&&&' + json.dumps({
        "userId": 9, "passToken": "p", "ssecurity": "c2Vj", "location": "https://sts.example/sts",
    })
    cloud._login_http = FakeHttp([
        FakeResp(200, "&&&START&&&null"),
        FakeResp(200, body),
        FakeResp(200, "", cookies={"serviceToken": "svc"}),
    ])
    assert cloud.wait_qr_login() is True
    assert cloud.data["service_token"] == "svc"


def test_qr_timeout_that_is_not_a_duration_falls_back():
    cloud = MiCloud({})
    payload = json.dumps({"qr": "q", "lp": "http://lp", "loginUrl": "u", "timeout": "NaN"})
    cloud._login_http = FakeHttp([FakeResp(200, "&&&START&&&" + payload)])
    info = cloud.start_qr_login("cn")
    assert info["timeout"] == 300
    assert cloud._lp_deadline <= time.time() + 300


def test_renew_keeps_rotated_pass_when_sts_fails():
    saved = []
    cloud = MiCloud(_session(), on_persist=saved.append)
    login_body = '&&&START&&&' + json.dumps({
        "code": 0, "ssecurity": cloud.data["ssecurity"], "location": "https://sts.example/sts",
        "passToken": "rotated", "cUserId": "c-rotated",
    })
    cloud._http = FakeHttp([
        FakeResp(200, login_body),
        FakeResp(200, "", cookies={}),
    ])
    with pytest.raises(CloudError, match="没有拿到登录凭证"):
        cloud.renew()
    assert cloud.logged_in
    assert cloud.data["pass_token"] == "rotated"
    assert cloud.data["service_token"] == "s"
    assert any(item.get("pass_token") == "rotated" and item.get("c_user_id") == "c-rotated" for item in saved)


def test_renew_http_401_drops_session_but_500_does_not():
    dropped = MiCloud(_session(), on_persist=lambda _d: None)
    dropped._http = FakeHttp([FakeResp(401, "")])
    with pytest.raises(CloudError, match=SESSION_EXPIRED):
        dropped.renew()
    assert dropped.session_expired

    kept = MiCloud(_session(), on_persist=lambda _d: None)
    kept._http = FakeHttp([FakeResp(500, "down")])
    with pytest.raises(CloudError, match="HTTP 500"):
        kept.renew()
    assert kept.logged_in and kept.data["pass_token"] == "p"


def test_clear_login_invalidates_inflight_qr_wait():
    cloud = MiCloud(_session(), on_persist=lambda _d: None)
    cloud._lp_url = "http://lp"
    cloud._lp_deadline = 1e18
    cloud._login_gen = 1
    cloud.clear_login()
    assert cloud.wait_qr_login(1) is False
    assert not cloud.logged_in and not cloud.session_expired


def test_call_426_without_retry_does_not_loop_forever():
    cloud = MiCloud(_session())
    renewed = []

    def fake_renew():
        renewed.append(True)

    cloud._renew_unlocked = fake_renew  # type: ignore
    cloud._http = FakeHttp([FakeResp(426, "upgrade"), FakeResp(426, "upgrade")])
    with pytest.raises(CloudError, match="HTTP 426"):
        cloud.call("/v2/homeroom/gethome", {})
    assert renewed == [True]
