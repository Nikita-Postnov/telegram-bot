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
    # два вызова: wg show (интерфейс-гейт) + latest-handshakes (парс)
    import subprocess, time
    outs = iter([
        "interface: wg0\n  listening port: 51820\npeer: KEY\n",
        f"KEY\t{int(time.time()) - 30}\n",   # свежий handshake → active
    ])
    monkeypatch.setattr(subprocess, "run",
        lambda *a, **k: types.SimpleNamespace(stdout=next(outs)))
    wg = SA._uptime_wg_snapshot()
    assert wg == {"peers": 1, "active": 1, "freshest_age": wg["freshest_age"]}
    assert wg["peers"] == 1 and wg["active"] == 1 and wg["freshest_age"] <= 60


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


# ── WG active-peers (latest-handshakes) ──
_NOW = 1783173887

def test_wg_active_one_stale():
    import system_addon as S
    assert S._wg_active("KEY1\t1783143393", _NOW) == {"peers": 1, "active": 0, "freshest_age": 30494}

def test_wg_active_online():
    import system_addon as S
    s = S._wg_active(f"KEY1\t{_NOW - 30}", _NOW)
    assert s["peers"] == 1 and s["active"] == 1

def test_wg_active_mixed():
    import system_addon as S
    s = S._wg_active(f"KEY1\t{_NOW - 30}\nKEY2\t{_NOW - 9999}", _NOW)
    assert s["peers"] == 2 and s["active"] == 1 and s["freshest_age"] == 30

def test_wg_active_never():
    import system_addon as S
    s = S._wg_active("KEY1\t0", _NOW)
    assert s["peers"] == 1 and s["active"] == 0 and s["freshest_age"] is None

def test_wg_active_boundary():
    import system_addon as S
    assert S._wg_active(f"K\t{_NOW - 180}", _NOW)["active"] == 1
    assert S._wg_active(f"K\t{_NOW - 181}", _NOW)["active"] == 0

def test_wg_fmt_age():
    import system_addon as S
    assert (S._fmt_age(45), S._fmt_age(600), S._fmt_age(7200), S._fmt_age(180000), S._fmt_age(None)) == ("45s","10m","2h","2d","—")

def test_wg_line_variants():
    import system_addon as S
    assert S._wg_line({"peers":2,"active":1,"freshest_age":30}) == "пиров 2 (1 активен), hs 30s"
    assert S._wg_line({"peers":0,"active":0,"freshest_age":None}) == "WG: нет пиров"
