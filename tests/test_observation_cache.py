from __future__ import annotations

from say_pilot.observation import ObservationCache


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_record_is_metadata_only_and_drops_content_fields():
    clock = FakeClock()
    cache = ObservationCache(clock=clock)

    record = cache.record(
        session="alpha", channel="ax", pid=1, window_id=2,
        query="余额 12345", tree_version="v1", node_count=12,
        metadata={
            "path": "/tmp/shot.png",
            "image_path": "/tmp/shot.png",
            "tree": "完整语义树正文",
            "text": "账户余额 12345",
            "value": "敏感值",
            "label": "保持",
            "nested": {"text": "嵌套正文", "count": 3},
        },
    )

    assert record.metadata == {"label": "保持", "nested": {"count": 3}}
    snapshot = cache.snapshot()
    assert snapshot["cache_scope"] == "metadata_only"
    rendered = str(snapshot)
    assert "完整语义树正文" not in rendered
    assert "账户余额 12345" not in rendered
    assert "/tmp/shot.png" not in rendered
    assert "余额 12345" not in rendered
    assert record.query_digest not in rendered


def test_latest_matches_query_digest_and_filters():
    clock = FakeClock()
    cache = ObservationCache(clock=clock)
    cache.record(session="alpha", channel="ax", pid=1, window_id=2, query="保存")
    cache.record(session="alpha", channel="ax", pid=1, window_id=2, query="取消")
    cache.record(session="beta", channel="ax", pid=1, window_id=2, query="保存")

    matched = cache.latest(session="alpha", query="保存")
    assert matched is not None
    assert matched.version == 1
    assert cache.latest(session="alpha", query="关闭") is None
    assert cache.latest(session="alpha", channel="vision") is None
    assert cache.latest(session="alpha", pid=9) is None
    assert cache.latest(session="alpha", window_id=9) is None
    assert cache.latest(session="alpha").version == 2
    assert cache.latest(session="beta").version == 3


def test_ttl_expiry_hides_record_from_active_lookup():
    clock = FakeClock()
    cache = ObservationCache(ttl_seconds=5.0, clock=clock)
    record = cache.record(session="alpha", channel="ax", ttl_seconds=5.0)

    assert record.active(clock.now) is True
    assert cache.snapshot()["records_active"] == 1
    clock.advance(6.0)
    assert record.active(clock.now) is False
    assert cache.latest(session="alpha") is None
    assert cache.latest(session="alpha", active_only=False) is record
    assert cache.snapshot()["records_active"] == 0


def test_invalidate_marks_matching_records_and_keeps_reason():
    clock = FakeClock()
    cache = ObservationCache(clock=clock)
    cache.record(session="alpha", channel="ax", window_id=1)
    cache.record(session="alpha", channel="ax", window_id=2)
    cache.record(session="beta", channel="ax", window_id=1)

    changed = cache.invalidate("action", session="alpha", window_id=1)

    assert changed == 1
    snapshot = cache.snapshot()
    assert snapshot["records_active"] == 2
    assert snapshot["last_invalidation"]["reason"] == "action"
    assert snapshot["last_invalidation"]["records"] == 1
    stale = [item for item in snapshot["recent"] if not item["active"]]
    assert len(stale) == 1
    assert stale[0]["invalidation_reason"] == "action"
    assert cache.latest(session="alpha", window_id=1) is None
    assert cache.latest(session="alpha", window_id=2) is not None


def test_capacity_evicts_oldest_records_and_snapshot_respects_limit():
    clock = FakeClock()
    cache = ObservationCache(max_records=3, clock=clock)
    for index in range(5):
        cache.record(session="alpha", channel="ax", node_count=index)

    snapshot = cache.snapshot(recent=10)

    assert snapshot["version"] == 5
    assert snapshot["records_total"] == 3
    assert [item["node_count"] for item in snapshot["recent"]] == [2, 3, 4]
    assert len(cache.snapshot(recent=2)["recent"]) == 2
    assert cache.snapshot(recent=0)["recent"] == []
