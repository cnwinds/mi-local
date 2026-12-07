"""Minimal Xiaomi cloud client: QR login, session renewal and device/room listing.

Protocol follows PiotrMachowski/Xiaomi-cloud-tokens-extractor (MIT).
"""
import base64
import hashlib
import json
import math
import os
import random
import string
import threading
import time
from collections.abc import Callable
from urllib.parse import urlparse

import requests
from Crypto.Cipher import ARC4

SERVICE_LOGIN = "https://account.xiaomi.com/pass/serviceLogin?sid=xiaomiio&_json=true"
# Mi Home server regions: the account is global, devices live on one region's servers.
REGIONS = ("cn", "sg", "de", "us", "ru", "i2")
# Statuses that mean the serviceToken is dead and passToken may still refresh it.
AUTH_HTTP = (401, 403, 426)
SESSION_EXPIRED = "米家登录已失效，请重新扫码"
# serviceLogin codes that mean this passToken cannot mint a serviceToken.
# 70016/70002: credentials rejected. 87001/81003: captcha or verification this client cannot finish.
_PASS_REJECTED = {70016, 70002, 87001, 81003}


def api_base(region: str) -> str:
    return "https://api.io.mi.com/app" if region == "cn" else f"https://{region}.api.io.mi.com/app"


class CloudError(Exception):
    pass


def _json(text: str) -> dict:
    return json.loads(text.replace("&&&START&&&", ""))


def _rc4(key_b64: str, payload: bytes) -> bytes:
    cipher = ARC4.new(base64.b64decode(key_b64))
    cipher.encrypt(bytes(1024))
    return cipher.encrypt(payload)


def _signed_nonce(ssecurity: str, nonce: str) -> str:
    return base64.b64encode(hashlib.sha256(base64.b64decode(ssecurity) + base64.b64decode(nonce)).digest()).decode()


def _enc_signature(path: str, signed_nonce: str, params: dict, method: str = "POST") -> str:
    parts = [method, path, *(f"{k}={v}" for k, v in params.items()), signed_nonce]
    return base64.b64encode(hashlib.sha1("&".join(parts).encode()).digest()).decode()


def _new_device_id() -> str:
    return "".join(random.choices(string.ascii_letters + string.digits, k=16))


def _set_device_cookie(http, device_id: str) -> None:
    """Put deviceId on the QR session so the long poll sends the same id as the login URL request."""
    jar = getattr(http, "cookies", None)
    setter = getattr(jar, "set", None)
    if not callable(setter):
        return
    for domain in ("xiaomi.com", "mi.com"):
        try:
            setter("deviceId", device_id, domain=domain)
        except TypeError:
            return


def _header_code(headers, name: str) -> int:
    try:
        return int(headers.get(name, 200))
    except (TypeError, ValueError):
        return 200


def _pass_token_rejected(data: dict) -> bool:
    """True when Xiaomi will not renew this passToken and the UI should ask for a new scan.

    Anything else (a busy response, a truncated body) must leave the saved login alone.
    """
    if data.get("notificationUrl") or data.get("captchaUrl") or data.get("_sign"):
        return True
    try:
        code = int(data["code"])
    except (KeyError, TypeError, ValueError):
        return False
    return code in _PASS_REJECTED


def _login_fields(data) -> bool:
    """A long-poll body is a finished scan only when every field the commit needs is present."""
    if not isinstance(data, dict) or data.get("userId") in (None, ""):
        return False
    return all(isinstance(data.get(key), str) and data[key] for key in ("passToken", "location", "ssecurity"))


def _cookie_value(resp, name: str):
    """Read a cookie from this response, or from the redirect that produced it.

    Xiaomi puts serviceToken on the STS redirect. requests leaves that cookie on the
    history entry, not on the final page.
    """
    jars = [getattr(resp, "cookies", None)]
    jars.extend(getattr(prev, "cookies", None) for prev in reversed(getattr(resp, "history", None) or ()))
    for jar in jars:
        getter = getattr(jar, "get", None)
        if not callable(getter):
            continue
        try:
            value = getter(name)
        except requests.cookies.CookieConflictError:
            # The same name set for several domains: any non-empty one is the token.
            value = next((c.value for c in jar if c.name == name and c.value), None)
        if value:
            return value
    return None


