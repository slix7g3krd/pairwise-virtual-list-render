# pairwise-virtual-list-render

## 领域

应用开发

## 主题

大列表虚拟滚动

## 说明

渲染按区间、行键按唯一、筛选按复位。

## 目录

- `web/__init__.py`
- `web/virtuallist.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_virtuallist.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
