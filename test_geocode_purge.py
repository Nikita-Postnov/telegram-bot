"""Тест purge_expired: чистка по фактическим kind + дефолт для непокрытых."""
import sqlite3
import sys
sys.path.insert(0, ".")
import geocode_cache as G

NOW = 1783200000


def _db(rows):
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE geocode_cache(kind TEXT, cache_key TEXT, "
              "result_json TEXT, created_at INT, PRIMARY KEY(kind,cache_key))")
    for kind, key, ts in rows:
        c.execute("INSERT INTO geocode_cache VALUES(?,?,?,?)", (kind, key, "{}", ts))
    c.commit()
    return c


def _purge(conn, now):
    # копия логики purge_expired на переданном conn (изоляция от реальной БД)
    deleted = 0
    kinds = [r[0] for r in conn.execute("SELECT DISTINCT kind FROM geocode_cache").fetchall()]
    for kind in kinds:
        ttl = G.TTL.get(kind, G._DEFAULT_TTL)
        cur = conn.execute("DELETE FROM geocode_cache WHERE kind=? AND created_at<?",
                           (kind, now - ttl))
        deleted += cur.rowcount
    conn.commit()
    return deleted


def test_dadata_now_in_ttl():
    assert G.TTL.get("dadata_fwd") == 30 * 86400


def test_default_ttl_exists():
    assert G._DEFAULT_TTL == 86400


def test_purge_dadata_covered():
    c = _db([("dadata_fwd", "a", NOW - 39 * 86400), ("dadata_fwd", "b", NOW - 5 * 86400)])
    assert _purge(c, NOW) == 1  # 39д > 30д → удалён; 5д → остался
    assert [r[0] for r in c.execute("SELECT cache_key FROM geocode_cache")] == ["b"]


def test_purge_unknown_kind_default():
    c = _db([("mystery", "a", NOW - 2 * 86400), ("mystery", "b", NOW - 100)])
    assert _purge(c, NOW) == 1  # дефолт 1д: 2д удалён, 100с остался


def test_purge_photon_30d():
    c = _db([("photon", "a", NOW - 40 * 86400), ("photon", "b", NOW - 10 * 86400)])
    assert _purge(c, NOW) == 1


def test_purge_empty():
    assert _purge(_db([]), NOW) == 0


def test_check_geocode_uncovered():
    import doctor_core as D
    iss = D.check_geocode_cache({"photon", "newk"}, {"photon"})
    assert len(iss) == 1 and iss[0].code == "geocode_uncovered_kind"
    assert D.check_geocode_cache({"photon"}, {"photon", "ors"}) == []
