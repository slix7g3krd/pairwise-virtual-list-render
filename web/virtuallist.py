"""大列表虚拟滚动核心实现。

六个原语分别对应线上问题的修复点：

- ``vrt_viewport_render``：只按可视区间 + overscan 渲染，避免十万行全量挂载。
- ``vrt_row_key``：行键取唯一标识；重复标识用稳定后缀消歧，避免复用时错位。
- ``vrt_hit_correct``：点击坐标通过前缀和 + 二分命中，而不是 ``offset // 行高``。
- ``vrt_dynamic_height``：行高按实测值更新，并在上方行变高时做滚动锚定。
- ``vrt_filter_reset``：筛选后列表变短，滚动位置强制回到顶部并重新夹取。
- ``vrt_scroll_buffer``：缓存窗口随可视窗口按需保留、其余立即回收。

其余入口 ``load/build/render/validate/metrics/audit/fallback/determinism/replay``
都是对上述原语的组合，返回值均为可 JSON 序列化的普通 dict。
"""

from __future__ import annotations

import hashlib
import json
import math
from bisect import bisect_left, bisect_right
from collections.abc import Mapping, Sequence

DEFAULT_ROW_HEIGHT = 32.0
DEFAULT_VIEWPORT_HEIGHT = 600.0
DEFAULT_OVERSCAN = 3
MIN_ROW_HEIGHT = 1.0
DEFAULT_KEY_FIELD = "id"


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------

def _as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _as_float(value, default=0.0):
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(number):
        return default
    return number


def _coerce_height(value, default=DEFAULT_ROW_HEIGHT):
    number = _as_float(value, default)
    if number <= 0.0:
        return float(default)
    return max(MIN_ROW_HEIGHT, number)


def _clamp(value, low, high):
    if high < low:
        return low
    return min(max(value, low), high)


def _looks_like_row(value):
    return any(k in value for k in ("id", "key", "height", "values", "row", "label"))


def _normalize_rows(data, heights=None, key_field=DEFAULT_KEY_FIELD):
    """把多种输入形式归一化成 ``[{"id": ..., "height": ...}, ...]``。

    兼容：None/空、行数整数、单行 dict、行列表、标量列表、id->字段 的映射。
    不修改调用方传入的对象。
    """
    if isinstance(data, dict) and "rows" in data:
        model_heights = data.get("heights")
        if heights is None and isinstance(model_heights, Sequence) and not isinstance(model_heights, str):
            heights = model_heights
        data = data["rows"]

    if data is None:
        return []

    if isinstance(data, bool):
        data = int(data)

    if isinstance(data, int):
        count = max(0, data)
        return [
            {
                "id": index,
                "height": _coerce_height(DEFAULT_ROW_HEIGHT + (index % 4) * 4),
            }
            for index in range(count)
        ]

    if isinstance(data, str):
        data = [data]

    if isinstance(data, Mapping):
        data = [data] if _looks_like_row(data) else [
            {"id": key, "values": value} for key, value in data.items()
        ]

    if not isinstance(data, Sequence):
        try:
            data = list(data)
        except TypeError:
            raise TypeError(f"不支持的数据类型：{data.__class__.__name__}") from None

    rows = []
    for index, item in enumerate(data):
        if isinstance(item, Mapping):
            row = dict(item)
        else:
            row = {"id": item}

        if key_field in row:
            row_id = row[key_field]
        elif "key" in row:
            row_id = row["key"]
        elif "id" in row:
            row_id = row["id"]
        else:
            row_id = index
        row["id"] = row_id

        explicit_height = row.get("height")
        if heights is not None and index < len(heights) and explicit_height is None:
            explicit_height = heights[index]
        row["height"] = _coerce_height(explicit_height)
        rows.append(row)

    return rows


def _build_offsets(rows):
    offsets = [0.0]
    running = 0.0
    for row in rows:
        running += _coerce_height(row.get("height"))
        offsets.append(running)
    return offsets


def _row_key(row, index, key_field=DEFAULT_KEY_FIELD):
    if key_field in row:
        return str(row[key_field])
    if "id" in row:
        return str(row["id"])
    return str(index)


