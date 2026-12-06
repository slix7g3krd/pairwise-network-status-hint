# pairwise-network-status-hint

## 领域

应用开发

## 主题

网络状态与弱网提示

## 说明

断网按提示、恢复按重试、提交按暂存。

## 目录

- `mobile/__init__.py`
- `mobile/netstatus.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_netstatus.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
