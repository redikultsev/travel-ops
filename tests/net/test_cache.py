from travelops.net.cache import RawCache


def test_put_get_and_expiry(tmp_path):
    now = [100.0]
    cache = RawCache(tmp_path / "c.sqlite", clock=lambda: now[0])
    key = RawCache.key("GET", "https://x", {"a": 1}, None)
    cache.put(key, "src", "https://x", 200, b"body")
    assert cache.get(key, max_age=10).body == b"body"
    now[0] += 11
    assert cache.get(key, max_age=10) is None


def test_key_depends_on_body():
    assert RawCache.key("POST", "u", None, {"a": 1}) != RawCache.key("POST", "u", None, {"a": 2})


def test_latest_for_repair(tmp_path):
    cache = RawCache(tmp_path / "c.sqlite")
    cache.put("k1", "tutu", "u1", 200, b"one")
    cache.put("k2", "tutu", "u2", 200, b"two")
    assert [r.body for r in cache.latest("tutu", 5)] == [b"two", b"one"]


def _size(path):
    return path.stat().st_size


def test_pruned_answers_give_their_space_back(tmp_path):
    now, path = [0.0], tmp_path / "c.sqlite"
    cache = RawCache(path, clock=lambda: now[0])
    for i in range(20):
        cache.put(f"k{i}", "src", "u", 200, bytes([i]) * 200_000)
    cache.db.close()
    full = _size(path)
    now[0] += 31 * 86400  # a month later every answer is past its keep
    RawCache(path, clock=lambda: now[0]).db.close()
    assert _size(path) < full / 10


def test_an_old_file_that_never_gave_space_back_is_compacted_once_on_opening(tmp_path):
    import sqlite3

    path = tmp_path / "c.sqlite"
    old = sqlite3.connect(path)  # as the cache was made before: no auto_vacuum, pruned rows left as free pages
    old.execute("CREATE TABLE junk (b BLOB)")
    old.executemany("INSERT INTO junk VALUES (?)", [(b"x" * 200_000,) for _ in range(20)])
    old.commit()
    old.execute("DELETE FROM junk")
    old.commit()
    old.close()
    full = _size(path)
    RawCache(path).db.close()
    assert _size(path) < full / 10
    again = RawCache(path)  # opening it again leaves it as it is
    assert again.db.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
    again.db.close()