class MiCloud:
    def __init__(self, session_data: dict | None = None, on_persist: Callable[[dict], None] | None = None):
        self.data = dict(session_data or {})
        self.on_persist = on_persist
        # API calls hold this across renew. QR login uses a separate session, so it does not need the lock.
        self._lock = threading.RLock()
        self._login_gen = 0
        rand = "".join(chr(random.randint(97, 122)) for _ in range(18))
        self._agent = f"{rand}-{''.join(chr(random.randint(65, 69)) for _ in range(13))} APP/com.xiaomi.mihome APPV/10.5.201"
        self._http = requests.Session()
        # Replaced for each QR attempt so long-polling never shares a cookie jar with API calls.
        self._login_http = requests.Session()
        # Do not invent a deviceId for an already-logged-in session: Xiaomi binds passTokens to the
        # deviceId used at login, and a freshly minted one can make renew fail.
        if self.data.get("device_id"):
            self._install_device_id(self.data["device_id"])
        self._lp_url: str | None = None
        self._lp_deadline = 0.0
        self._pending_region = "cn"
        self._pending_device_id: str | None = None

    def _install_device_id(self, device_id: str) -> None:
        """Xiaomi account cookies expect a stable deviceId across renewals."""
        for domain in ("xiaomi.com", "mi.com"):
            self._http.cookies.set("deviceId", device_id, domain=domain)

    def _sync_device_id_cookies(self) -> None:
        """Make the cookie jar match self.data after a rollback or logout."""
        device_id = self.data.get("device_id")
        if device_id:
            self._install_device_id(device_id)
            return
        jar = self._http.cookies
        clear = getattr(jar, "clear", None)
        if not callable(clear):
            return
        for domain in ("xiaomi.com", "mi.com", ".xiaomi.com", ".mi.com"):
            try:
                clear(domain=domain, path="/", name="deviceId")
            except (KeyError, TypeError):
                pass

    def _persist(self) -> None:
        if self.on_persist:
            self.on_persist(dict(self.data))

    @property
    def logged_in(self) -> bool:
        return bool(self.data.get("service_token"))

    @property
    def session_expired(self) -> bool:
        """True when a previous login left user_id behind but the serviceToken is gone."""
        return bool(self.data.get("user_id")) and not self.logged_in

    @property
    def region(self) -> str:
        return self.data.get("region") or "cn"

    @property
    def login_pending(self) -> bool:
        return self._lp_url is not None and time.time() < self._lp_deadline - 30

    def clear_login(self) -> None:
        """Forget the account but keep the same deviceId so the next QR login looks like the same client."""
        with self._lock:
            # Invalidate an in-flight QR wait so a scan finishing after logout cannot write the account back.
            self._login_gen += 1
            self._lp_url = None
            device_id = self.data.get("device_id") or _new_device_id()
            self.data.clear()
            self.data["device_id"] = device_id
            self._pending_device_id = None
            self._sync_device_id_cookies()
            self._persist()

    # --- QR login -------------------------------------------------------
    def start_qr_login(self, region: str = "cn") -> dict:
        if region not in REGIONS:
            raise CloudError(f"unknown region {region}")
        # Applied once the scan succeeds, so a session that is still logged in keeps its servers meanwhile.
        with self._lock:
            # Reuse a stored deviceId. A brand-new one stays on this attempt until the scan commits,
            # so renew of an existing passToken never sees it.
            device_id = self.data.get("device_id") or self._pending_device_id or _new_device_id()
            base_gen = self._login_gen
        # A real Session is replaced per attempt. Tests inject a fake by assigning _login_http.
        login_http = self._login_http if type(self._login_http) is not requests.Session else requests.Session()
        _set_device_cookie(login_http, device_id)
        resp = login_http.get("https://account.xiaomi.com/longPolling/loginUrl", params={
            "_qrsize": "480", "qs": "%3Fsid%3Dxiaomiio%26_json%3Dtrue", "callback": "https://sts.api.io.mi.com/sts",
            "_hasLogo": "false", "sid": "xiaomiio", "serviceParam": "", "_locale": "zh_CN",
            "_dc": str(int(time.time() * 1000)),
        }, cookies={"deviceId": device_id}, timeout=10)
        if resp.status_code != 200:
            raise CloudError(f"无法发起扫码登录：HTTP {resp.status_code}")
        try:
            data = _json(resp.text)
        except ValueError as e:
            raise CloudError("无法发起扫码登录") from e
        # A payload missing the poll URL must not bump the generation: that would kill the waiter
        # already showing a QR, and this attempt would never start a replacement.
        if not isinstance(data, dict) or not all(data.get(key) for key in ("qr", "lp", "loginUrl")):
            raise CloudError("无法发起扫码登录")
        try:
            ttl = float(data.get("timeout") or 300)
        except (TypeError, ValueError):
            ttl = 300.0
        if not math.isfinite(ttl) or ttl <= 0:
            ttl = 300.0
        with self._lock:
            # Only invalidate the previous waiter once this QR is actually in hand.
            # Parsing timeout above keeps a bad value from bumping the generation halfway.
            if self._login_gen != base_gen:
                raise CloudError("扫码已被新的请求取代，请再试一次")
            self._login_gen = base_gen + 1
            self._pending_region = region
            self._pending_device_id = device_id
            self._login_http = login_http
            self._lp_url = data["lp"]
            self._lp_deadline = time.time() + ttl
            gen = self._login_gen
        # _gen is for the waiter only; hub strips it before the payload reaches the browser.
        return {"qr_url": data["qr"], "login_url": data["loginUrl"], "timeout": ttl, "_gen": gen}

    def wait_qr_login(self, gen: int | None = None) -> bool:
        """Blocks until the QR code is scanned (True), expires (False), or a newer login starts (False)."""
        if gen is None:
            with self._lock:
                gen = self._login_gen
        while True:
            with self._lock:
                if gen != self._login_gen:
                    return False
                deadline, url, login_http = self._lp_deadline, self._lp_url, self._login_http
            if not url or login_http is None or time.time() >= deadline:
                return False
            try:
                resp = login_http.get(url, timeout=10)
            except requests.exceptions.Timeout:
                continue
            except requests.RequestException:
                # A dropped connection must not burn the QR. Back off so a fast failure cannot spin.
                time.sleep(1)
                continue
            if resp.status_code != 200:
                time.sleep(1)
                continue
            try:
                data = _json(resp.text)
            except ValueError:
                time.sleep(1)
                continue
            if not _login_fields(data):
                time.sleep(1)
                continue
            token, cuser = self._read_service_token(data["location"], login_http)
            with self._lock:
                # Logout or a newer QR happened while the phone was scanning: drop this result.
                if gen != self._login_gen:
                    return False
                self._lp_url = None
                self._commit_qr_login(data, token, cuser)
                self._pending_device_id = None
                return True

    def _read_service_token(self, location: str, http) -> tuple[str, str | None]:
        """Follow the STS redirect. Retry network failures; a 200 without a cookie will not grow a token."""
        last: Exception | None = None
        for attempt in range(3):
            try:
                resp = http.get(location, timeout=10)
            except requests.RequestException as e:
                last = e
                if attempt < 2:
                    time.sleep(1)
                    continue
                raise CloudError("登录未完成，请重新扫码") from e
            token = _cookie_value(resp, "serviceToken")
            if token:
                return token, _cookie_value(resp, "cUserId")
            if resp.status_code == 200 or attempt == 2:
                raise CloudError("没有拿到登录凭证，请重新扫码")
            last = CloudError(f"HTTP {resp.status_code}")
            time.sleep(1)
        raise CloudError("登录未完成，请重新扫码") from last

    def _commit_qr_login(self, data: dict, token: str, cuser: str | None) -> None:
        """Publish the account in one update, after STS has already succeeded."""
        self.data.update(
            user_id=str(data["userId"]),
            pass_token=data["passToken"],
            region=self._pending_region,
            ssecurity=data["ssecurity"],
            service_token=token,
            login_at=time.time(),
        )
        if data.get("cUserId") or cuser:
            self.data["c_user_id"] = cuser or data["cUserId"]
        if self._pending_device_id:
            self.data["device_id"] = self._pending_device_id
            self._install_device_id(self._pending_device_id)
        self._persist()

    def _finish_login(self, ssecurity: str, location: str) -> None:
        token, cuser = self._read_service_token(location, self._http)
        updates = {"ssecurity": ssecurity, "service_token": token, "login_at": time.time()}
        if cuser:
            updates["c_user_id"] = cuser
        self.data.update(updates)
        self._persist()

    def renew(self) -> None:
        """Get a fresh serviceToken with the stored passToken (no user interaction)."""
        with self._lock:
            self._renew_unlocked()

    def _renew_unlocked(self) -> None:
        if not self.data.get("pass_token") or not self.data.get("user_id"):
            self._drop_session()
            raise CloudError(SESSION_EXPIRED)
        cookies = {"userId": self.data["user_id"], "passToken": self.data["pass_token"]}
        if self.data.get("device_id"):
            cookies["deviceId"] = self.data["device_id"]
        resp = self._http.get(SERVICE_LOGIN, headers={"User-Agent": self._agent}, cookies=cookies, timeout=10)
        # 401/403/426 here means the passToken itself is dead. Other HTTP errors are transient.
        if resp.status_code in AUTH_HTTP:
            self._drop_session()
            raise CloudError(SESSION_EXPIRED)
        if resp.status_code != 200:
            raise CloudError(f"HTTP {resp.status_code}")
        try:
            data = _json(resp.text)
        except ValueError as e:
            raise CloudError("登录续期失败") from e
        if not isinstance(data, dict):
            raise CloudError("登录续期失败")
        if not data.get("ssecurity") or not data.get("location"):
            # Only a rejected passToken logs the user out. A one-off body must not.
            if _pass_token_rejected(data):
                self._drop_session()
                raise CloudError(SESSION_EXPIRED)
            raise CloudError("登录续期失败")
        # serviceLogin consumes the old passToken. Write the replacement (and cUserId) before STS
        # so a failed token exchange cannot leave a restart with a passToken Xiaomi will reject.
        changed = False
        if data.get("passToken") and data["passToken"] != self.data.get("pass_token"):
            self.data["pass_token"] = data["passToken"]
            changed = True
        if data.get("cUserId") and data["cUserId"] != self.data.get("c_user_id"):
            self.data["c_user_id"] = data["cUserId"]
            changed = True
        if changed:
            self._persist()
        self._finish_login(data["ssecurity"], data["location"])

    def _drop_session(self) -> None:
        """Forget short-lived credentials but keep user_id/region/device_id so the UI can ask for a re-scan."""
        for key in ("service_token", "pass_token", "ssecurity"):
            self.data.pop(key, None)
        self._persist()

    # --- API ------------------------------------------------------------
    def _rc4_params(self, path: str, payload: dict, method: str) -> tuple[dict, str]:
        """Encrypted request parameters, and the signed nonce that decrypts the reply."""
        ssecurity = self.data["ssecurity"]
        millis = int(time.time() * 1000)
        nonce = base64.b64encode(os.urandom(8) + (millis // 60000).to_bytes(4, "big")).decode()
        signed = _signed_nonce(ssecurity, nonce)
        params = {"data": json.dumps(payload, separators=(",", ":") if method == "GET" else None)}
        params["rc4_hash__"] = _enc_signature(path, signed, params, method)
        params = {k: base64.b64encode(_rc4(signed, v.encode())).decode() for k, v in params.items()}
        params.update(signature=_enc_signature(path, signed, params, method), ssecurity=ssecurity, _nonce=nonce)
        return params, signed

    @property
    def _cookies(self) -> dict:
        cookies = {"userId": self.data["user_id"], "serviceToken": self.data["service_token"],
                   "yetAnotherServiceToken": self.data["service_token"], "locale": "zh_CN",
                   "channel": "MI_APP_STORE"}
        if self.data.get("c_user_id"):
            cookies["cUserId"] = self.data["c_user_id"]
        return cookies

    def _retry_auth(self, status: int, _retry: bool) -> bool:
        return _retry and status in AUTH_HTTP

    def call(self, path: str, payload: dict, _retry=True) -> dict:
        with self._lock:
            return self._call(path, payload, _retry)

    def _call(self, path: str, payload: dict, _retry: bool) -> dict:
        if not self.logged_in:
            raise CloudError(SESSION_EXPIRED if self.session_expired else "not logged in")
        params, signed = self._rc4_params(path, payload, "POST")
        resp = self._http.post(api_base(self.region) + path, params=params, timeout=15, headers={
            "Accept-Encoding": "identity", "User-Agent": self._agent,
            "Content-Type": "application/x-www-form-urlencoded",
            "x-xiaomi-protocal-flag-cli": "PROTOCAL-HTTP2", "MIOT-ENCRYPT-ALGORITHM": "ENCRYPT-RC4",
        }, cookies=self._cookies)
        if self._retry_auth(resp.status_code, _retry):
            self._renew_unlocked()
            return self._call(path, payload, False)
        if resp.status_code != 200:
            raise CloudError(f"HTTP {resp.status_code}")
        result = json.loads(_rc4(signed, base64.b64decode(resp.text)))
        if result.get("code") not in (0, None):
            if _retry and result.get("code") in (2, 3):
                self._renew_unlocked()
                return self._call(path, payload, False)
            raise CloudError(f"API error {result.get('code')}: {result.get('message')}")
        return result["result"]

    # --- camera services (business/processor.smartcamera.api.io.mi.com) ---------------------
    def camera_api(self, url: str, payload: dict, _retry=True) -> dict:
        """Signed GET to a camera service; replies come RC4-encrypted like the main API."""
        with self._lock:
            return self._camera_api(url, payload, _retry)

    def _camera_api(self, url: str, payload: dict, _retry: bool) -> dict:
        if not self.logged_in:
            raise CloudError(SESSION_EXPIRED if self.session_expired else "not logged in")
        params, signed = self._rc4_params(urlparse(url).path, payload, "GET")
        resp = self._http.get(url, params=params, cookies=self._cookies, timeout=20,
                              headers={"MIOT-ENCRYPT-ALGORITHM": "ENCRYPT-RC4", "Accept-Encoding": "identity"})
        if self._retry_auth(resp.status_code, _retry):
            self._renew_unlocked()
            return self._camera_api(url, payload, False)
        if resp.status_code != 200:
            raise CloudError(f"HTTP {resp.status_code}")
        result = json.loads(resp.text) if '"message"' in resp.text[:200] else json.loads(
            _rc4(signed, base64.b64decode(resp.text)))
        if result.get("code") not in (0, None):
            if _retry and result.get("code") in (2, 3):
                self._renew_unlocked()
                return self._camera_api(url, payload, False)
            raise CloudError(f"API error {result.get('code')}: {result.get('message')}")
        return result.get("data") or {}

    def camera_fetch(self, url: str, payload: dict | None = None, _retry=True) -> bytes:
        """Raw GET for camera media: a signed service URL when payload is given, else a pre-signed one."""
        with self._lock:
            return self._camera_fetch(url, payload, _retry)

    def _camera_fetch(self, url: str, payload: dict | None, _retry: bool) -> bytes:
        if not self.logged_in:
            raise CloudError(SESSION_EXPIRED if self.session_expired else "not logged in")
        params = None
        if payload is not None:
            params, _ = self._rc4_params(urlparse(url).path, payload, "GET")
            params["yetAnotherServiceToken"] = self.data["service_token"]
        resp = self._http.get(url, params=params, cookies=self._cookies, timeout=30)
        xiaomi_status = _header_code(resp.headers, "x-xiaomi-status-code")
        if _retry and (resp.status_code in AUTH_HTTP or xiaomi_status in AUTH_HTTP):
            self._renew_unlocked()
            return self._camera_fetch(url, payload, False)
        if resp.status_code != 200 or xiaomi_status >= 400:
            raise CloudError(f"HTTP {resp.status_code}")
        return resp.content

    def online_status(self) -> dict[str, bool]:
        """did -> whether Mi Home sees the device online, for the whole account in one request.

        Property reads keep answering with a device's last values long after it went offline, so this is the
        only trustworthy online signal for devices reached through the cloud.
        """
        result = self.call("/home/device_list", {"getVirtualModel": True, "getHuamiDevices": 1})
        return {str(d["did"]): bool(d.get("isOnline")) for d in result.get("list") or []}

    def fetch_homes(self) -> list[dict]:
        """Every home with its rooms and devices: [{id, name, rooms: [{name, dids}], devices: [...]}]."""
        homes = []
        result = self.call("/v2/homeroom/gethome", {"fg": True, "fetch_share": True, "fetch_share_dev": True,
                                                     "limit": 300, "app_ver": 7})
        for home in result.get("homelist") or []:
            devices = self.call("/v2/home/home_device_list", {
                "home_owner": int(self.data["user_id"]), "home_id": int(home["id"]), "limit": 300,
                "get_split_device": True, "support_smart_home": True,
            }).get("device_info") or []
            homes.append({
                "id": str(home["id"]),
                "name": home.get("name", ""),
                "rooms": [{"name": r["name"], "dids": [str(d) for d in r.get("dids", [])]}
                          for r in home.get("roomlist") or []],
                "devices": devices,
            })
        return homes
