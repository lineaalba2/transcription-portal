from tp_app.fractional import initial_keys, key_between


def test_initial_keys_strictly_ascending():
    keys = initial_keys(50)
    assert len(keys) == 50
    assert keys == sorted(keys)
    assert len(set(keys)) == 50


def test_120_consecutive_splits_never_collide():
    """Verify arbitrary-precision ASCII base-62 survives >52 splits (where float64 fails)."""
    a, b = initial_keys(2)
    cur_left = a
    seen = {a, b}
    for _ in range(120):
        mid = key_between(cur_left, b)
        assert cur_left < mid < b
        assert mid not in seen
        seen.add(mid)
        cur_left = mid
    assert sorted(seen) == list(sorted(seen, key=lambda s: s.encode("ascii")))


def test_key_before_first_and_after_last():
    first = initial_keys(1)[0]
    before = key_between(None, first)
    after = key_between(first, None)
    assert before < first < after
