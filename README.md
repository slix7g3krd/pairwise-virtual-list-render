# pairwise-virtual-list-render

## 领域

应用开发

## 主题

大列表虚拟滚动

## 说明

渲染按区间、行键按唯一、筛选按复位。

## 目录

- `web/__init__.py`
- `web/virtuallist.py`：15 个入口，均已实现
- `tests/test_virtuallist.py`：15 个契约用例 + 14 个行为用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 实现要点

| 线上问题 | 对应入口 | 做法 |
| --- | --- | --- |
| 十万行滚到中间白屏 | `vrt_viewport_render` | 前缀和 + 二分定位，只返回可视区 ± overscan；传入 `build` 产物时每帧开销与总行数无关 |
| 快速滚动行内容错位 | `vrt_row_key` | 行键取唯一标识，重复标识追加 `#n` 消歧；`audit`/`replay` 会报出源数据重复 |
| 点击选中上一行 | `vrt_hit_correct` | 内容坐标在前缀和上二分命中，不再用 `y // 估算行高` |
| 展开详情后滚动跳动 | `vrt_dynamic_height` | 按实测行高重算偏移；仅当被改行的整体位于可视区之上时才补偿 `scroll_top` |
| 筛选后停在空白 | `vrt_filter_reset` | 无条件复位到 0，并按新数据集重建偏移、键与窗口 |
| 缓存无限增长 | `vrt_scroll_buffer` | 只保留当前窗口的键，其余立即回收，输出保留/回收/新增明细 |

其余入口：

- `load_virtuallist` / `build_virtuallist`：加载与构建模型（唯一键、前缀偏移、指纹）。
- `render_virtuallist`：一帧渲染 = 可视窗口 + 缓存回收。
- `validate_virtuallist`：行键唯一、行高为正有限、偏移严格递增。
- `metrics_virtuallist`：行数、总高、可视/挂载行数、挂载比例等指标。
- `audit_virtuallist`：多滚动位置回放，检查窗口覆盖、键唯一、索引连续。
- `fallback_virtuallist`：坏数据（重复标识、非法行高、不可迭代）降级为空列表并给出原因。
- `determinism_virtuallist`：重复渲染比对指纹。
- `replay_virtuallist`：按序回放滚动轨迹，输出每帧窗口与键稳定性。

## 运行

```bash
python -m pytest -q
```

当前状态：29 个用例全部通过（15 契约 + 14 行为），含十万行性能回归。
