import asyncio

import pytest

from homehub import hub as hub_module
from homehub.store import devices_file, settings_file

CLOUD_GW = {"did": "100000001", "name": "多功能网关", "model": "lumi.gateway.v3", "localip": "192.168.1.120",
            "token": "t" * 32, "mac": "04:CF:8C:00:00:01", "isOnline": True, "room": "客厅"}
MULTIMODE = {"did": "999", "name": "多模网关", "model": "lumi.gateway.mgl03", "localip": "192.168.1.9",
             "mac": "AA:BB:CC:DD:EE:FF", "isOnline": True, "room": "客厅"}


@pytest.fixture
def hub(tmp_path, monkeypatch):
    monkeypatch.setattr(devices_file, "path", tmp_path / "devices.json")
    monkeypatch.setattr(settings_file, "path", tmp_path / "settings.json")
    h = hub_module.Hub()
    h.restarts = 0

    async def fake_restart():
        h.restarts += 1

    h._restart_gateway = fake_restart
    h.cloud_gateways = {"100000001": CLOUD_GW, "999": MULTIMODE}
    return h


def test_unconfigured_status_lists_candidates(hub):
    status = hub.gateway_status()
    assert status["configured"] is False and status["connected"] is False
    support = {c["id"]: c["supported"] for c in status["candidates"]}
    assert support == {"100000001": True, "999": False}


def test_configure_picks_gateway_and_keeps_key_when_blank(hub):
    status = asyncio.run(hub.configure_gateway("100000001", lan_key="abcdEFGH12345678"))
    assert status["configured"] and status["has_key"] and status["ip"] == "192.168.1.120"
    assert status["mac"] == "04:CF:8C:00:00:01"
    assert "lan_key" not in status
    status = asyncio.run(hub.configure_gateway("100000001", ip="192.168.1.121", lan_key=""))
    assert status["ip"] == "192.168.1.121" and status["cloud_ip"] == "192.168.1.120"
    assert hub.records["100000001"]["lan_key"] == "abcdEFGH12345678"
    assert hub.restarts == 2
    # Typing the cloud IP back clears the override.
    asyncio.run(hub.configure_gateway("100000001", ip="192.168.1.120"))
    assert "ip_override" not in hub.records["100000001"]


def test_configure_rejects_bad_input(hub):
    with pytest.raises(ValueError, match="16"):
        asyncio.run(hub.configure_gateway("100000001", lan_key="short"))
    with pytest.raises(ValueError, match="IP"):
        asyncio.run(hub.configure_gateway("100000001", ip="192.168.3"))
    with pytest.raises(ValueError, match="不支持"):
        asyncio.run(hub.configure_gateway("999"))
    with pytest.raises(ValueError, match="同步"):
        asyncio.run(hub.configure_gateway("nope"))


def test_switching_gateway_replaces_the_old_record(hub):
    asyncio.run(hub.configure_gateway("100000001", lan_key="abcdEFGH12345678"))
    other = {**CLOUD_GW, "did": "555", "mac": "11:22:33:44:55:66", "localip": "192.168.1.50"}
    hub.cloud_gateways["555"] = other
    status = asyncio.run(hub.configure_gateway("555"))
    assert status["id"] == "555" and not status["has_key"]
    assert [r["id"] for r in hub.records.values() if r["kind"] == "gateway"] == ["555"]


def test_gateway_watch_retries_start_and_rejoins_multicast(hub, monkeypatch):
    asyncio.run(hub.configure_gateway("100000001", lan_key="abcdEFGH12345678"))
    hub.restarts = 0
    monkeypatch.setattr(hub_module, "GATEWAY_RETRY_INTERVAL", 0)

    async def run_one_iteration():
        orig_sleep = asyncio.sleep
        calls = 0

        async def fast_sleep(_delay):
            nonlocal calls
            calls += 1
            if calls >= 1:
                raise asyncio.CancelledError
            await orig_sleep(0)

        monkeypatch.setattr(hub_module.asyncio, "sleep", fast_sleep)
        with pytest.raises(asyncio.CancelledError):
            await hub._gateway_watch()

    # 1) Gateway failed to start at boot (self.gateway is None) -> triggers _restart_gateway
    hub.gateway = None
    asyncio.run(run_one_iteration())
    assert hub.restarts == 1

    # 2) Gateway exists but lost multicast (connected is False) -> triggers rejoin_multicast
    class FakeGateway:
        ip = "192.168.1.120"
        connected = False
        rejoins = 0

        async def rejoin_multicast(self):
            self.rejoins += 1

    gw = FakeGateway()
    hub.gateway = gw
    asyncio.run(run_one_iteration())
    assert gw.rejoins == 1
    assert hub.restarts == 1

    # 3) rejoin_multicast raising OSError does not crash _gateway_watch
    async def failing_rejoin():
        gw.rejoins += 1
        raise OSError(19, "No such device")

    gw.rejoin_multicast = failing_rejoin
    asyncio.run(run_one_iteration())
    assert gw.rejoins == 2
