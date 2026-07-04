"""test_uptime_infra.py — хелперы инфра-блока /uptime в system_addon.
Проверяет _uptime_proxy_snapshot (через мок proxy_failover) и _uptime_wg_snapshot (парс wg show)."""
import sys, types, builtins, io
import pytest


@pytest.fixture
def SA(monkeypatch):
    import system_addon as SA
    return SA


def test_proxy_snapshot_parses_and_pings(SA, monkeypatch):
    pf = types.ModuleType("proxy_failover")
    pf.parse_lines = lambda c: ("socks5 1.2.3.4 1080 u p", "socks5 5.6.7.8 1080 u p")
    pf.alive = lambda line: "1.2.3.4" in line
    monkeypatch.setitem(sys.modules, "proxy_failover", pf)
    _orig = builtins.open
    monkeypatch.setattr(builtins, "open",
        lambda p, *a, **k: io.StringIO("x") if p == "/etc/proxychains4.conf" else _orig(p, *a, **k))
    rows = SA._uptime_proxy_snapshot()
    assert rows[0][:3] == ("осн", "1.2.3.4", True)
    assert rows[1][:3] == ("рез", "5.6.7.8", False)
    assert all(isinstance(r[3], int) for r in rows)


def test_proxy_snapshot_no_conf_returns_empty(SA, monkeypatch):
    # нет proxy_failover → пусто, без исключения
    monkeypatch.setitem(sys.modules, "proxy_failover", None)
    assert SA._uptime_proxy_snapshot() == []


_WG_OUT = """interface: wg0
  listening port: 51820

peer: xyz
  latest handshake: 51 seconds ago
  transfer: 1 MiB received, 2 MiB sent"""


def test_wg_snapshot_ok(SA, monkeypatch):
    monkeypatch.setattr(SA.subprocess if hasattr(SA, "subprocess") else __import__("subprocess"),
                        "run", lambda *a, **k: types.SimpleNamespace(stdout=_WG_OUT))
    # хелпер импортит subprocess локально — патчим глобальный
    import subprocess
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: types.SimpleNamespace(stdout=_WG_OUT))
    wg = SA._uptime_wg_snapshot()
    assert wg is not None and wg[0] == 1 and wg[1] == "51s"  # _compact_hs: "51 seconds ago" -> "51s"


def test_wg_snapshot_down(SA, monkeypatch):
    import subprocess
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: types.SimpleNamespace(stdout=""))
    assert SA._uptime_wg_snapshot() is None


def test_compact_hs_full():
    import system_addon as S
    assert S._compact_hs("2 hours, 54 minutes, 8 seconds ago") == "2h 54m"

def test_compact_hs_days_hours():
    import system_addon as S
    assert S._compact_hs("1 day, 3 hours, 20 minutes ago") == "1d 3h"

def test_compact_hs_seconds_only():
    import system_addon as S
    assert S._compact_hs("8 seconds ago") == "8s"

def test_compact_hs_now_and_dash():
    import system_addon as S
    assert S._compact_hs("Now") == "только что"
    assert S._compact_hs("—") == "—"
