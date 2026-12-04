# pairwise-multi-monitor-dpi

## 领域

应用开发

## 主题

多显示器缩放与窗口迁移

## 说明

缩放按目标屏、跨屏按重绘、边界按工作区约束。

## 目录

- `desktop/__init__.py`
- `desktop/monitordpi.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_monitordpi.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