def _next_key(base_key, seen):
    occurrence = seen.get(base_key, 0)
    seen[base_key] = occurrence + 1
    return base_key if occurrence == 0 else f"{base_key}#{occurrence}"


def _coerce_scroll(value):
    return max(0.0, _as_float(value, 0.0))


def _coerce_viewport(value):
    return max(0.0, _as_float(value, DEFAULT_VIEWPORT_HEIGHT))


def _coerce_overscan(value):
    return max(0, _as_int(value, DEFAULT_OVERSCAN))


def _visible_range(offsets, scroll_top, viewport_height):
    """返回左闭右开区间 ``[first_visible, end_visible)``。"""
    count = len(offsets) - 1
    if count <= 0:
        return 0, 0
    first = bisect_right(offsets, scroll_top) - 1
    first = _clamp(first, 0, count - 1)
    end = bisect_left(offsets, scroll_top + viewport_height)
    end = _clamp(end, first + 1, count)
    return first, end


def _window(offsets, scroll_top, viewport_height, overscan):
    count = len(offsets) - 1
    if count <= 0:
        return 0, 0, 0, 0
    first, end = _visible_range(offsets, scroll_top, viewport_height)
    start = max(0, first - overscan)
    stop = min(count, end + overscan)
    return start, stop, first, end


def _max_scroll(total_height, viewport_height):
    return max(0.0, total_height - viewport_height)


def _is_built_model(value):
    """判断是否为 ``build_virtuallist`` 产物，其偏移/键可直接复用。"""
    return (
        isinstance(value, Mapping)
        and isinstance(value.get("rows"), (list, tuple))
        and isinstance(value.get("offsets"), (list, tuple))
        and len(value["offsets"]) == len(value["rows"]) + 1
    )


def _model_parts(data, key_field=DEFAULT_KEY_FIELD):
    """返回 ``(rows, keys, offsets, built)``。

    ``built`` 表示数据已是 ``build_virtuallist`` 的产物：此时 ``offsets`` 与 ``keys``
    可直接复用，每帧开销只与窗口大小相关、与总行数无关——这是十万行滚动不白屏的前提。
    原始行列表每次都会重新计算，语义上始终与传入数据一致。
    """
    if _is_built_model(data):
        rows = data["rows"]
        offsets = data["offsets"]
        keys = data.get("keys")
        if not isinstance(keys, (list, tuple)) or len(keys) != len(rows):
            keys = None
        return rows, keys, offsets, True
    rows = _normalize_rows(data, key_field=key_field)
    return rows, None, _build_offsets(rows), False


def _keys_for(rows, keys=None, key_field=DEFAULT_KEY_FIELD):
    if keys is not None and len(keys) == len(rows):
        return keys
    return vrt_row_key(rows, key_field=key_field)


def _render_parts(rows, keys, offsets, scroll_top, viewport_height, overscan):
    total_height = offsets[-1] if offsets else 0.0
    viewport_height = _coerce_viewport(viewport_height)
    overscan = _coerce_overscan(overscan)
    scroll_top = _clamp(
        _coerce_scroll(scroll_top), 0.0, _max_scroll(total_height, viewport_height)
    )
    start, stop, first, end = _window(offsets, scroll_top, viewport_height, overscan)
    window = _snapshot(rows, keys, start, stop, offsets)
    return {
        "scroll_top": scroll_top,
        "viewport_height": viewport_height,
        "overscan": overscan,
        "total_height": total_height,
        "row_count": len(rows),
        "visible_start": first,
        "visible_end": end,
        "start": start,
        "end": stop,
        "keys": window["keys"],
        "rows": window["rows"],
        "offsets": offsets,
    }


def _buffer_for(mounted_keys, cache, max_cache):
    if cache is None:
        previous = []
    elif isinstance(cache, str):
        previous = [cache]
    else:
        previous = [str(key) for key in cache]

    previous_set = set(previous)
    mounted_set = set(mounted_keys)
    retained = [key for key in previous if key in mounted_set]
    evicted = [key for key in previous if key not in mounted_set]
    added = [key for key in mounted_keys if key not in previous_set]

    survivor = list(mounted_keys)
    if max_cache is not None:
        survivor = survivor[: max(0, _as_int(max_cache, len(survivor)))]

    return {
        "mounted_keys": list(mounted_keys),
        "cache": survivor,
        "retained": retained,
        "evicted": evicted,
        "added": added,
        "recycled": len(evicted),
        "cache_size": len(survivor),
    }


