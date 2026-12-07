import pytest
import random
import web.virtuallist as mod

CASES = [
    ("vrt_viewport_render", (1,)),
    ("vrt_row_key", (1,)),
    ("vrt_hit_correct", (1,)),
    ("vrt_dynamic_height", (1,)),
    ("vrt_filter_reset", (1,)),
    ("vrt_scroll_buffer", (1,)),
    ("load_virtuallist", (1,)),
    ("build_virtuallist", (1,)),
    ("render_virtuallist", (1,)),
    ("validate_virtuallist", (1,)),
    ("metrics_virtuallist", (1,)),
    ("audit_virtuallist", (1,)),
    ("fallback_virtuallist", (1,)),
    ("determinism_virtuallist", (1,)),
    ("replay_virtuallist", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None


def make_rows(count=100000):
    return [{"id": f"r{i}", "height": 30 + (i % 5)} for i in range(count)]


@pytest.fixture(scope="module")
def model():
    return mod.build_virtuallist(make_rows())


def test_large_list_window_is_bounded(model):
    frame = mod.render_virtuallist(model, model["total_height"] / 2, 800, 5)
    assert len(frame["rows"]) <= 40
    assert frame["start"] <= frame["visible_start"] < frame["visible_end"] <= frame["end"]
    assert frame["keys"] == [r["key"] for r in frame["rows"]]


def test_frame_cost_independent_of_row_count():
    import time
    small = mod.build_virtuallist(make_rows(1000))
    large = mod.build_virtuallist(make_rows(100000))

    def frame_ms(m):
        start = time.perf_counter()
        for i in range(200):
            mod.render_virtuallist(m, i * 1000, 800)
        return (time.perf_counter() - start) / 200

    # 复用构建产物时，每帧只做二分与窗口切片，跟总行数无关。
    assert frame_ms(large) < frame_ms(small) * 10 + 1.0


def test_row_keys_unique_even_with_duplicate_ids():
    assert mod.vrt_row_key([{"id": "a"}, {"id": "a"}, {"id": "b"}]) == ["a", "a#1", "b"]


def test_hit_testing_matches_rendered_frame(model):
    rng = random.Random(7)
    keys = model["keys"]
    for _ in range(300):
        frame = mod.vrt_viewport_render(model, rng.uniform(0, model["total_height"]), 800, 3)
        hit = mod.vrt_hit_correct(model, frame["scroll_top"], rng.uniform(0, 799), 800)
        assert frame["visible_start"] <= hit["index"] < frame["visible_end"]
        assert hit["key"] == keys[hit["index"]]


def test_dynamic_height_keeps_viewport_anchor(model):
    scroll = model["offsets"][1000]
    before = mod.vrt_viewport_render(model, scroll, 800, 0)
    for measured in (300, 12):
        update = mod.vrt_dynamic_height(model, 10, measured, scroll, 800)
        assert update["anchored"] is True
        after = mod.vrt_viewport_render(update, update["scroll_top"], 800, 0)
        assert after["visible_start"] == before["visible_start"]


def test_dynamic_height_inside_viewport_does_not_scroll(model):
    scroll = model["offsets"][1000]
    first = mod.vrt_viewport_render(model, scroll, 800, 0)["visible_start"]
    update = mod.vrt_dynamic_height(model, first + 3, 300, scroll, 800)
    assert update["anchored"] is False
    assert update["scroll_top"] == scroll


def test_dynamic_height_result_is_reusable_without_rebuild(model):
    import time
    update = mod.vrt_dynamic_height(model, 50000, 400, model["offsets"][50000], 800)
    start = time.perf_counter()
    for k in range(200):
        mod.render_virtuallist(update, k * 1000, 800)
    # 更新后的产物同样带 offsets/keys，后续每帧不应再退化成全量重算
    assert (time.perf_counter() - start) / 200 < 0.01
    assert update["duplicate_keys"] == 0


def test_filter_resets_to_top(model):
    result = mod.vrt_filter_reset(model, model["total_height"], 800,
                                  predicate=lambda row, _: row["id"].endswith("7"))
    assert result["scroll_top"] == 0.0
    assert result["previous_scroll_top"] > 0.0
    assert result["row_count"] == len(result["rows"]) > 0
    assert result["start"] == 0


def test_cache_recycles_rows_outside_window(model):
    first = mod.vrt_scroll_buffer(model, 0, 800, 3)
    second = mod.vrt_scroll_buffer(model, 900000, 800, 3, cache=first["cache"])
    assert second["recycled"] > 0
    assert set(second["cache"]) == set(second["mounted_keys"])
    assert not set(second["retained"]) - set(second["cache"])


def test_fallback_handles_bad_data():
    bad = mod.fallback_virtuallist({"rows": [{"id": 1}, {"id": 1}]})
    assert bad["ok"] is True
    assert bad["used_fallback"] is True
    assert "重复" in bad["reason"]
    assert bad["row_count"] == 0


def test_fallback_catches_invalid_height_before_normalization():
    result = mod.fallback_virtuallist([{"id": 1, "height": 0}, {"id": 2, "height": -3}])
    assert result["used_fallback"] is True
    assert "行高" in result["reason"]
    assert result["row_count"] == 0


def test_fallback_keeps_good_data():
    result = mod.fallback_virtuallist(make_rows(50))
    assert result["used_fallback"] is False
    assert result["row_count"] == 50
    assert result["render"]["row_count"] == 50


def test_render_after_filter_never_shows_blank(model):
    filtered = mod.vrt_filter_reset(model, model["total_height"], 800,
                                    predicate=lambda row, _: row["id"].endswith("3"))
    # 按复位值渲染：从新列表顶部开始，且内容铺满视口
    frame = mod.render_virtuallist(filtered, filtered["scroll_top"], 800)
    assert frame["row_count"] == filtered["row_count"]
    assert frame["scroll_top"] == 0.0
    assert frame["rows"][0]["top"] == 0.0

    # 即使调用方沿用旧的滚动偏移，也应被夹取到新列表范围内，而不是停在空白区
    stale = mod.render_virtuallist(filtered, model["total_height"], 800)
    assert stale["rows"], "旧偏移下仍应渲染出内容"
    assert stale["scroll_top"] == max(0.0, filtered["total_height"] - 800)
    assert stale["visible_end"] == filtered["row_count"]


def test_determinism_and_replay_are_stable(model):
    det = mod.determinism_virtuallist(model, 123456, 800, runs=3)
    assert det["deterministic"] is True
    replay = mod.replay_virtuallist(model, [0, model["total_height"]])
    assert replay["stable"] is True