def _frame(rows, keys, offsets, scroll_top, viewport_height, overscan, cache=None,
           max_cache=None):
    viewport = _render_parts(rows, keys, offsets, scroll_top, viewport_height, overscan)
    buffer = _buffer_for(viewport["keys"], cache, max_cache)
    return {
        "scroll_top": viewport["scroll_top"],
        "viewport_height": viewport["viewport_height"],
        "overscan": viewport["overscan"],
        "total_height": viewport["total_height"],
        "max_scroll": _max_scroll(viewport["total_height"], viewport["viewport_height"]),
        "row_count": viewport["row_count"],
        "start": viewport["start"],
        "end": viewport["end"],
        "visible_start": viewport["visible_start"],
        "visible_end": viewport["visible_end"],
        "keys": viewport["keys"],
        "rows": viewport["rows"],
        "buffer": buffer,
    }


def _snapshot(rows, keys, start, stop, offsets):
    return {
        "start": start,
        "end": stop,
        "keys": keys[start:stop],
        "top": offsets[start] if start < len(offsets) else offsets[-1],
        "rows": [
            {
                "index": index,
                "key": keys[index],
                "top": offsets[index],
                "height": offsets[index + 1] - offsets[index],
            }
            for index in range(start, stop)
        ],
    }


def _fingerprint(rows, keys):
    payload = json.dumps(
        {
            "keys": keys,
            "heights": [round(_coerce_height(row.get("height")), 6) for row in rows],
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 六个核心原语
# ---------------------------------------------------------------------------

def vrt_viewport_render(rows, scroll_top=0.0, viewport_height=DEFAULT_VIEWPORT_HEIGHT,
                        overscan=DEFAULT_OVERSCAN, heights=None, key_field=DEFAULT_KEY_FIELD):
    """按可视区间渲染：只返回窗口内的行，其余不挂载。

    ``scroll_top`` 会先夹取到合法范围；返回的 ``start/end`` 已包含 overscan。
    传入 ``build_virtuallist`` 的产物时复用其前缀和，每帧开销与总行数无关。
    """
    rows, keys, offsets, _ = _model_parts(rows, key_field=key_field)
    if keys is None:
        keys = vrt_row_key(rows, key_field=key_field)
    return _render_parts(rows, keys, offsets, scroll_top, viewport_height, overscan)


def vrt_row_key(rows, key_field=DEFAULT_KEY_FIELD):
    """生成稳定唯一的行键。

    缺少标识时退化为行下标；标识重复时追加 ``#n`` 后缀，保证列表项不会互相覆盖。
    """
    rows = _normalize_rows(rows, key_field=key_field)
    seen = {}
    keys = []
    for index, row in enumerate(rows):
        base = _row_key(row, index, key_field)
        keys.append(_next_key(base, seen))
    return keys


def vrt_hit_correct(rows, scroll_top=0.0, y=0.0, viewport_height=DEFAULT_VIEWPORT_HEIGHT,
                    heights=None, key_field=DEFAULT_KEY_FIELD):
    """点击命中校正。

    ``y`` 是相对视口顶部的偏移；换算成内容坐标后在前缀和上二分，返回真正命中的行，
    而不是用 ``y // 估算行高`` 得到的错位索引。
    """
    rows, keys, offsets, _ = _model_parts(rows, key_field=key_field)
    if not rows:
        return {
            "index": None,
            "row": None,
            "key": None,
            "content_y": _coerce_scroll(scroll_top) + max(0.0, _as_float(y, 0.0)),
            "local_offset": 0.0,
            "in_bounds": False,
        }

    total_height = offsets[-1]
    viewport_height = _coerce_viewport(viewport_height)
    scroll_top = _clamp(
        _coerce_scroll(scroll_top), 0.0, _max_scroll(total_height, viewport_height)
    )
    content_y = scroll_top + max(0.0, _as_float(y, 0.0))
    last = len(rows) - 1
    index = _clamp(bisect_right(offsets, content_y) - 1, 0, last)
    in_bounds = content_y < total_height
    key = _keys_for(rows, keys, key_field)[index]
    return {
        "index": index,
        "row": rows[index],
        "key": key,
        "content_y": content_y,
        "local_offset": content_y - offsets[index],
        "in_bounds": in_bounds,
    }


def vrt_dynamic_height(rows, index=None, measured=None, scroll_top=0.0,
                       viewport_height=DEFAULT_VIEWPORT_HEIGHT, key_field=DEFAULT_KEY_FIELD):
    """按实测行高更新布局，并做滚动锚定。

    传入 ``index`` 与 ``measured`` 时更新该行高度；若该行完全位于当前可视区之上，
    同步调整 ``scroll_top``，避免展开/收起导致内容跳动。两者都不传时只重算偏移。
    """
    rows = _normalize_rows(rows, key_field=key_field)
    offsets = _build_offsets(rows)
    total_height = offsets[-1]
    viewport_height = _coerce_viewport(viewport_height)
    scroll_top = _clamp(
        _coerce_scroll(scroll_top), 0.0, _max_scroll(total_height, viewport_height)
    )
    previous_offsets = list(offsets)
    previous_scroll = scroll_top
    changed = False
    anchored = False
    old_height = new_height = None

    if index is not None and 0 <= index < len(rows):
        old_height = _coerce_height(rows[index].get("height"))
        source = measured
        if source is None:
            source = rows[index].get("height", old_height)
        new_height = _coerce_height(source, default=old_height)
        if new_height != old_height:
            rows[index]["height"] = new_height
            changed = True
            offsets = _build_offsets(rows)
            total_height = offsets[-1]
            delta = new_height - old_height
            first_visible, _ = _visible_range(previous_offsets, scroll_top, viewport_height)
            # 只有被改动的行完全在可视区之上时，才需要补偿滚动位置；
            # 可视区内或下方的行变高不会把上方内容推走，浏览器会自然保持锚点。
            if index < first_visible:
                scroll_top += delta
                anchored = True
            scroll_top = _clamp(scroll_top, 0.0, _max_scroll(total_height, viewport_height))
    seen = {}
    raw_ids = []
    keys = []
    for index_, row in enumerate(rows):
        base = _row_key(row, index_, key_field)
        raw_ids.append(base)
        keys.append(_next_key(base, seen))
    start, stop, first, end = _window(offsets, scroll_top, viewport_height, DEFAULT_OVERSCAN)
    window = _snapshot(rows, keys, start, stop, offsets)
    return {
        "rows": rows,
        "keys": keys,
        "duplicate_keys": len(rows) - len(set(raw_ids)),
        "offsets": offsets,
        "previous_offsets": previous_offsets,
        "row_count": len(rows),
        "total_height": total_height,
        "index": index,
        "old_height": old_height,
        "new_height": new_height,
        "delta": (new_height - old_height) if changed else 0.0,
        "changed": changed,
        "scroll_top": scroll_top,
        "previous_scroll_top": previous_scroll,
        "anchored": bool(anchored),
        "start": start,
        "end": stop,
        "keys_rendered": window["keys"],
        "rows_rendered": window["rows"],
        "visible_start": first,
        "visible_end": end,
    }


def vrt_filter_reset(rows, scroll_top=0.0, viewport_height=DEFAULT_VIEWPORT_HEIGHT,
                     predicate=None, query=None, key_field=DEFAULT_KEY_FIELD):
    """筛选后把列表复位到顶部。

    过滤会改变总高度，旧的 ``scroll_top`` 若继续保留就会落在空白区；
    这里无条件回到 0，并按新数据集重新计算偏移与可视窗口。
    """
    rows = _normalize_rows(rows, key_field=key_field)
    original_scroll = _coerce_scroll(scroll_top)
    original_count = len(rows)

    filtered = []
    for index, row in enumerate(rows):
        if predicate is not None:
            keep = bool(predicate(row, index))
        elif query is not None:
            needle = str(query).lower()
            haystack = " ".join(
                str(value) for field, value in row.items() if field != "height"
            ).lower()
            keep = needle in haystack
        else:
            keep = True
        if keep:
            copy = dict(row)
            copy.pop("key", None)  # 派生键随高度走，不该混进业务字段
            filtered.append(copy)

    offsets = _build_offsets(filtered)
    total_height = offsets[-1]
    viewport_height = _coerce_viewport(viewport_height)
    keys = vrt_row_key(filtered, key_field=key_field)
    viewport = _render_parts(filtered, keys, offsets, 0.0, viewport_height, 0)
    return {
        "rows": filtered,
        "keys": keys,
        "offsets": offsets,
        "row_count": len(filtered),
        "removed": original_count - len(filtered),
        "total_height": total_height,
        "scroll_top": 0.0,
        "previous_scroll_top": original_scroll,
        "reset": True,
        "start": viewport["start"],
        "end": viewport["end"],
        "visible_start": viewport["visible_start"],
        "visible_end": viewport["visible_end"],
        "rows_rendered": viewport["rows"],
    }


def vrt_scroll_buffer(rows, scroll_top=0.0, viewport_height=DEFAULT_VIEWPORT_HEIGHT,
                      overscan=DEFAULT_OVERSCAN, cache=None, max_cache=None,
                      key_field=DEFAULT_KEY_FIELD):
    """缓存按需回收：只保留当前窗口（含 overscan）的行，其余立即释放。

    ``cache`` 为上一轮缓存的键集合；返回回收/保留明细，便于统计缓存体积。
    """
    rows, keys, offsets, _ = _model_parts(rows, key_field=key_field)
    if keys is None:
        keys = vrt_row_key(rows, key_field=key_field)
    frame = _frame(rows, keys, offsets, scroll_top, viewport_height, overscan,
                   cache=cache, max_cache=max_cache)
    buffer = dict(frame["buffer"])
    buffer["scroll_top"] = frame["scroll_top"]
    buffer["total_height"] = frame["total_height"]
    buffer["row_count"] = frame["row_count"]
    buffer["start"] = frame["start"]
    buffer["end"] = frame["end"]
    return buffer


# ---------------------------------------------------------------------------
# 组合入口
# ---------------------------------------------------------------------------

def load_virtuallist(source=None, heights=None, key_field=DEFAULT_KEY_FIELD):
    """加载数据源并构建初始模型。"""
    rows = _normalize_rows(source, heights=heights, key_field=key_field)
    return build_virtuallist(rows, key_field=key_field)


def build_virtuallist(rows, key_field=DEFAULT_KEY_FIELD):
    """构建带唯一行键与前缀偏移的模型。"""
    rows = _normalize_rows(rows, key_field=key_field)
    keys = vrt_row_key(rows, key_field=key_field)
    offsets = _build_offsets(rows)
    unique_ids = len({_row_key(row, index, key_field) for index, row in enumerate(rows)})
    return {
        "rows": rows,
        "keys": keys,
        "offsets": offsets,
        "row_count": len(rows),
        "total_height": offsets[-1],
        "average_height": (offsets[-1] / len(rows)) if rows else 0.0,
        "key_unique": unique_ids == len(rows),
        "duplicate_keys": len(rows) - unique_ids,
        "fingerprint": _fingerprint(rows, keys),
    }


def render_virtuallist(model, scroll_top=0.0, viewport_height=DEFAULT_VIEWPORT_HEIGHT,
                       overscan=DEFAULT_OVERSCAN, cache=None, key_field=DEFAULT_KEY_FIELD):
    """渲染一帧：可视窗口 + 缓存回收结果。"""
    rows, keys, offsets, _ = _model_parts(model, key_field=key_field)
    if keys is None:
        keys = vrt_row_key(rows, key_field=key_field)
    return _frame(rows, keys, offsets, scroll_top, viewport_height, overscan, cache=cache)


def _raw_heights(data):
    """取出调用方原始传入的 height 值，供校验使用（规范化会兜底坏值）。"""
    entries = []
    if isinstance(data, Mapping) and "rows" in data:
        rows = data["rows"]
        if isinstance(rows, Sequence) and not isinstance(rows, str):
            entries.extend(
                (index, item["height"])
                for index, item in enumerate(rows)
                if isinstance(item, Mapping) and "height" in item
            )
        heights = data.get("heights")
        if isinstance(heights, Sequence) and not isinstance(heights, str):
            entries.extend(
                (index, value)
                for index, value in enumerate(heights)
                if value is not None
            )
        return entries
    if isinstance(data, str) or not isinstance(data, Sequence):
        return []
    return [
        (index, item["height"])
        for index, item in enumerate(data)
        if isinstance(item, Mapping) and "height" in item
    ]


def validate_virtuallist(data, key_field=DEFAULT_KEY_FIELD):
    """校验行键唯一性、行高与偏移的单调性。"""
    rows = _normalize_rows(data, key_field=key_field)
    issues = []

    offsets = _build_offsets(rows)
    previous = offsets[0]
    for index in range(len(rows)):
        current = offsets[index + 1]
        if not math.isfinite(current) or current <= previous:
            issues.append(
                {"code": "height.non_positive", "index": index,
                 "detail": "行高必须为正，偏移必须严格递增"}
            )
        previous = current

    for index, raw in _raw_heights(data):
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            code = "height.invalid"
        elif not math.isfinite(float(raw)) or float(raw) <= 0.0:
            code = "height.non_positive"
        else:
            continue
        if index < len(rows):
            issues.append(
                {"code": code, "index": index,
                 "detail": "行高必须是正的有限数值"}
            )

    base_keys = [_row_key(row, index, key_field) for index, row in enumerate(rows)]
    seen = set()
    for index, key in enumerate(base_keys):
        if key in seen:
            issues.append(
                {"code": "key.duplicate", "index": index, "key": key,
                 "detail": "行键必须唯一"}
            )
        seen.add(key)

    return {
        "ok": not issues,
        "issues": issues,
        "row_count": len(rows),
        "key_unique": not any(issue["code"] == "key.duplicate" for issue in issues),
        "offsets": offsets,
        "total_height": offsets[-1],
        "fingerprint": _fingerprint(rows, vrt_row_key(rows, key_field=key_field)),
    }


def metrics_virtuallist(data, scroll_top=0.0, viewport_height=DEFAULT_VIEWPORT_HEIGHT,
                        overscan=DEFAULT_OVERSCAN, key_field=DEFAULT_KEY_FIELD):
    """输出渲染相关的量化指标。"""
    rows, keys, offsets, _ = _model_parts(data, key_field=key_field)
    viewport = _render_parts(rows, keys if keys is not None else vrt_row_key(rows, key_field=key_field),
                             offsets, scroll_top, viewport_height, overscan)
    heights = [row["height"] for row in rows]
    visible_count = viewport["visible_end"] - viewport["visible_start"]
    mounted_count = viewport["end"] - viewport["start"]
    row_count = len(rows)
    return {
        "row_count": row_count,
        "total_height": viewport["total_height"],
        "viewport_height": viewport["viewport_height"],
        "scroll_top": viewport["scroll_top"],
        "max_scroll": _max_scroll(viewport["total_height"], viewport["viewport_height"]),
        "visible_start": viewport["visible_start"],
        "visible_end": viewport["visible_end"],
        "visible_count": visible_count,
        "mounted_count": mounted_count,
        "mounted_ratio": (mounted_count / row_count) if row_count else 0.0,
        "average_height": (sum(heights) / row_count) if row_count else 0.0,
        "min_height": min(heights) if heights else 0.0,
        "max_height": max(heights) if heights else 0.0,
        "overscan": viewport["overscan"],
    }


def audit_virtuallist(data, scroll_positions=None, viewport_height=DEFAULT_VIEWPORT_HEIGHT,
                      overscan=DEFAULT_OVERSCAN, key_field=DEFAULT_KEY_FIELD):
    """回放多个滚动位置，审计窗口覆盖、行键与索引连续性。"""
    rows = _normalize_rows(data, key_field=key_field)
    total_height = _build_offsets(rows)[-1]
    viewport_height = _coerce_viewport(viewport_height)
    max_scroll = _max_scroll(total_height, viewport_height)
    if scroll_positions is None:
        scroll_positions = [max_scroll * ratio for ratio in (0.0, 0.25, 0.5, 0.75, 1.0)]

    keys = vrt_row_key(rows, key_field=key_field)
    offsets = _build_offsets(rows)
    raw_ids = [_row_key(row, index, key_field) for index, row in enumerate(rows)]
    unique_raw = len(set(raw_ids)) == len(raw_ids)

    issues = []
    frames = []
    for position in scroll_positions:
        scroll_top = _clamp(_coerce_scroll(position), 0.0, max_scroll)
        frame = _frame(rows, keys, offsets, scroll_top, viewport_height, overscan)
        frames.append({
            "scroll_top": scroll_top,
            "start": frame["start"],
            "end": frame["end"],
            "keys": frame["keys"],
        })

        expected = list(range(frame["start"], frame["end"]))
        if frame["start"] > frame["visible_start"] or frame["end"] < frame["visible_end"]:
            issues.append(
                {"code": "window.gap", "scroll_top": scroll_top,
                 "detail": "挂载区间未覆盖可视区间"}
            )
        if len(set(frame["keys"])) != len(frame["keys"]):
            issues.append(
                {"code": "key.duplicate", "scroll_top": scroll_top,
                 "detail": "同一帧内出现重复行键"}
            )
        raw_in_frame = raw_ids[frame["start"]:frame["end"]]
        if len(set(raw_in_frame)) != len(raw_in_frame):
            issues.append(
                {"code": "key.duplicate_source", "scroll_top": scroll_top,
                 "detail": "数据源标识重复，行复用会显示错位内容"}
            )
        if frame["start"] and frame["rows"] and frame["rows"][0]["top"] > scroll_top:
            issues.append(
                {"code": "window.top_gap", "scroll_top": scroll_top,
                 "detail": "首行起点高于滚动位置，顶部可能露出空白"}
            )
        indices = [row["index"] for row in frame["rows"]]
        if indices != expected:
            issues.append(
                {"code": "index.non_contiguous", "scroll_top": scroll_top,
                 "detail": "挂载行索引不连续"}
            )
        if (
            total_height > viewport_height
            and frame["rows"]
            and frame["rows"][-1]["top"] + frame["rows"][-1]["height"]
            < scroll_top + viewport_height
        ):
            issues.append(
                {"code": "window.bottom_gap", "scroll_top": scroll_top,
                 "detail": "底部未铺满视口"}
            )

    return {
        "ok": not issues,
        "issues": issues,
        "checked_frames": len(frames),
        "frames": frames,
        "row_count": len(rows),
        "total_height": total_height,
    }



def _count_duplicate_ids(rows, key_field=DEFAULT_KEY_FIELD):
    raw_ids = [_row_key(row, index, key_field) for index, row in enumerate(rows)]
    return len(raw_ids) - len(set(raw_ids))


def fallback_virtuallist(source=None, scroll_top=0.0,
                         viewport_height=DEFAULT_VIEWPORT_HEIGHT, error=None):
    """降级入口：坏数据不抛错，返回可渲染的安全模型并说明原因。

    只对两类会让渲染错位/错行的数据降级：缺少可用行标识（唯一性无法保证）、
    行高非法。其余数据（哪怕 ``validate`` 报出偏移不单调口径之外的问题）照常渲染。
    """
    reason = str(error) if error else None
    used_fallback = False
    try:
        # 必须先校验原始输入：build 阶段会把非法行高兜底成默认值，
        # 之后再校验模型就看不到 0/负数/NaN 这些真实问题。
        check = validate_virtuallist(source)
        model = build_virtuallist(source)
        if model["duplicate_keys"]:
            used_fallback = True
            reason = reason or "行标识重复，已降级为空列表"
            model = build_virtuallist([])
        elif not check["ok"]:
            used_fallback = True
            reason = reason or "行高非法，已降级为空列表"
            model = build_virtuallist([])
    except Exception as exc:  # noqa: BLE001 - 降级路径必须吞掉所有异常
        used_fallback = True
        reason = reason or f"构建失败：{exc.__class__.__name__}"
        model = build_virtuallist([])

    frame = render_virtuallist(model, scroll_top, viewport_height, 0)
    return {
        "ok": True,
        "used_fallback": used_fallback,
        "reason": reason,
        "model": model,
        "render": frame,
        "row_count": model["row_count"],
        "scroll_top": frame["scroll_top"],
        "duplicate_ids": _count_duplicate_ids(model["rows"]),
    }


def determinism_virtuallist(model, scroll_top=0.0,
                            viewport_height=DEFAULT_VIEWPORT_HEIGHT,
                            overscan=DEFAULT_OVERSCAN, runs=2):
    """重复渲染并比较指纹，确认同一输入产生同一窗口。"""
    runs = max(1, _as_int(runs, 2))
    rows, keys, offsets, _ = _model_parts(model)
    if keys is None:
        keys = vrt_row_key(rows)
    frames = [
        _frame(rows, keys, offsets, scroll_top, viewport_height, overscan)
        for _ in range(runs)
    ]
    payloads = [
        json.dumps(
            {
                "scroll_top": frame["scroll_top"],
                "start": frame["start"],
                "end": frame["end"],
                "keys": frame["keys"],
                "rows": [
                    {"index": row["index"], "key": row["key"],
                     "top": row["top"], "height": row["height"]}
                    for row in frame["rows"]
                ],
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        for frame in frames
    ]
    digests = [hashlib.sha256(payload.encode("utf-8")).hexdigest() for payload in payloads]
    first = frames[0]
    return {
        "deterministic": len(set(digests)) == 1,
        "digest": digests[0],
        "digests": digests,
        "runs": runs,
        "scroll_top": first["scroll_top"],
        "start": first["start"],
        "end": first["end"],
        "keys": first["keys"],
        "row_count": first["row_count"],
    }


def replay_virtuallist(model, scroll_positions=None,
                       viewport_height=DEFAULT_VIEWPORT_HEIGHT,
                       overscan=DEFAULT_OVERSCAN, key_field=DEFAULT_KEY_FIELD):
    """按时间顺序回放滚动序列，输出每帧窗口与键稳定性。"""
    rows, keys, offsets, _ = _model_parts(model, key_field=key_field)
    total_height = offsets[-1] if offsets else 0.0
    viewport_height = _coerce_viewport(viewport_height)
    max_scroll = _max_scroll(total_height, viewport_height)
    if scroll_positions is None:
        scroll_positions = [0.0, max_scroll * 0.5, max_scroll]

    if keys is None:
        keys = vrt_row_key(rows, key_field=key_field)

    frames = []
    all_keys = []
    for position in scroll_positions:
        frame = _render_parts(rows, keys, offsets, position, viewport_height, overscan)
        frame_keys = list(frame["keys"])
        all_keys.extend(frame_keys)
        frames.append({
            "scroll_top": frame["scroll_top"],
            "start": frame["start"],
            "end": frame["end"],
            "visible_start": frame["visible_start"],
            "visible_end": frame["visible_end"],
            "keys": frame_keys,
        })

    duplicate_frames = sum(
        1 for frame in frames if len(set(frame["keys"])) != len(frame["keys"])
    )
    raw_ids = [_row_key(row, index, key_field) for index, row in enumerate(rows)]
    duplicate_source = len(set(raw_ids)) != len(raw_ids)
    return {
        "frame_count": len(frames),
        "frames": frames,
        "keys": all_keys,
        "duplicate_frames": duplicate_frames,
        "duplicate_source_keys": duplicate_source,
        "stable": duplicate_frames == 0 and not duplicate_source,
        "scroll_positions": [frame["scroll_top"] for frame in frames],
        "row_count": len(rows),
        "total_height": total_height,
        "max_scroll": max_scroll,
    }


__all__ = [
    "vrt_viewport_render",
    "vrt_row_key",
    "vrt_hit_correct",
    "vrt_dynamic_height",
    "vrt_filter_reset",
    "vrt_scroll_buffer",
    "load_virtuallist",
    "build_virtuallist",
    "render_virtuallist",
    "validate_virtuallist",
    "metrics_virtuallist",
    "audit_virtuallist",
    "fallback_virtuallist",
    "determinism_virtuallist",
    "replay_virtuallist",
]
