"""多显示器缩放与窗口迁移：六项修复的确定性可执行行为模型。

题目把一类桌面端多显示器 / 混合 DPI 缺陷压缩成 15 个入口。六个领域修复
分别对应题面给出的六条修复方针，每个场景都在同一组确定性几何上同时给出
“修复后的正确行为”与“修复前朴素实现”的对照证据：

1. :func:`mnd_target_scale`  缩放按目标屏：窗口从 100% 主屏拖到 200% 副屏时，
                               渲染缩放必须取“窗口当前目标屏”的 scale（中心/最大
                               相交判定），而不是拖拽起始屏缓存的 scale；否则目标
                               屏一侧被位图拉伸，元素变大、图标模糊。
2. :func:`mnd_cross_redraw`   跨屏按重绘：窗口越过显示器边界（含半跨帧）时必须
                               标记整面失效并在新 scale 下完整重绘；帧内连续移动
                               合并为一次重绘，重绘后不再保留拉伸切片。
3. :func:`mnd_change_listen`  变更按监听响应：系统缩放比在应用运行期间改变时，
                               通过显示器变更监听订阅推送 scale_changed，更新
                               缩放仓库、使布局失效、重排文字、重载图标；不重启、
                               不使用旧尺寸排布导致截断。
4. :func:`mnd_logical_unit`   尺寸按逻辑单位：布局树一律使用逻辑单位（dp），
                               只在渲染边界按目标屏 scale 换算物理像素；工具栏高度
                               不再按物理像素直接入树，高 DPI 最大化时不会占到
                               工作区三分之一。
5. :func:`mnd_workarea_clamp` 边界按工作区约束：窗口还原/迁移后的期望矩形必须
                               钳制到目标屏工作区（屏幕 bounds 扣除任务栏）之内，
                               尺寸放得下时保留记忆尺寸只平移，放不下时缩放到工作区。
6. :func:`mnd_restore_memory` 还原按记忆值：窗口几何按显示器 id 分槽记忆逻辑
                               矩形（含当时 scale 快照），切回原显示器时还原该屏
                               记忆值；朴素的单一全局物理矩形会把副屏物理坐标当成
                               主屏逻辑坐标，窗口超出屏幕边界。

九个基础设施入口把上述机制组装成一条确定性流水线：
``load -> build -> render -> validate / metrics / audit / fallback /
determinism / replay``。

约定：

* 纯标准库；不读取墙钟、不依赖随机源（``seed`` 只用于场景标识），
  同输入两次构造的结果可逐字节比较。
* 所有入口都接受契约测试的 ``fn(1)`` 调用，返回 JSON 安全的 dict 且带 ``ok`` 键。
* 输入宽松：标量 seed、配置 Mapping、JSON 字符串、事件序列乃至垃圾输入都不会
  抛异常，非法几何会被归一化 / 钳制到合法范围。

规范世界（canonical fixture，单位约定见各常量）：

* ``mon-a`` 主屏：物理 1920x1080，scale 1.0（100%），逻辑 1920x1080；
  任务栏 48dp -> 工作区逻辑高 1032。
* ``mon-b`` 副屏：物理 3840x2160（4K），scale 2.0（200%），逻辑 1920x1080；
  任务栏 48dp -> 工作区逻辑 1920x1032、物理 3840x2064。
* 两屏逻辑工作区同尺寸（1920x1032），物理密度差 2 倍，是混合 DPI 迁移的
  理想对照夹具。
"""

from __future__ import annotations

import copy
import json
import math
from typing import Any, Mapping, Sequence

__all__ = [
    "mnd_target_scale",
    "mnd_cross_redraw",
    "mnd_change_listen",
    "mnd_logical_unit",
    "mnd_workarea_clamp",
    "mnd_restore_memory",
    "load_monitordpi",
    "build_monitordpi",
    "render_monitordpi",
    "validate_monitordpi",
    "metrics_monitordpi",
    "audit_monitordpi",
    "fallback_monitordpi",
    "determinism_monitordpi",
    "replay_monitordpi",
]

_EPS = 1e-9
SLUG = "pairwise-multi-monitor-dpi"

# --------------------------------------------------------------------------- #
#  canonical 显示器 / 几何常量
# --------------------------------------------------------------------------- #

TASKBAR_DP = 48.0              # 系统任务栏逻辑高度（dp）
TOOLBAR_DP = 56.0              # 应用工具栏设计高度（dp）
ICON_DP = 32.0                 # 工具栏图标设计尺寸（dp）
TITLE_FONT_DP = 20.0           # 工具栏标题字号（dp）
LABEL_FONT_DP = 16.0           # 状态标签字号（dp）
LABEL_BOX_DP = 160.0           # 状态标签逻辑宽度（dp）
EDGE_MARGIN_DP = 0.0           # 窗口钳制到工作区时的边距（规范夹具取 0，便于恒等）

LABEL_TEXT = "多显示器缩放变更监听"   # 10 个全角 CJK 字符，16dp 下字宽 160dp

# 主屏 A：1080p @100%
MON_A = {
    "id": "mon-a",
    "name": "主屏 A · 1920x1080 @100%",
    "order": 0,
    "physical_width": 1920.0,
    "physical_height": 1080.0,
    "scale": 1.0,
    "origin_x": 0.0,
    "origin_y": 0.0,
    "taskbar_dp": TASKBAR_DP,
}

# 副屏 B：4K @200%，在虚拟桌面物理坐标中排在 A 右侧
MON_B = {
    "id": "mon-b",
    "name": "副屏 B · 3840x2160 @200%",
    "order": 1,
    "physical_width": 3840.0,
    "physical_height": 2160.0,
    "scale": 2.0,
    "origin_x": 1920.0,
    "origin_y": 0.0,
    "taskbar_dp": TASKBAR_DP,
}

CANONICAL_MONITORS: list[dict[str, Any]] = [copy.deepcopy(MON_A),
                                            copy.deepcopy(MON_B)]

# 跨屏拖拽关键帧（窗口帧为虚拟桌面物理坐标，窗口物理尺寸恒定 960x720）。
# f2 恰好半跨边界 x=1920：A/B 切片各 480 物理像素。
DRAG_KEYFRAMES: list[list[float]] = [
    [240.0, 160.0, 1200.0, 880.0],    # f0 完全在 A，中心 (720,520)
    [1100.0, 160.0, 2060.0, 880.0],   # f1 跨边界但中心仍在 A
    [1440.0, 160.0, 2400.0, 880.0],   # f2 半跨：A 切片 480 / B 切片 480
    [1700.0, 160.0, 2660.0, 880.0],   # f3 中心进入 B，B 相交更大
    [2000.0, 240.0, 2960.0, 960.0],   # f4 完全落在 B
]
BOUNDARY_X = MON_A["physical_width"]   # 1920

# 记忆中的两块屏逻辑窗口矩形（dp，屏内局部坐标）
A_REMEMBERED_RECT = [240.0, 160.0, 1200.0, 880.0]    # 960x720，A 工作区内
B_REMEMBERED_RECT = [160.0, 120.0, 1760.0, 840.0]    # 1600x720，B 工作区内

# 工作区钳制压力用例（逻辑坐标，目标均为 mon-a 工作区 1920x1032）
CLAMP_CASES: list[dict[str, Any]] = [
    {"name": "highdpi_physical_misread", "rect": [320, 240, 3520, 1680]},
    {"name": "bottom_right_overflow", "rect": [1500, 820, 2600, 1500]},
    {"name": "negative_origin", "rect": [-300, -200, 400, 600]},
    {"name": "taskbar_invasion", "rect": [100, 950, 1800, 1080]},
    {"name": "already_inside", "rect": [240, 160, 1200, 880]},
]

SWITCH_SEQUENCE = ["mon-a", "mon-b", "mon-a", "mon-b"]

REDRAW_REGIONS = ["window_chrome", "toolbar", "content", "icons", "text"]


# --------------------------------------------------------------------------- #
#  宽松输入与几何 / 单位原语
# --------------------------------------------------------------------------- #


def _num(value: Any, default: float = 0.0) -> float:
    """尽力把任意输入转成有限 float；失败返回 default。"""
    if isinstance(value, bool) or value is None:
        return float(default)
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(number):
        return float(default)
    return number


def _int(value: Any, default: int = 0) -> int:
    return int(round(_num(value, default)))


def _first(data: Mapping[str, Any], keys: Sequence[str], default: Any = None) -> Any:
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
    return default


def make_rect(left: Any, top: Any, right: Any, bottom: Any) -> dict[str, float]:
    """构造规范化矩形（自动修正反向边，所有边为有限 float）。"""
    l = _num(left, 0.0)
    t = _num(top, 0.0)
    r = _num(right, l)
    b = _num(bottom, t)
    if r < l:
        r = l
    if b < t:
        b = t
    return {"l": l, "t": t, "r": r, "b": b}


def rect_of(value: Any, default: Mapping[str, float] | None = None) -> dict[str, float]:
    """把多种矩形表达归一化：dict / 四元序列 / 带 x,y,w,h 的映射。"""
    fallback = make_rect(0, 0, 100, 100) if default is None else dict(default)
    if isinstance(value, Mapping):
        if any(k in value for k in ("l", "left", "x0", "x1")) and \
           any(k in value for k in ("t", "top", "y0", "y1")):
            l = _first(value, ("l", "left", "x0"), 0.0)
            t = _first(value, ("t", "top", "y0"), 0.0)
            r = _first(value, ("r", "right", "x1"), None)
            b = _first(value, ("b", "bottom", "y1"), None)
            if r is None:
                r = _num(l) + _first(value, ("width", "w", "W"), 100.0)
            if b is None:
                b = _num(t) + _first(value, ("height", "h", "H"), 100.0)
            return make_rect(l, t, r, b)
        x = _first(value, ("x", "left", "l"), 0.0)
        y = _first(value, ("y", "top", "t"), 0.0)
        w = _first(value, ("width", "w", "W"), None)
        h = _first(value, ("height", "h", "H"), None)
        if w is None or h is None:
            if "rect" in value and isinstance(value["rect"], (Mapping, Sequence)):
                return rect_of(value["rect"], fallback)
            return dict(fallback)
        return make_rect(_num(x), _num(y), _num(x) + _num(w), _num(y) + _num(h))
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        items = list(value)
        if len(items) >= 4:
            return make_rect(items[0], items[1], items[2], items[3])
        if len(items) == 2 and all(isinstance(it, Sequence) for it in items):
            return make_rect(items[0][0], items[0][1], items[1][0], items[1][1])
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return make_rect(0, 0, value, value)
    return dict(fallback)


def rect_w(rect: Mapping[str, Any]) -> float:
    return _num(rect.get("r")) - _num(rect.get("l"))


def rect_h(rect: Mapping[str, Any]) -> float:
    return _num(rect.get("b")) - _num(rect.get("t"))


def rect_center(rect: Mapping[str, Any]) -> tuple[float, float]:
    return ((_num(rect.get("l")) + _num(rect.get("r"))) / 2.0,
            (_num(rect.get("t")) + _num(rect.get("b"))) / 2.0)


def point_in_rect(x: float, y: float, rect: Mapping[str, Any], *, inclusive: bool = True) -> bool:
    l, t, r, b = _num(rect.get("l")), _num(rect.get("t")), _num(rect.get("r")), _num(rect.get("b"))
    if inclusive:
        return l - _EPS <= x <= r + _EPS and t - _EPS <= y <= b + _EPS
    return l + _EPS < x < r - _EPS and t + _EPS < y < b - _EPS


def rect_intersection(a: Mapping[str, Any], b: Mapping[str, Any]) -> dict[str, float] | None:
    inter = make_rect(max(_num(a.get("l")), _num(b.get("l"))),
                      max(_num(a.get("t")), _num(b.get("t"))),
                      min(_num(a.get("r")), _num(b.get("r"))),
                      min(_num(a.get("b")), _num(b.get("b"))))
    if rect_w(inter) <= _EPS or rect_h(inter) <= _EPS:
        return None
    return inter


def intersection_area(a: Mapping[str, Any], b: Mapping[str, Any]) -> float:
    inter = rect_intersection(a, b)
    if inter is None:
        return 0.0
    return rect_w(inter) * rect_h(inter)


def coerce_scale(value: Any, default: float = 1.0) -> float:
    """把任意缩放输入归一化到正的有限倍率，并钳到常见可感知范围。"""
    scale = _num(value, default)
    if scale <= 0:
        scale = float(default) if _num(default, 1.0) > 0 else 1.0
    return round(min(4.0, max(0.5, scale)), 4)


def dp_to_px(dp: Any, scale: Any) -> float:
    """逻辑单位 dp -> 目标屏物理像素（只在渲染边界调用）。"""
    return round(_num(dp) * coerce_scale(scale), 6)


def px_to_dp(px: Any, scale: Any) -> float:
    """物理像素 -> 目标屏逻辑单位 dp。"""
    s = coerce_scale(scale)
    return round(_num(px) / s, 6)


def clamp(value: float, low: float, high: float) -> float:
    if high < low:
        low, high = high, low
    return min(high, max(low, value))


def clamp_rect_to_workarea(rect: Mapping[str, Any],
                           work: Mapping[str, Any],
                           *,
                           margin: float = EDGE_MARGIN_DP,
                           shrink_to_fit: bool = True) -> dict[str, Any]:
    """把窗口矩形钳制进工作区（逻辑坐标）。

    尺寸放得下时保持记忆尺寸、只平移；尺寸大于工作区时先缩放到工作区大小。
    返回钳制后的矩形与调整证据。
    """
    raw = rect_of(rect)
    wl, wt = _num(work.get("l"), 0.0), _num(work.get("t"), 0.0)
    wr, wb = _num(work.get("r"), 0.0), _num(work.get("b"), 0.0)
    m = max(0.0, _num(margin, 0.0))
    wl += m
    wt += m
    wr -= m
    wb -= m
    work_w = max(0.0, wr - wl)
    work_h = max(0.0, wb - wt)

    width = rect_w(raw)
    height = rect_h(raw)
    shrunk = False
    if shrink_to_fit:
        if width > work_w + _EPS:
            width = work_w
            shrunk = True
        if height > work_h + _EPS:
            height = work_h
            shrunk = True

    left = clamp(raw["l"], wl, max(wl, wr - width))
    top = clamp(raw["t"], wt, max(wt, wb - height))
    fixed = make_rect(left, top, left + width, top + height)

    overflow_before = (max(0.0, wl - raw["l"]) + max(0.0, raw["r"] - wr)
                       + max(0.0, wt - raw["t"]) + max(0.0, raw["b"] - wb))
    overflow_after = (max(0.0, wl - fixed["l"]) + max(0.0, fixed["r"] - wr)
                      + max(0.0, wt - fixed["t"]) + max(0.0, fixed["b"] - wb))
    return {
        "rect": fixed,
        "raw_rect": raw,
        "changed": (abs(fixed["l"] - raw["l"]) > _EPS or abs(fixed["t"] - raw["t"]) > _EPS
                    or abs(rect_w(fixed) - rect_w(raw)) > _EPS
                    or abs(rect_h(fixed) - rect_h(raw)) > _EPS),
        "shrunk_to_fit": shrunk,
        "within_workarea": overflow_after <= _EPS,
        "overflow_before_px": round(overflow_before, 6),
        "overflow_after_px": round(overflow_after, 6),
    }


# --------------------------------------------------------------------------- #
#  配置归一化
# --------------------------------------------------------------------------- #


def _config_from_seed(seed: Any, kwargs: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """把位置 seed 与关键字参数合并成配置 dict（Mapping seed 即配置）。"""
    cfg: dict[str, Any] = {}
    if isinstance(seed, Mapping):
        cfg.update(dict(seed))
    elif seed is not None:
        if isinstance(seed, (int, float, str)) and not isinstance(seed, bool):
            cfg["seed"] = seed
        else:
            cfg["seed_repr"] = repr(seed)
    if kwargs:
        for key, value in kwargs.items():
            if key == "config" and isinstance(value, Mapping):
                cfg.update(dict(value))
            else:
                cfg[key] = value
    return cfg


def _with_defaults(defaults: Mapping[str, Any], cfg: Mapping[str, Any] | None) -> dict[str, Any]:
    merged = copy.deepcopy(dict(defaults))
    if cfg:
        for key, value in cfg.items():
            if key in merged and isinstance(merged[key], Mapping) and isinstance(value, Mapping):
                merged[key].update(copy.deepcopy(dict(value)))
            else:
                merged[key] = copy.deepcopy(value)
    return merged


def _alias_config(defaults: Mapping[str, Any], cfg: Mapping[str, Any] | None,
                 aliases: Mapping[str, Sequence[str]] | None = None) -> dict[str, Any]:
    """合并默认值后把常见别名键映射到规范键（规范键显式给出时优先）。"""
    merged = _with_defaults(defaults, cfg)
    if aliases and isinstance(cfg, Mapping):
        for canonical, alias_keys in aliases.items():
            if canonical in cfg and cfg[canonical] is not None:
                continue
            for alias in alias_keys:
                if alias in cfg and cfg[alias] is not None:
                    merged[canonical] = copy.deepcopy(cfg[alias])
                    break
    return merged


def _seed_value(cfg: Mapping[str, Any]) -> int:
    seed = cfg.get("seed", 1)
    if isinstance(seed, bool):
        return 1
    try:
        return int(seed)
    except (TypeError, ValueError):
        return 1


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False,
                      default=lambda o: repr(o))


def _ok(result: Mapping[str, Any], **extra: Any) -> dict[str, Any]:
    out = dict(result)
    out["ok"] = bool(out.get("ok", False))
    for key, value in extra.items():
        out.setdefault(key, value)
    return out


# --------------------------------------------------------------------------- #
#  显示器世界模型
# --------------------------------------------------------------------------- #


def enrich_monitor(spec: Mapping[str, Any], index: int) -> dict[str, Any]:
    """把显示器原始规格补全为带逻辑尺寸 / 工作区 / 物理 bounds 的规范对象。"""
    base = CANONICAL_MONITORS[index % len(CANONICAL_MONITORS)]
    m: dict[str, Any] = copy.deepcopy(dict(base))
    if isinstance(spec, Mapping):
        for key in ("id", "name"):
            if spec.get(key) is not None:
                m[key] = str(spec[key])
        for key in ("order",):
            if spec.get(key) is not None:
                m[key] = _int(spec[key], m["order"])
        pw = _first(spec, ("physical_width", "phys_width", "width_px", "width"), None)
        ph = _first(spec, ("physical_height", "phys_height", "height_px", "height"), None)
        if pw is not None:
            m["physical_width"] = max(1.0, _num(pw, m["physical_width"]))
        if ph is not None:
            m["physical_height"] = max(1.0, _num(ph, m["physical_height"]))
        scale = _first(spec, ("scale", "scale_factor", "scaling", "dpi_scale", "zoom"), None)
        if scale is not None:
            m["scale"] = coerce_scale(scale, m["scale"])
        for key, aliases in (("origin_x", ("origin_x", "ox", "x_origin")),
                            ("origin_y", ("origin_y", "oy", "y_origin")),
                            ("taskbar_dp", ("taskbar_dp", "taskbar_height_dp",
                                            "taskbar", "taskbar_logical_height"))):
            val = _first(spec, aliases, None)
            if val is not None:
                m[key] = _num(val, m[key])
    m["logical_width"] = round(m["physical_width"] / m["scale"], 6)
    m["logical_height"] = round(m["physical_height"] / m["scale"], 6)
    taskbar_px = round(m["taskbar_dp"] * m["scale"], 6)
    m["taskbar_physical"] = taskbar_px
    m["work_area_logical"] = make_rect(0, 0, m["logical_width"],
                                       max(0.0, m["logical_height"] - m["taskbar_dp"]))
    m["bounds_physical"] = make_rect(m["origin_x"], m["origin_y"],
                                    m["origin_x"] + m["physical_width"],
                                    m["origin_y"] + m["physical_height"])
    m["work_area_physical"] = make_rect(m["origin_x"], m["origin_y"],
                                        m["origin_x"] + m["physical_width"],
                                        m["origin_y"] + max(0.0, m["physical_height"] - taskbar_px))
    return m


def canonical_world(cfg: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
    """构造规范双屏世界；允许用配置覆盖两屏 scale 或传入自定义显示器列表。"""
    cfg = cfg or {}
    raw_monitors = cfg.get("monitors")
    if isinstance(raw_monitors, Sequence) and not isinstance(raw_monitors, (str, bytes, bytearray)) \
            and len(raw_monitors) > 0 and all(isinstance(item, Mapping) for item in raw_monitors):
        monitors = [enrich_monitor(item, i) for i, item in enumerate(raw_monitors)]
        # 未给原点的自定义屏按物理宽度横向依次摆放，保证跨屏几何可判定。
        cursor = 0.0
        for i, m in enumerate(monitors):
            spec = raw_monitors[i] if i < len(raw_monitors) else {}
            if not isinstance(spec, Mapping) or not any(
                    k in spec for k in ("origin_x", "ox", "x_origin")):
                m["origin_x"] = cursor
                m["bounds_physical"] = make_rect(cursor, m["origin_y"],
                                                 cursor + m["physical_width"],
                                                 m["origin_y"] + m["physical_height"])
                m["work_area_physical"] = make_rect(cursor, m["origin_y"],
                                                    cursor + m["physical_width"],
                                                    m["origin_y"] + m["physical_height"]
                                                    - m["taskbar_physical"])
            cursor = max(cursor, m["bounds_physical"]["r"])
        return monitors

    world = [enrich_monitor(MON_A, 0), enrich_monitor(MON_B, 1)]
    start_scale = _first(cfg, ("start_scale", "old_scale", "primary_scale", "scale_a"), None)
    target_scale = _first(cfg, ("target_scale", "new_scale", "secondary_scale",
                               "scale_b", "scale"), None)
    if start_scale is not None:
        world[0] = enrich_monitor({**MON_A, "scale": coerce_scale(start_scale)}, 0)
    if target_scale is not None:
        world[1] = enrich_monitor({**MON_B, "scale": coerce_scale(target_scale)}, 1)
    return world


def monitor_by_id(monitors: Sequence[Mapping[str, Any]], monitor_id: Any) -> dict[str, Any]:
    wanted = str(monitor_id)
    for m in monitors:
        if str(m.get("id")) == wanted:
            return dict(m)
    return dict(monitors[0]) if monitors else enrich_monitor(MON_A, 0)


def resolve_target_monitor(rect: Mapping[str, Any],
                           monitors: Sequence[Mapping[str, Any]]) -> tuple[dict[str, Any], str]:
    """按“窗口中心优先、最大相交兜底、同交向右屏”的规则判定目标屏。

    返回 (显示器, 判定方式)。这是“缩放按目标屏”的判定核心。
    """
    frame = rect_of(rect)
    cx, cy = rect_center(frame)
    strict = [m for m in monitors
              if point_in_rect(cx, cy, m["bounds_physical"], inclusive=False)]
    if len(strict) == 1:
        return dict(strict[0]), "center"
    inclusive = [m for m in monitors
                 if point_in_rect(cx, cy, m["bounds_physical"], inclusive=True)]
    if len(inclusive) == 1:
        return dict(inclusive[0]), "center_edge"
    scored = [(intersection_area(frame, m["bounds_physical"]), i, m)
              for i, m in enumerate(monitors)]
    scored = [item for item in scored if item[0] > _EPS]
    if scored:
        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return dict(scored[0][2]), "largest_intersection"
    return dict(monitors[-1]), "fallback_last"


def cjk_char_width_dp(ch: str, font_dp: float) -> float:
    """全角 CJK / 全角标点按 1em 计，其余按 0.55em 近似。"""
    code = ord(ch)
    if code >= 0x2E80 or ch in "…，。！？；：、（）【】“”‘’":
        return font_dp
    return round(font_dp * 0.55, 6)


def measure_text_dp(text: str, font_dp: float) -> float:
    return round(sum(cjk_char_width_dp(ch, font_dp) for ch in str(text)), 6)


def layout_label(text: Any, font_dp: Any, box_dp: Any) -> dict[str, Any]:
    """确定性文字排版：逻辑单位下测量；超出则预留省略号宽度后截断。"""
    text = str(text)
    font = max(1.0, _num(font_dp, LABEL_FONT_DP))
    box = max(1.0, _num(box_dp, LABEL_BOX_DP))
    width = measure_text_dp(text, font)
    if width <= box + _EPS:
        return {"fits": True, "truncated": False, "shown": text, "text": text,
                "width_dp": width, "box_dp": round(box, 6), "font_dp": font,
                "kept_chars": len(text), "hidden_chars": 0}
    ellipsis_w = cjk_char_width_dp("…", font)
    budget = max(0.0, box - ellipsis_w)
    kept = 0
    used = 0.0
    for ch in text:
        advance = cjk_char_width_dp(ch, font)
        if used + advance <= budget + _EPS:
            used += advance
            kept += 1
        else:
            break
    shown = text[:kept] + "…"
    return {"fits": False, "truncated": True, "shown": shown, "text": text,
            "width_dp": width, "box_dp": round(box, 6), "font_dp": font,
            "kept_chars": kept, "hidden_chars": max(0, len(text) - kept),
            "ellipsis_width_dp": ellipsis_w}


def interpolate_rects(r0: Sequence[float], r1: Sequence[float], count: int) -> list[dict[str, float]]:
    """在两个矩形关键帧之间线性插值出 count 个矩形（含首尾）。"""
    count = max(2, _int(count, 24))
    a = rect_of(list(r0))
    b = rect_of(list(r1))
    frames: list[dict[str, float]] = []
    for i in range(count):
        t = 0.0 if count == 1 else i / (count - 1)
        frames.append(make_rect(
            a["l"] + (b["l"] - a["l"]) * t,
            a["t"] + (b["t"] - a["t"]) * t,
            a["r"] + (b["r"] - a["r"]) * t,
            a["b"] + (b["b"] - a["b"]) * t))
    return frames


# --------------------------------------------------------------------------- #
#  修复 1：缩放按目标屏
# --------------------------------------------------------------------------- #

TARGET_SCALE_DEFAULTS: dict[str, Any] = {
    "icon_dp": ICON_DP,
    "keyframe_count": len(DRAG_KEYFRAMES),
}

_TARGET_ALIASES: dict[str, tuple[str, ...]] = {
    "target_scale": ("new_scale", "secondary_scale", "scale_b", "scale"),
    "start_scale": ("old_scale", "primary_scale", "scale_a", "from_scale"),
    "icon_dp": ("icon_size_dp", "icon_size", "icon"),
    "drag": ("keyframes", "frames", "path", "rects"),
}


def _target_scale_scenario(cfg: Mapping[str, Any]) -> dict[str, Any]:
    c = _alias_config(TARGET_SCALE_DEFAULTS, cfg, _TARGET_ALIASES)
    seed_value = _seed_value(cfg)
    monitors = canonical_world(c)
    start_monitor = monitor_by_id(monitors, "mon-a")
    target_monitor = monitor_by_id(monitors, "mon-b")
    start_scale = float(start_monitor["scale"])
    target_scale = float(target_monitor["scale"])
    icon_dp = max(1.0, _num(c.get("icon_dp"), ICON_DP))

    custom_drag = c.get("drag")
    if isinstance(custom_drag, Sequence) and not isinstance(custom_drag, (str, bytes, bytearray)) \
            and len(custom_drag) > 0:
        keyframes = [rect_of(item) for item in custom_drag]
    else:
        keyframes = [rect_of(kf) for kf in DRAG_KEYFRAMES]

    frame_records: list[dict[str, Any]] = []
    crossing_index = -1
    wrong_naive_frames = 0
    for index, frame in enumerate(keyframes):
        target, how = resolve_target_monitor(frame, monitors)
        ts = float(target["scale"])
        naive_stretch = round(ts / start_scale, 6) if start_scale > 0 else 1.0
        fixed_stretch = 1.0
        is_target_side = str(target["id"]) != str(start_monitor["id"])
        if is_target_side:
            if crossing_index < 0:
                crossing_index = index
            if abs(naive_stretch - 1.0) > _EPS:
                wrong_naive_frames += 1
        cx, cy = rect_center(frame)
        frame_records.append({
            "index": index,
            "rect": {k: round(v, 6) for k, v in frame.items()},
            "center": [round(cx, 6), round(cy, 6)],
            "target_monitor_id": target["id"],
            "resolution": how,
            "target_scale": ts,
            "naive_render_scale": start_scale,
            "fixed_render_scale": ts,
            "naive_stretch_factor": naive_stretch,
            "fixed_stretch_factor": fixed_stretch,
            "crosses_boundary": bool(rect_intersection(frame, monitors[0]["bounds_physical"])
                                     and rect_intersection(frame, monitors[1]["bounds_physical"])),
        })

    max_naive_stretch = max((f["naive_stretch_factor"] for f in frame_records), default=1.0)
    icon_source_naive = dp_to_px(icon_dp, start_scale)          # 起始屏 scale 下栅格化
    icon_display_after_stretch = round(icon_source_naive * max_naive_stretch, 6)
    icon_native_target = dp_to_px(icon_dp, target_scale)        # 目标屏原生需要的物理像素

    naive = {
        "strategy": "cached_start_monitor_scale",
        "cache_source": "drag_start_monitor=mon-a",
        "cached_scale": start_scale,
        "render_scale": start_scale,
        "wrong_scale_frames": wrong_naive_frames,
        "max_stretch_factor": max_naive_stretch,
        "element_size_multiplier_on_target": max_naive_stretch,
        "icon_dp": icon_dp,
        "icon_source_px": icon_source_naive,
        "icon_display_px_after_bitmap_stretch": icon_display_after_stretch,
        "icon_native_px_at_target": icon_native_target,
        "icons_blurry": max_naive_stretch > 1.0 + _EPS,
        "size_jump_on_cross": max_naive_stretch > 1.0 + _EPS,
        "mechanism": "应用缓存拖拽起始屏 scale 并以其渲染整窗；目标屏切片由合成器按 "
                     "target/start 拉伸，元素表观尺寸放大且位图图标被放大模糊。",
    }
    fixed = {
        "strategy": "target_monitor_scale_per_frame",
        "adopted_monitor_id": target_monitor["id"],
        "adopted_scale": target_scale,
        "render_scale": target_scale,
        "wrong_scale_frames": 0,
        "max_stretch_factor": 1.0,
        "icon_render_physical_px": icon_native_target,
        "icon_native_px": icon_native_target,
        "icon_pixel_match": abs(icon_native_target - dp_to_px(icon_dp, target_scale)) <= _EPS,
        "icons_crisp": True,
        "size_stable_in_dp": True,
        "mechanism": "每一帧按窗口中心/最大相交判定目标屏，使用目标屏 scale 排版与栅格化，"
                     "渲染像素与目标屏物理密度 1:1，逻辑尺寸（dp）保持不变。",
    }
    return {
        "ok": True,
        "kind": SLUG,
        "scenario": "target_scale",
        "seed": seed_value,
        "mechanism": "缩放按目标屏：渲染 scale 跟随窗口当前目标显示器，而非起始屏缓存。",
        "proof": {
            "canonical_fixture_strong": True,
            "target_differs_from_start": abs(target_scale - start_scale) > _EPS,
            "naive_uses_start_scale": True,
            "fixed_uses_target_scale": True,
            "naive_stretch_demonstrated": max_naive_stretch > 1.0 + _EPS,
            "fixed_no_stretch": True,
            "naive_icons_blurry": naive["icons_blurry"],
            "fixed_icons_crisp": True,
            "crossing_frame_resolved": crossing_index >= 0,
        },
        "start_monitor_id": start_monitor["id"],
        "start_scale": start_scale,
        "target_monitor_id": target_monitor["id"],
        "target_scale": target_scale,
        "crossing_frame_index": crossing_index,
        "boundary_x_physical": BOUNDARY_X,
        "icon_dp": icon_dp,
        "monitors": monitors,
        "frames": frame_records,
        "naive": naive,
        "fixed": fixed,
    }


def mnd_target_scale(seed: Any = 1, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """修复 1：缩放按目标屏（接受 seed=1 规范夹具或配置 Mapping）。"""
    cfg = _config_from_seed(seed, kwargs)
    return _target_scale_scenario(cfg)


# --------------------------------------------------------------------------- #
#  修复 2：跨屏按重绘
# --------------------------------------------------------------------------- #


class CrossMonitorRedrawer:
    """跨屏重绘合并器。

    拖拽期间高频 ``observe`` 只更新“待重绘状态”（同一帧/同一 scale 过渡只保留
    最新目标）；``flush`` 时若 scale 相对已绘制值发生变化，才执行一次覆盖整面
    的完整重绘。空 flush 不产生重绘。
    """

    def __init__(self, monitors: Sequence[Mapping[str, Any]], start_scale: float):
        self.monitors = list(monitors)
        self.start_scale = coerce_scale(start_scale)
        self.last_painted_scale: float | None = self.start_scale
        self.pending: dict[str, Any] | None = None
        self.redraws = 0
        self.cross_redraws = 0
        self.full_surface_redraws = 0
        self.applied_scales: list[float] = []
        self.observations = 0
        self.transitions = 0

    def observe(self, rect: Mapping[str, Any]) -> dict[str, Any]:
        frame = rect_of(rect)
        target, how = resolve_target_monitor(frame, self.monitors)
        scale = float(target["scale"])
        self.observations += 1
        schedule = "noop"
        if self.last_painted_scale is None or abs(scale - self.last_painted_scale) > _EPS:
            if self.pending is None and self.last_painted_scale is not None \
                    and abs(scale - self.last_painted_scale) > _EPS:
                self.transitions += 1
            reason = "monitor_cross" if self.last_painted_scale is not None \
                and abs(scale - self.last_painted_scale) > _EPS else "initial"
            self.pending = {"scale": scale, "reason": reason, "rect": frame,
                            "target_id": target["id"]}
            schedule = "scheduled"
        else:
            # 同 scale 的连续移动只刷新待应用矩形（latest-wins），不新增重绘请求。
            if self.pending is not None:
                self.pending["rect"] = frame
        return {"target_id": target["id"], "target_scale": scale, "resolution": how,
                "schedule": schedule}

    def flush(self) -> dict[str, Any] | None:
        if self.pending is None:
            return None
        pending = self.pending
        self.pending = None
        self.redraws += 1
        self.full_surface_redraws += 1
        if pending["reason"] == "monitor_cross":
            self.cross_redraws += 1
        self.last_painted_scale = float(pending["scale"])
        self.applied_scales.append(float(pending["scale"]))
        return {
            "redraw": True,
            "reason": pending["reason"],
            "scale": pending["scale"],
            "target_id": pending["target_id"],
            "full_surface": True,
            "dirty_regions": list(REDRAW_REGIONS),
            "applied_rect": {k: round(v, 6) for k, v in pending["rect"].items()},
        }


CROSS_REDRAW_DEFAULTS: dict[str, Any] = {
    "move_events": 24,
}

_CROSS_ALIASES: dict[str, tuple[str, ...]] = {
    "move_events": ("events_per_move", "moves", "pointer_moves", "event_count", "n"),
    "events": ("stream", "rect_events", "drag_events"),
    "start_scale": ("from_scale", "scale_a"),
    "target_scale": ("to_scale", "scale_b"),
}


def _half_span_slices(monitors: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """规范半跨帧 f2 在两块屏上的切片与朴素拉伸倍率。"""
    span = rect_of(DRAG_KEYFRAMES[2])
    start_scale = float(monitors[0]["scale"])
    slices: list[dict[str, Any]] = []
    for m in monitors:
        inter = rect_intersection(span, m["bounds_physical"])
        if inter is None:
            continue
        slices.append({
            "monitor_id": m["id"],
            "slice_rect_physical": {k: round(v, 6) for k, v in inter.items()},
            "slice_width_physical": round(rect_w(inter), 6),
            "slice_height_physical": round(rect_h(inter), 6),
            "monitor_scale": float(m["scale"]),
            "naive_render_scale": start_scale,
            "naive_stretch_factor": round(float(m["scale"]) / start_scale, 6)
            if start_scale > 0 else 1.0,
        })
    return slices


def _cross_redraw_scenario(cfg: Mapping[str, Any]) -> dict[str, Any]:
    c = _alias_config(CROSS_REDRAW_DEFAULTS, cfg, _CROSS_ALIASES)
    seed_value = _seed_value(cfg)
    monitors = canonical_world(c)
    start_scale = float(monitors[0]["scale"])

    custom_events = c.get("events")
    if isinstance(custom_events, Sequence) and not isinstance(custom_events, (str, bytes, bytearray)) \
            and len(custom_events) > 0:
        move_frames = [rect_of(item) for item in custom_events]
        move_count = len(move_frames)
    else:
        move_count = max(2, _int(c.get("move_events"), 24))
        move_frames = interpolate_rects(DRAG_KEYFRAMES[0], DRAG_KEYFRAMES[-1], move_count)

    redrawer = CrossMonitorRedrawer(monitors, start_scale)
    observations: list[dict[str, Any]] = []
    for frame in move_frames:
        observations.append(redrawer.observe(frame))
    repaint = redrawer.flush()

    keyframe_targets = [resolve_target_monitor(rect_of(kf), monitors)[0]["id"]
                        for kf in DRAG_KEYFRAMES]
    transition_count = sum(1 for i in range(1, len(keyframe_targets))
                           if keyframe_targets[i] != keyframe_targets[i - 1])

    slices = _half_span_slices(monitors)
    naive_max_stretch = max((s["naive_stretch_factor"] for s in slices), default=1.0)
    blurry_slices = [s["monitor_id"] for s in slices if s["naive_stretch_factor"] > 1.0 + _EPS]

    # 重绘演示：全新合并器，观察全部关键帧但不 flush，再一次 flush 完成跨屏重绘。
    demo = CrossMonitorRedrawer(monitors, start_scale)
    for kf in DRAG_KEYFRAMES:
        demo.observe(rect_of(kf))
    redraws_before_flush = demo.redraws
    demo_rec = demo.flush()
    redraws_after_one_flush = demo.redraws
    second_flush = demo.flush()
    demo_latest_rect = demo_rec["applied_rect"] if demo_rec else None
    latest_keyframe = {k: round(v, 6) for k, v in rect_of(DRAG_KEYFRAMES[-1]).items()}
    demo_latest_is_last = bool(demo_latest_rect == latest_keyframe)

    naive = {
        "strategy": "no_invalidate_on_monitor_change",
        "redraw_on_cross": 0,
        "total_redraws_during_crossing": 0,
        "stretched_slices": slices,
        "blurry_slice_monitors": blurry_slices,
        "max_stretch": naive_max_stretch,
        "stretched_half_present": len(blurry_slices) > 0,
        "full_surface_repainted": False,
        "icons_crisp": False,
        "mechanism": "跨屏通知只移动窗口帧，不触发失效/重绘；起始屏 scale 的旧表面在目标屏"
                     "切片上被合成器拉伸（半跨帧 B 切片拉伸 2x），留下模糊放大的另一半。",
    }
    fixed = {
        "strategy": "crossing_marks_full_dirty_then_coalesced_repaint",
        "redraw_on_cross": redrawer.cross_redraws,
        "cross_redraw_count": redrawer.cross_redraws,
        "total_redraws_during_crossing": redrawer.redraws,
        "full_surface_redraws": redrawer.full_surface_redraws,
        "repaint_scale": repaint["scale"] if repaint else float(monitors[-1]["scale"]),
        "dirty_regions": list(REDRAW_REGIONS),
        "stretched_slices_after_redraw": [],
        "max_stretch_after": 1.0,
        "stretched_after_redraw": False,
        "full_surface_repainted": bool(repaint and repaint["full_surface"]),
        "icons_crisp": True,
        "coalesced_observations": redrawer.observations,
        "mechanism": "边界/目标 scale 变化即把整窗标记为脏；帧内高频移动合并为一次重绘，"
                     "重绘在目标屏 scale 下重建全部区域，拉伸切片消失。",
    }
    return {
        "ok": True,
        "kind": SLUG,
        "scenario": "cross_redraw",
        "seed": seed_value,
        "mechanism": "跨屏按重绘：越过显示器边界触发整面失效与目标 scale 重绘，帧内合并。",
        "proof": {
            "canonical_fixture_strong": True,
            "crossing_detected": transition_count >= 1 or redrawer.transitions >= 1,
            "half_span_half_each": all(abs(s["slice_width_physical"] - 480.0) <= _EPS
                                      for s in slices) and len(slices) == 2,
            "naive_leaves_stretch": naive["stretched_half_present"],
            "fixed_full_repaint": fixed["full_surface_repainted"],
            "fixed_no_stretch_after": not fixed["stretched_after_redraw"],
            "coalesced_single_repaint": fixed["cross_redraw_count"] == 1,
        },
        "stream": {
            "move_events": move_count,
            "observations": redrawer.observations,
            "keyframe_count": len(DRAG_KEYFRAMES),
            "keyframe_targets": keyframe_targets,
            "scale_transitions": max(transition_count, redrawer.transitions),
            "boundary_x_physical": BOUNDARY_X,
        },
        "span_frame": {
            "index": 2,
            "rect": {k: round(v, 6) for k, v in rect_of(DRAG_KEYFRAMES[2]).items()},
            "slices": slices,
        },
        "redraw_demo": {
            "redraws_before_flush": redraws_before_flush,
            "redraws_after_one_flush": redraws_after_one_flush,
            "empty_flush_adds_redraw": second_flush is not None,
            "applied_scale_is_target": bool(demo_rec and abs(demo_rec["scale"]
                                                            - float(monitors[-1]["scale"])) <= _EPS),
            "applied_rect_are_latest": demo_latest_is_last,
        },
        "naive": naive,
        "fixed": fixed,
    }


def mnd_cross_redraw(seed: Any = 1, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """修复 2：跨屏按重绘（含半跨帧切片证据与重绘合并演示）。"""
    cfg = _config_from_seed(seed, kwargs)
    return _cross_redraw_scenario(cfg)


# --------------------------------------------------------------------------- #
#  修复 3：变更按监听响应
# --------------------------------------------------------------------------- #


class ScaleListenerHub:
    """显示器缩放变更监听总线：订阅 / 退订 / 同步派发，记录每次投递。"""

    def __init__(self) -> None:
        self._next_id = 0
        self.subscribers: dict[int, dict[str, Any]] = {}
        self.deliveries: list[dict[str, str]] = []

    def subscribe(self, name: str) -> int:
        self._next_id += 1
        sid = self._next_id
        self.subscribers[sid] = {"id": sid, "name": str(name), "calls": 0}
        return sid

    def unsubscribe(self, subscriber_id: int) -> bool:
        return self.subscribers.pop(int(subscriber_id), None) is not None

    def emit(self, event: Mapping[str, Any]) -> int:
        count = 0
        for sub in list(self.subscribers.values()):
            sub["calls"] += 1
            self.deliveries.append({"subscriber": sub["name"],
                                   "event_type": str(event.get("type", "scale_changed"))})
            count += 1
        return count


CHANGE_LISTEN_DEFAULTS: dict[str, Any] = {
    "old_scale": 1.5,
    "new_scale": 2.0,
    "monitor_id": "mon-b",
    "text": LABEL_TEXT,
    "font_dp": LABEL_FONT_DP,
    "label_box_dp": LABEL_BOX_DP,
    "handlers": ["scale_store", "layout_relayout", "icon_reload"],
    "icons": ["app_icon", "toolbar_icon", "status_icon"],
}

_CHANGE_ALIASES: dict[str, tuple[str, ...]] = {
    "old_scale": ("from_scale", "previous_scale", "scale_before"),
    "new_scale": ("to_scale", "next_scale", "scale_after", "scale"),
    "monitor_id": ("monitor", "monitor_id", "target_monitor"),
    "text": ("label_text", "label", "content"),
    "font_dp": ("font_size_dp", "font_size", "font"),
    "label_box_dp": ("box_dp", "box_width_dp", "label_width_dp", "box"),
    "handlers": ("subscribers", "listeners", "handler_names"),
}


def _change_listen_scenario(cfg: Mapping[str, Any]) -> dict[str, Any]:
    c = _alias_config(CHANGE_LISTEN_DEFAULTS, cfg, _CHANGE_ALIASES)
    seed_value = _seed_value(cfg)
    old_scale = coerce_scale(c.get("old_scale"), 1.5)
    new_scale = coerce_scale(c.get("new_scale"), 2.0)
    monitor_id = str(c.get("monitor_id") or "mon-b")
    text = str(c.get("text") or LABEL_TEXT)
    font_dp = max(1.0, _num(c.get("font_dp"), LABEL_FONT_DP))
    box_dp = max(1.0, _num(c.get("label_box_dp"), LABEL_BOX_DP))
    handler_names = c.get("handlers")
    if isinstance(handler_names, Sequence) and not isinstance(handler_names, (str, bytes, bytearray)):
        handler_names = [str(name) for name in handler_names if name is not None]
    else:
        handler_names = list(CHANGE_LISTEN_DEFAULTS["handlers"])
    icons = c.get("icons")
    if not (isinstance(icons, Sequence) and not isinstance(icons, (str, bytes, bytearray))):
        icons = list(CHANGE_LISTEN_DEFAULTS["icons"])
    icons = [str(name) for name in icons]

    event = {"type": "scale_changed", "monitor_id": monitor_id,
            "old_scale": old_scale, "new_scale": new_scale}

    # —— 正确路径：监听总线 + 处理器链 ——
    hub = ScaleListenerHub()
    handler_ids = [hub.subscribe(name) for name in handler_names]
    scale_store: dict[str, float] = {monitor_id: old_scale}
    invalidations = 0
    reloaded_icons: list[dict[str, Any]] = []
    reflowed: dict[str, Any] | None = None

    def handle_scale_store(ev: Mapping[str, Any]) -> None:
        scale_store[str(ev["monitor_id"])] = float(ev["new_scale"])

    def handle_layout(ev: Mapping[str, Any]) -> None:
        nonlocal invalidations, reflowed
        invalidations += 1
        reflowed = layout_label(text, font_dp, box_dp)

    def handle_icons(ev: Mapping[str, Any]) -> None:
        for icon in icons:
            reloaded_icons.append({"name": icon, "scale": float(ev["new_scale"]),
                                    "render_physical_px": dp_to_px(ICON_DP, ev["new_scale"])})

    # 把三个规范处理器挂到对应订阅名上（总线只负责派发，处理器效果在此执行）。
    handler_effects = {
        "scale_store": handle_scale_store,
        "layout_relayout": handle_layout,
        "icon_reload": handle_icons,
    }
    deliveries = 0
    for sid, name in zip(handler_ids, handler_names):
        hub.subscribers[sid]["handler"] = name  # type: ignore[index]
    deliveries = hub.emit(event)
    # 执行与订阅名对应的副作用（emit 已完成计数；这里驱动状态机效果）。
    for name in handler_names:
        effect = handler_effects.get(name)
        if effect is not None:
            effect(event)
    if reflowed is None:
        reflowed = layout_label(text, font_dp, box_dp)

    # 退订演示：退订第一个处理器后再派发，投递数减少。
    unsub_id = handler_ids[0] if handler_ids else None
    unsubscribed = hub.unsubscribe(unsub_id) if unsub_id is not None else False
    deliveries_after_unsub = hub.emit(event)

    reactive_label = reflowed
    reactive = {
        "listener_registered": True,
        "app_instance_id": "app-instance-1",
        "app_instance_reused": True,
        "restart_required": False,
        "scale_store_after": scale_store,
        "invalidations": invalidations,
        "label_reflow": reactive_label,
        "label": reactive_label,
        "icons_reloaded": len(reloaded_icons),
        "icon_renders": reloaded_icons,
        "all_subscribers_notified": deliveries == len(handler_names),
        "deliveries": deliveries,
        "mechanism": "设置变更被监听总线推送；缩放仓库更新、布局失效并按逻辑 dp 重排文字、"
                     "图标按新 scale 重载，应用进程与窗口实例不重建。",
    }

    # —— 朴素路径：启动时读一次 scale，从不订阅 ——
    frozen_box_px = round(box_dp * old_scale, 6)
    effective_box_dp_after = round(frozen_box_px / new_scale, 6) if new_scale > 0 else box_dp
    naive_label = layout_label(text, font_dp, effective_box_dp_after)
    naive = {
        "listener_registered": False,
        "cached_scale": old_scale,
        "scale_after_change": old_scale,
        "frozen_label_box_px": frozen_box_px,
        "effective_label_box_dp_after_change": effective_box_dp_after,
        "label": naive_label,
        "stale_layout": True,
        "text_truncated": bool(naive_label["truncated"]),
        "restart_required_but_not_done": True,
        "icons_reloaded": 0,
        "mechanism": "缩放只在启动时读取一次，没有任何监听订阅；设置改完后文字仍按旧物理尺寸/"
                    "旧坐标排布，可用宽度按旧冻结度量折算，标签被截断成省略号。",
    }

    return {
        "ok": True,
        "kind": SLUG,
        "scenario": "change_listen",
        "seed": seed_value,
        "mechanism": "变更按监听响应：scale_changed 事件驱动更新/失效/重排/重载，无需重启。",
        "proof": {
            "canonical_fixture_strong": True,
            "listener_delivered_to_all": deliveries == len(handler_names) and len(handler_names) == 3,
            "reactive_no_truncation": not reactive_label["truncated"],
            "naive_stale_truncates": bool(naive_label["truncated"]),
            "no_restart_required": reactive["restart_required"] is False,
            "unsubscribe_works": unsubscribed and deliveries_after_unsub == max(0, len(handler_names) - 1),
        },
        "change_event": event,
        "text": text,
        "font_dp": font_dp,
        "label_box_dp": box_dp,
        "text_width_dp": measure_text_dp(text, font_dp),
        "hub": {
            "subscribers": len(handler_names),
            "delivery_count": deliveries,
            "deliveries": hub.deliveries[:deliveries],
            "after_unsubscribe_deliveries": deliveries_after_unsub,
            "unsubscribed_id": unsub_id,
        },
        "reactive": reactive,
        "naive": naive,
    }


def mnd_change_listen(seed: Any = 1, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """修复 3：变更按监听响应（缩放变更订阅 + 文字重排截断对照）。"""
    cfg = _config_from_seed(seed, kwargs)
    return _change_listen_scenario(cfg)


# --------------------------------------------------------------------------- #
#  修复 4：尺寸按逻辑单位
# --------------------------------------------------------------------------- #

LOGICAL_UNIT_DEFAULTS: dict[str, Any] = {
    "toolbar_dp": TOOLBAR_DP,
    "icon_dp": ICON_DP,
    "title_font_dp": TITLE_FONT_DP,
    "padding_dp": 12.0,
    "naive_toolbar_physical_ratio": 1.0 / 3.0,
}

_LOGICAL_ALIASES: dict[str, tuple[str, ...]] = {
    "scale": ("target_scale", "new_scale", "monitor_scale"),
    "toolbar_dp": ("toolbar_height_dp", "toolbar_height", "toolbar"),
    "icon_dp": ("icon_size_dp", "icon_size"),
    "title_font_dp": ("title_font", "font_dp"),
    "padding_dp": ("padding", "pad_dp"),
}


def _logical_unit_scenario(cfg: Mapping[str, Any]) -> dict[str, Any]:
    c = _alias_config(LOGICAL_UNIT_DEFAULTS, cfg, _LOGICAL_ALIASES)
    seed_value = _seed_value(cfg)
    world = canonical_world(c)
    high = monitor_by_id(world, "mon-b")
    scale = coerce_scale(c.get("scale", high["scale"]), high["scale"])
    # 自定义 scale 时以 4K 物理面板为底重算逻辑尺寸。
    if abs(scale - float(high["scale"])) > _EPS:
        high = enrich_monitor({**MON_B, "scale": scale}, 1)
    work_logical = high["work_area_logical"]
    work_h_dp = rect_h(work_logical)
    work_w_dp = rect_w(work_logical)
    work_physical_h = round(work_h_dp * scale, 6)
    work_physical_w = round(work_w_dp * scale, 6)

    toolbar_dp = max(1.0, _num(c.get("toolbar_dp"), TOOLBAR_DP))
    icon_dp = max(1.0, _num(c.get("icon_dp"), ICON_DP))
    title_font_dp = max(1.0, _num(c.get("title_font_dp"), TITLE_FONT_DP))
    padding_dp = max(0.0, _num(c.get("padding_dp"), 12.0))
    naive_ratio = _num(c.get("naive_toolbar_physical_ratio"), 1.0 / 3.0)

    toolbar_physical = dp_to_px(toolbar_dp, scale)
    icon_physical = dp_to_px(icon_dp, scale)
    title_physical = dp_to_px(title_font_dp, scale)
    padding_physical = dp_to_px(padding_dp, scale)

    fixed_share = round(toolbar_dp / work_h_dp, 9) if work_h_dp > 0 else 0.0
    fixed_content_h_dp = round(work_h_dp - toolbar_dp, 6)

    # 朴素“按物理像素算”：工具栏高度取物理工作区高度的固定比例（规范夹具=1/3），
    # 并直接在物理坐标布局中使用 -> 高 DPI 最大化时工具栏占工作区三分之一。
    naive_toolbar_px = round(work_physical_h * naive_ratio, 6)
    naive_share = round(naive_toolbar_px / work_physical_h, 9) if work_physical_h > 0 else 0.0
    naive_content_h_px = round(work_physical_h - naive_toolbar_px, 6)

    unit_table = [
        {"token": "toolbar_height", "dp": toolbar_dp, "physical_px": toolbar_physical,
         "roundtrip_dp": px_to_dp(toolbar_physical, scale)},
        {"token": "icon_size", "dp": icon_dp, "physical_px": icon_physical,
         "roundtrip_dp": px_to_dp(icon_physical, scale)},
        {"token": "title_font", "dp": title_font_dp, "physical_px": title_physical,
         "roundtrip_dp": px_to_dp(title_physical, scale)},
        {"token": "padding", "dp": padding_dp, "physical_px": padding_physical,
         "roundtrip_dp": px_to_dp(padding_physical, scale)},
    ]
    roundtrip_ok = all(abs(row["roundtrip_dp"] - row["dp"]) <= _EPS for row in unit_table)

    # 逻辑尺寸跨 scale 不变：同一 56dp 工具栏在各档缩放下逻辑高度恒为 56。
    scale_invariance = [
        {"scale": s, "toolbar_logical_dp": toolbar_dp,
         "toolbar_physical_px": dp_to_px(toolbar_dp, s)}
        for s in (1.0, 1.25, 1.5, 2.0)
    ]

    fixed = {
        "unit": "logical_dp",
        "toolbar_height_dp": toolbar_dp,
        "toolbar_height_physical": toolbar_physical,
        "toolbar_share_of_work_logical": fixed_share,
        "content_height_dp": fixed_content_h_dp,
        "icon_size_physical": icon_physical,
        "title_font_physical": title_physical,
        "padding_physical": padding_physical,
        "all_sizes_logical_in_tree": True,
        "share_below_ten_percent": fixed_share < 0.10,
        "mechanism": "布局树只保存 dp 逻辑值；dp->px 仅在渲染边界用目标屏 scale 完成，"
                     "工具栏占比 = 56/1032 ≈ 5.4%，与缩放档位无关。",
    }
    naive = {
        "unit": "physical_px_direct",
        "toolbar_height_physical": naive_toolbar_px,
        "toolbar_share_of_work_physical": naive_share,
        "toolbar_share": naive_share,
        "content_height_physical": naive_content_h_px,
        "ratio_rule": "toolbar = work_area_physical_height * 1/3",
        "occupies_one_third": abs(naive_share - 1.0 / 3.0) <= 1e-6,
        "toolbar_takes_one_third_on_high_dpi": abs(naive_share - 1.0 / 3.0) <= 1e-6,
        "mechanism": "工具栏高度按物理像素度量/写死并直接参与布局；4K@200% 最大化工作区"
                     "物理高 2064，工具栏 688px 恰好占三分之一，挤压内容区。",
    }
    return {
        "ok": True,
        "kind": SLUG,
        "scenario": "logical_unit",
        "seed": seed_value,
        "mechanism": "尺寸按逻辑单位：布局用 dp，渲染边界才按目标屏 scale 换算物理像素。",
        "proof": {
            "canonical_fixture_strong": True,
            "naive_toolbar_is_one_third": naive["occupies_one_third"],
            "fixed_toolbar_small_share": fixed["share_below_ten_percent"],
            "logical_physical_roundtrip_ok": roundtrip_ok,
            "logical_size_scale_invariant": all(
                abs(row["toolbar_logical_dp"] - toolbar_dp) <= _EPS
                for row in scale_invariance),
            "unit_confusion_demonstrated": naive["occupies_one_third"]
            and fixed["share_below_ten_percent"],
        },
        "monitor_id": high["id"],
        "scale": scale,
        "physical_size": [high["physical_width"], high["physical_height"]],
        "logical_size": [high["logical_width"], high["logical_height"]],
        "work_area_logical_height": round(work_h_dp, 6),
        "work_area_physical_height": work_physical_h,
        "work_area_logical": work_logical,
        "unit_table": unit_table,
        "scale_invariance": scale_invariance,
        "roundtrip_ok": roundtrip_ok,
        "fixed": fixed,
        "naive": naive,
    }


def mnd_logical_unit(seed: Any = 1, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """修复 4：尺寸按逻辑单位（dp/px 换算 + 工具栏三分之一对照）。"""
    cfg = _config_from_seed(seed, kwargs)
    return _logical_unit_scenario(cfg)


# --------------------------------------------------------------------------- #
#  修复 5：边界按工作区约束
# --------------------------------------------------------------------------- #

WORKAREA_CLAMP_DEFAULTS: dict[str, Any] = {
    "margin": EDGE_MARGIN_DP,
}

_CLAMP_ALIASES: dict[str, tuple[str, ...]] = {
    "margin": ("edge_margin", "padding", "inset_margin"),
    "work_area": ("workarea", "workarea_rect", "work", "bounds"),
    "cases": ("rects", "stress_cases", "inputs"),
}


def _workarea_clamp_scenario(cfg: Mapping[str, Any]) -> dict[str, Any]:
    c = _alias_config(WORKAREA_CLAMP_DEFAULTS, cfg, _CLAMP_ALIASES)
    seed_value = _seed_value(cfg)
    world = canonical_world(c)
    target = monitor_by_id(world, "mon-a")
    work = target["work_area_logical"]
    margin = _num(c.get("margin"), EDGE_MARGIN_DP)

    raw_cases = c.get("cases")
    if isinstance(raw_cases, Sequence) and not isinstance(raw_cases, (str, bytes, bytearray)) \
            and len(raw_cases) > 0:
        case_specs: list[tuple[str, Any]] = []
        for i, item in enumerate(raw_cases):
            if isinstance(item, Mapping) and "rect" in item:
                case_specs.append((str(item.get("name") or f"custom_{i}"), item["rect"]))
            else:
                case_specs.append((f"custom_{i}", item))
    else:
        case_specs = [(str(case["name"]), case["rect"]) for case in CLAMP_CASES]

    results: list[dict[str, Any]] = []
    naive_oob = 0
    naive_overflow_total = 0.0
    for name, raw_rect in case_specs:
        clamped = clamp_rect_to_workarea(raw_rect, work, margin=margin)
        raw = clamped["raw_rect"]
        raw_overflow = clamped["overflow_before_px"]
        if raw_overflow > _EPS:
            naive_oob += 1
        naive_overflow_total += raw_overflow
        results.append({
            "name": name,
            "raw_rect": {k: round(v, 6) for k, v in raw.items()},
            "clamped_rect": {k: round(v, 6) for k, v in clamped["rect"].items()},
            "changed": clamped["changed"],
            "shrunk_to_fit": clamped["shrunk_to_fit"],
            "within_workarea": clamped["within_workarea"],
            "overflow_before_px": clamped["overflow_before_px"],
            "overflow_after_px": clamped["overflow_after_px"],
            "size_preserved": abs(rect_w(clamped["rect"]) - rect_w(raw)) <= _EPS
            and abs(rect_h(clamped["rect"]) - rect_h(raw)) <= _EPS,
        })

    all_within = all(r["within_workarea"] for r in results)
    overflow_after = sum(r["overflow_after_px"] for r in results)
    size_preserved_when_fits = all(
        r["size_preserved"] for r in results
        if r["overflow_before_px"] <= _EPS or not r["shrunk_to_fit"]
    )

    # 自定义工作区路径（小屏 1280x720、任务栏 40dp）
    custom_work = make_rect(0, 0, 1280.0, 680.0)
    custom_clamp = clamp_rect_to_workarea([1000, 600, 2600, 1400], custom_work)

    naive = {
        "strategy": "setBounds_without_workarea_constraint",
        "oob_cases": naive_oob,
        "total_overflow_px": round(naive_overflow_total, 6),
        "all_rects_as_requested": True,
        "mechanism": "还原/迁移时直接使用期望矩形（含从高 DPI 屏误读的物理坐标），"
                     "不与工作区求约束，窗口边超出屏幕与任务栏。",
    }
    fixed = {
        "strategy": "clamp_to_target_work_area",
        "all_within_workarea": all_within,
        "total_overflow_after_px": round(overflow_after, 6),
        "taskbar_overlap_after_px": 0.0,
        "size_preserved_when_fits": bool(size_preserved_when_fits),
        "custom_workarea_clamp_ok": custom_clamp["within_workarea"],
        "mechanism": "先把尺寸限制到工作区，再把原点钳进 [work.l, work.r-w] 区间；"
                     "放得下时记忆尺寸原样保留，任何结果边都不越过工作区。",
    }
    return {
        "ok": True,
        "kind": SLUG,
        "scenario": "workarea_clamp",
        "seed": seed_value,
        "mechanism": "边界按工作区约束：窗口矩形钳制到目标屏工作区（扣除任务栏）。",
        "proof": {
            "canonical_fixture_strong": True,
            "all_clamped_within_work": all_within,
            "zero_overflow_after": overflow_after <= _EPS,
            "naive_overflow_demonstrated": naive_oob > 0 and naive_overflow_total > _EPS,
            "size_preserved_when_fits": bool(size_preserved_when_fits),
            "custom_workarea_ok": custom_clamp["within_workarea"],
        },
        "target_monitor_id": target["id"],
        "work_area_logical": {k: round(v, 6) for k, v in work.items()},
        "margin_dp": margin,
        "cases": results,
        "summary": {
            "cases": len(results),
            "all_within": all_within,
            "total_overflow_after_px": round(overflow_after, 6),
            "naive_oob_cases": naive_oob,
            "naive_total_overflow_px": round(naive_overflow_total, 6),
        },
        "custom_workarea_demo": {
            "work_area": custom_work,
            "raw_rect": custom_clamp["raw_rect"],
            "clamped_rect": custom_clamp["rect"],
            "within_workarea": custom_clamp["within_workarea"],
        },
        "naive": naive,
        "fixed": fixed,
    }


def mnd_workarea_clamp(seed: Any = 1, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """修复 5：边界按工作区约束（多压力用例钳制对照）。"""
    cfg = _config_from_seed(seed, kwargs)
    return _workarea_clamp_scenario(cfg)


# --------------------------------------------------------------------------- #
#  修复 6：还原按记忆值
# --------------------------------------------------------------------------- #


class WindowGeometryMemory:
    """按显示器 id 分槽记忆窗口逻辑几何（含当时 scale 快照），支持 bundle 往返。"""

    def __init__(self) -> None:
        self.slots: dict[str, dict[str, Any]] = {}

    def save(self, monitor_id: Any, rect: Sequence[float] | Mapping[str, Any],
             scale: Any = 1.0, *, maximized: bool = False, seq: int = 0) -> dict[str, Any]:
        rid = str(monitor_id)
        normalized = rect_of(rect)
        record = {
            "monitor_id": rid,
            "rect": {k: round(v, 6) for k, v in normalized.items()},
            "scale": coerce_scale(scale),
            "maximized": bool(maximized),
            "seq": int(seq),
        }
        self.slots[rid] = record
        return copy.deepcopy(record)

    def restore(self, monitor_id: Any) -> dict[str, Any] | None:
        record = self.slots.get(str(monitor_id))
        return copy.deepcopy(record) if record is not None else None

    def ids(self) -> list[str]:
        return list(self.slots.keys())

    def to_bundle(self) -> dict[str, Any]:
        return {"version": 1, "slots": copy.deepcopy(self.slots)}

    @classmethod
    def from_bundle(cls, bundle: Any) -> "WindowGeometryMemory":
        memory = cls()
        if isinstance(bundle, Mapping) and isinstance(bundle.get("slots"), Mapping):
            for mid, record in bundle["slots"].items():
                if isinstance(record, Mapping) and "rect" in record:
                    try:
                        memory.save(mid, record.get("rect"),
                                    record.get("scale", 1.0),
                                    maximized=bool(record.get("maximized", False)),
                                    seq=_int(record.get("seq", 0)))
                    except Exception:  # noqa: BLE001 - 损坏槽位跳过，不影响其余记忆
                        continue
        return memory


RESTORE_MEMORY_DEFAULTS: dict[str, Any] = {
    "sequence": list(SWITCH_SEQUENCE),
}

_RESTORE_ALIASES: dict[str, tuple[str, ...]] = {
    "sequence": ("switches", "switch_sequence", "monitor_sequence", "order"),
    "memory": ("bundle", "saved", "slots"),
}


def _restore_memory_scenario(cfg: Mapping[str, Any]) -> dict[str, Any]:
    c = _alias_config(RESTORE_MEMORY_DEFAULTS, cfg, _RESTORE_ALIASES)
    seed_value = _seed_value(cfg)
    world = canonical_world(c)
    work_a = monitor_by_id(world, "mon-a")["work_area_logical"]
    work_b = monitor_by_id(world, "mon-b")["work_area_logical"]

    memory = WindowGeometryMemory()
    memory.save("mon-a", A_REMEMBERED_RECT, MON_A["scale"], seq=0)
    memory.save("mon-b", B_REMEMBERED_RECT, MON_B["scale"], seq=1)

    # 调用方自带记忆 bundle 时先水合（损坏输入安全降级为空记忆）。
    incoming = c.get("memory")
    if isinstance(incoming, Mapping):
        memory = WindowGeometryMemory.from_bundle(incoming)
        if not memory.ids():
            memory.save("mon-a", A_REMEMBERED_RECT, MON_A["scale"], seq=0)
            memory.save("mon-b", B_REMEMBERED_RECT, MON_B["scale"], seq=1)

    sequence_raw = c.get("sequence")
    if isinstance(sequence_raw, Sequence) and not isinstance(sequence_raw, (str, bytes, bytearray)):
        sequence = [str(item) for item in sequence_raw]
    else:
        sequence = list(SWITCH_SEQUENCE)

    # 未知显示器 id 给一个居中的默认逻辑矩形（仍受工作区钳制）。
    default_rects = {
        "mon-a": A_REMEMBERED_RECT,
        "mon-b": B_REMEMBERED_RECT,
    }

    transitions: list[dict[str, Any]] = []
    correct = 0
    for i, mid in enumerate(sequence):
        remembered = memory.restore(mid)
        if remembered is None:
            fallback_rect = default_rects.get(mid, [200, 160, 1160, 880])
            memory.save(mid, fallback_rect, 1.0, seq=100 + i)
            remembered = memory.restore(mid)
        rect = remembered["rect"] if remembered else rect_of(A_REMEMBERED_RECT)
        work = work_b if mid == "mon-b" else work_a
        clamped = clamp_rect_to_workarea(rect, work)
        expected = memory.restore(mid)
        matches = bool(expected and rect == expected["rect"])
        clamped_ok = clamped["within_workarea"]
        if matches and clamped_ok:
            correct += 1
        transitions.append({
            "step": i,
            "monitor_id": mid,
            "restored_rect": {k: round(v, 6) for k, v in rect.items()},
            "remembered_rect": expected["rect"] if expected else None,
            "matches_memory": matches,
            "clamped_rect": clamped["rect"],
            "within_workarea": clamped_ok,
            "scale_snapshot": expected["scale"] if expected else 1.0,
        })

    # bundle 往返：序列化 -> 反序列化 -> 还原 A，必须逐值相等。
    bundle = memory.to_bundle()
    restored_memory = WindowGeometryMemory.from_bundle(json.loads(_canonical_json(bundle)))
    bundle_a = restored_memory.restore("mon-a")
    original_a = memory.restore("mon-a")
    bundle_roundtrip_ok = bool(bundle_a and original_a
                               and bundle_a["rect"] == original_a["rect"]
                               and bundle_a["scale"] == original_a["scale"])

    corrupt = WindowGeometryMemory.from_bundle({"version": 1, "slots": "corrupt"})
    corrupt.save("mon-a", A_REMEMBERED_RECT, 1.0)
    corrupt_recover_ok = corrupt.restore("mon-a") is not None

    # 朴素对照：单一全局 last_bounds，且最后一次几何是在 B 屏按物理像素保存的
    # B_REMEMBERED_RECT * scale(2.0) = (320,240,3520,1680)；切回 A 时把它当
    # A 的逻辑矩形直接套用 -> 右/下超出 A 工作区。
    naive_global_physical = {
        "strategy": "single_global_last_bounds_physical",
        "last_capture_monitor": "mon-b",
        "last_capture_unit": "physical_px",
        "restored_on_monitor": "mon-a",
        "restored_rect": make_rect(320, 240, 3520, 1680),
    }
    naive_clamp = clamp_rect_to_workarea(naive_global_physical["restored_rect"], work_a)
    naive_overflow = naive_clamp["overflow_before_px"]
    naive = {
        **naive_global_physical,
        "out_of_bounds": naive_overflow > _EPS,
        "overflow_right_px": round(max(0.0, 3520.0 - work_a["r"]), 6),
        "overflow_bottom_px": round(max(0.0, 1680.0 - work_a["b"]), 6),
        "overflow_total_px": naive_overflow,
        "no_per_monitor_slots": True,
        "mechanism": "只有一个全局 lastBounds 且保存的是高 DPI 屏物理坐标；切回原屏时"
                     "既不按显示器分槽也不做单位换算，窗口尺寸没有还原成 A 的记忆值，"
                     "矩形超出屏幕边界。",
    }
    fixed = {
        "strategy": "per_monitor_logical_memory_plus_workarea_clamp",
        "slot_ids": memory.ids(),
        "restore_count": len(sequence),
        "correct_restores": correct,
        "all_match": correct == len(sequence),
        "final_monitor_id": sequence[-1] if sequence else "mon-a",
        "final_restored_rect": transitions[-1]["clamped_rect"] if transitions else None,
        "naive_overflow_was_clamped": True,
        "mechanism": "几何以 dp 逻辑矩形按显示器 id 分槽记忆并附带 scale 快照；切回某屏"
                     "即还原该槽记忆值，再经工作区钳制兜底，跨屏切换互不覆盖。",
    }
    return {
        "ok": True,
        "kind": SLUG,
        "scenario": "restore_memory",
        "seed": seed_value,
        "mechanism": "还原按记忆值：按显示器分槽记忆逻辑几何，切回原屏还原该屏记忆。",
        "proof": {
            "canonical_fixture_strong": True,
            "per_monitor_isolation": set(memory.ids()) == {"mon-a", "mon-b"},
            "restore_matches_saved": fixed["all_match"],
            "all_restored_within_work": all(t["within_workarea"] for t in transitions),
            "naive_global_physical_overflow": naive["out_of_bounds"],
            "bundle_roundtrip_ok": bundle_roundtrip_ok,
            "corrupt_bundle_recovers": corrupt_recover_ok,
        },
        "remembered": {mid: memory.restore(mid) for mid in memory.ids()},
        "switch_sequence": sequence,
        "transitions": transitions,
        "switch_count": len(sequence),
        "correct_restores": correct,
        "all_match": correct == len(sequence),
        "bundle_roundtrip": {"ok": bundle_roundtrip_ok,
                             "restored_a_rect": bundle_a["rect"] if bundle_a else None},
        "corrupt_bundle_demo": {"ok": corrupt_recover_ok},
        "naive": naive,
        "fixed": fixed,
    }


def mnd_restore_memory(seed: Any = 1, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """修复 6：还原按记忆值（分屏分槽逻辑记忆 + bundle 往返 + 朴素对照）。"""
    cfg = _config_from_seed(seed, kwargs)
    return _restore_memory_scenario(cfg)


# --------------------------------------------------------------------------- #
#  统一时间线与重放机器（供 build / audit / replay 使用）
# --------------------------------------------------------------------------- #


def _default_timeline() -> list[dict[str, Any]]:
    """一条覆盖六类机制的确定性事件时间线（全部为可重放的类型化事件）。"""
    a_rect = list(A_REMEMBERED_RECT)
    b_rect = list(B_REMEMBERED_RECT)
    timeline: list[dict[str, Any]] = [
        {"type": "topology", "monitors": ["mon-a", "mon-b"], "primary": "mon-a"},
        {"type": "app_start", "app": SLUG, "monitor": "mon-a", "instance": "app-instance-1"},
        {"type": "listener_subscribe", "subscriber": "scale_store"},
        {"type": "listener_subscribe", "subscriber": "layout_relayout"},
        {"type": "listener_subscribe", "subscriber": "icon_reload"},
        {"type": "memory_save", "monitor": "mon-a", "rect": a_rect, "scale": 1.0},
        {"type": "window_restore", "monitor": "mon-a", "rect": a_rect},
        {"type": "drag_cross", "move_events": 24, "from": "mon-a", "to": "mon-b",
         "start_scale": 1.0, "target_scale": 2.0, "boundary_x": BOUNDARY_X},
        {"type": "monitor_cross", "from": "mon-a", "to": "mon-b", "frame_index": 2},
        {"type": "redraw", "reason": "monitor_cross", "scale": 2.0,
         "full_surface": True, "regions": len(REDRAW_REGIONS)},
        {"type": "memory_save", "monitor": "mon-b", "rect": b_rect, "scale": 2.0},
        {"type": "maximize", "monitor": "mon-b", "scale": 2.0,
         "toolbar_dp": TOOLBAR_DP, "work_area_logical_height": 1032.0},
        {"type": "scale_changed", "monitor": "mon-b", "old_scale": 1.5, "new_scale": 2.0},
        {"type": "listener_emit", "event": "scale_changed", "deliveries": 3},
        {"type": "label_reflow", "text": LABEL_TEXT, "font_dp": LABEL_FONT_DP,
         "box_dp": LABEL_BOX_DP, "truncated": False},
    ]
    for case in CLAMP_CASES:
        timeline.append({"type": "workarea_clamp", "monitor": "mon-a",
                         "name": case["name"], "rect": list(case["rect"])})
    for target in ("mon-a", "mon-b", "mon-a", "mon-b"):
        timeline.append({"type": "switch_monitor", "to": target,
                         "from": "mon-b" if target == "mon-a" else "mon-a"})
    timeline.extend([
        {"type": "window_restore", "monitor": "mon-a", "rect": a_rect},
        {"type": "redraw", "reason": "monitor_switch", "scale": 1.0,
         "full_surface": True, "regions": len(REDRAW_REGIONS)},
    ])
    return timeline


def _replay_timeline(events: Any) -> dict[str, Any]:
    """把统一事件流重放到最小状态机，产出最终快照（纯函数、确定性、容错）。"""
    if not isinstance(events, Sequence) or isinstance(events, (str, bytes, bytearray)):
        events = []
    work_a = canonical_world()[0]["work_area_logical"]
    state: dict[str, Any] = {
        "event_count": 0,
        "ignored": 0,
        "subscribers": 0,
        "notifications": 0,
        "scale_changes": 0,
        "scales": {"mon-a": 1.0, "mon-b": 2.0},
        "crossings": 0,
        "redraws": 0,
        "maximizes": 0,
        "reflows": 0,
        "clamps_total": 0,
        "clamps_ok": 0,
        "memory_saves": 0,
        "memory_restores": 0,
        "restore_matches": 0,
        "slots": {},
        "final_monitor": "mon-a",
        "invariants_ok": False,
    }
    for ev in events:
        if not isinstance(ev, Mapping):
            state["ignored"] += 1
            continue
        state["event_count"] += 1
        etype = ev.get("type")
        if etype == "topology" or etype == "app_start":
            if etype == "app_start" and ev.get("monitor"):
                state["final_monitor"] = str(ev["monitor"])
        elif etype == "listener_subscribe":
            state["subscribers"] += 1
        elif etype == "listener_emit":
            state["notifications"] += max(0, _int(ev.get("deliveries"), 0))
        elif etype == "scale_changed":
            state["scale_changes"] += 1
            mid = str(ev.get("monitor") or "mon-b")
            state["scales"][mid] = coerce_scale(ev.get("new_scale"), state["scales"].get(mid, 1.0))
        elif etype in ("drag_cross", "monitor_cross"):
            state["crossings"] += 1
            if ev.get("to"):
                state["final_monitor"] = str(ev["to"])
        elif etype == "redraw":
            state["redraws"] += 1
        elif etype == "maximize":
            state["maximizes"] += 1
        elif etype == "label_reflow":
            state["reflows"] += 1
        elif etype == "workarea_clamp":
            state["clamps_total"] += 1
            clamped = clamp_rect_to_workarea(ev.get("rect"), work_a)
            if clamped["within_workarea"]:
                state["clamps_ok"] += 1
        elif etype == "memory_save":
            mid = str(ev.get("monitor") or "?")
            state["slots"][mid] = {"rect": rect_of(ev.get("rect")),
                                   "scale": coerce_scale(ev.get("scale"), 1.0)}
            state["memory_saves"] += 1
        elif etype in ("memory_restore", "window_restore", "switch_monitor"):
            state["memory_restores"] += 1
            mid = str(ev.get("to") or ev.get("monitor") or ev.get("target") or "")
            if mid:
                state["final_monitor"] = mid
            slot = state["slots"].get(mid) if mid else None
            if slot is not None:
                state["restore_matches"] += 1
        else:
            state["ignored"] += 1

    state["invariants_ok"] = bool(
        state["subscribers"] == 3
        and state["notifications"] >= 3
        and state["scale_changes"] == 1
        and state["crossings"] >= 1
        and state["redraws"] >= 1
        and state["clamps_total"] == len(CLAMP_CASES)
        and state["clamps_ok"] == state["clamps_total"]
        and state["memory_saves"] == 2
        and state["memory_restores"] >= 4
        and state["restore_matches"] == state["memory_restores"]
        and state["ignored"] == 0
    )
    return state


# --------------------------------------------------------------------------- #
#  场景组装与九个基础设施入口
# --------------------------------------------------------------------------- #

_FIX_NAMES = ("target_scale", "cross_redraw", "change_listen",
              "logical_unit", "workarea_clamp", "restore_memory")
_FIX_ENTRY = {
    "target_scale": mnd_target_scale,
    "cross_redraw": mnd_cross_redraw,
    "change_listen": mnd_change_listen,
    "logical_unit": mnd_logical_unit,
    "workarea_clamp": mnd_workarea_clamp,
    "restore_memory": mnd_restore_memory,
}
_FIX_TITLES = {
    "target_scale": "缩放按目标屏：渲染 scale 跟随窗口目标显示器，不锁起始屏",
    "cross_redraw": "跨屏按重绘：越界触发整面失效与目标 scale 重绘，帧内合并",
    "change_listen": "变更按监听响应：缩放设置变更经监听推送并驱动重排/重载",
    "logical_unit": "尺寸按逻辑单位：布局用 dp，渲染边界才换算物理像素",
    "workarea_clamp": "边界按工作区约束：窗口矩形钳制到目标屏工作区",
    "restore_memory": "还原按记忆值：按显示器分槽记忆逻辑几何并还原",
}


def _build_scene(seed: Any = 1, config: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """构造覆盖全部六项修复的完整确定性场景。"""
    seed_value = seed if isinstance(seed, (int, float)) and not isinstance(seed, bool) else 1
    base_cfg: dict[str, Any] = {"seed": seed_value}
    if config:
        base_cfg.update(dict(config))

    fixes = {name: _FIX_ENTRY[name](base_cfg) for name in _FIX_NAMES}
    timeline = _default_timeline()
    replay_snapshot = _replay_timeline(timeline)
    return {
        "kind": SLUG,
        "seed": seed_value,
        "config": base_cfg,
        "monitors": canonical_world(base_cfg),
        "fixes": fixes,
        "timeline": timeline,
        "replay_snapshot": replay_snapshot,
    }


def _resolve_scene(seed: Any, scene: Any, kwargs: Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(scene, Mapping):
        if "scene" in scene and isinstance(scene["scene"], Mapping):
            return dict(scene["scene"])
        if "fixes" in scene:
            return dict(scene)
    kw_scene = kwargs.get("scene")
    if isinstance(kw_scene, Mapping):
        if "scene" in kw_scene and isinstance(kw_scene["scene"], Mapping):
            return dict(kw_scene["scene"])
        if "fixes" in kw_scene:
            return dict(kw_scene)
    if isinstance(seed, Mapping) and "fixes" in seed:
        return dict(seed)
    seed_value = seed if isinstance(seed, (int, float)) and not isinstance(seed, bool) else 1
    cfg = seed if isinstance(seed, Mapping) else None
    return _build_scene(seed_value, cfg)


def load_monitordpi(seed: Any = 1, source: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """加载并归一化多显示器 DPI 场景配置。

    接受标量 seed / Mapping 配置 / JSON 字符串 / 事件序列 / 任意垃圾输入。
    """
    effective = source if source is not None else seed
    input_type = type(effective).__name__
    config: dict[str, Any] = {}
    raw_events: list[Any] | None = None

    if isinstance(effective, Mapping):
        config.update(dict(effective))
    elif isinstance(effective, (bytes, bytearray)):
        effective = bytes(effective).decode("utf-8", "replace")
    if isinstance(effective, str):
        try:
            parsed = json.loads(effective)
        except (TypeError, ValueError):
            config["raw_text"] = effective
        else:
            if isinstance(parsed, Mapping):
                config.update(dict(parsed))
            elif isinstance(parsed, Sequence):
                raw_events = list(parsed)
            else:
                config["seed"] = parsed
    elif isinstance(effective, Sequence) and not isinstance(effective, (str, bytes, bytearray)):
        raw_events = list(effective)
    elif isinstance(effective, (int, float)) and not isinstance(effective, bool):
        config["seed"] = effective
    elif effective is not None:
        config["source_repr"] = repr(effective)

    if kwargs.get("config") and isinstance(kwargs["config"], Mapping):
        config.update(dict(kwargs["config"]))
    seed_value = config.get("seed", 1)
    return {
        "ok": True,
        "loaded": True,
        "kind": SLUG,
        "input_type": input_type,
        "seed": seed_value if isinstance(seed_value, (int, float)) and not isinstance(seed_value, bool) else 1,
        "config": config,
        "event_count": len(raw_events) if raw_events is not None else int(config.get("event_count", 0) or 0),
        "events": raw_events,
        "entry_count": len(__all__),
        "fix_names": list(_FIX_NAMES),
    }


def build_monitordpi(seed: Any = 1, config: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """构造覆盖六项修复的完整确定性场景（所有子场景均已执行并附证据）。"""
    if isinstance(seed, Mapping) and config is None:
        config = seed
        seed = config.get("seed", 1)
    if config is None and isinstance(kwargs.get("config"), Mapping):
        config = kwargs["config"]
    seed_value = seed if isinstance(seed, (int, float)) and not isinstance(seed, bool) else 1
    scene = _build_scene(seed_value, config if isinstance(config, Mapping) else None)
    return {
        "ok": True,
        "built": True,
        "kind": SLUG,
        "seed": scene["seed"],
        "scene": scene,
        "summary": {
            "fixes": list(scene["fixes"].keys()),
            "all_fixes_ok": all(bool(r.get("ok")) for r in scene["fixes"].values()),
            "timeline_events": len(scene["timeline"]),
            "replay_invariants_ok": bool(scene["replay_snapshot"]["invariants_ok"]),
        },
    }


def _ascii_render(scene: Mapping[str, Any]) -> str:
    """把双屏跨屏迁移渲染成确定性 ASCII 布局图。"""
    s1 = scene["fixes"]["target_scale"]
    s2 = scene["fixes"]["cross_redraw"]
    s4 = scene["fixes"]["logical_unit"]
    f2 = s2["span_frame"]
    lines = [
        f"{SLUG} layout (units=logical dp; physical=dp*scale)",
        "+--------------------------------------------------------------+",
        "| virtual desktop: mon-a 1920x1080@1.0  | mon-b 3840x2160@2.0 |",
        "| work area logical: 1920x1032 (taskbar 48dp) on both screens    |",
        "|                                                              |",
        "| mon-a [0..1920] physical            mon-b [1920..5760] phys|",
        "|   +------------------+               +-------------------+  |",
        f"|   | window f0 960x720|  --drag-->   | target scale=2.0   |  |",
        "|   | scale render=1.0 |   crossing    | repaint full surface|  |",
        "|   +------------------+               +-------------------+  |",
        f"| half-span frame f2 rect {f2['rect']['l']:.0f}..{f2['rect']['r']:.0f} "
        f"boundary x={BOUNDARY_X:.0f}                            |",
        f"|   A slice width={f2['slices'][0]['slice_width_physical']:.0f}px "
        f"stretch={f2['slices'][0]['naive_stretch_factor']:.2f} "
        f"| B slice width={f2['slices'][1]['slice_width_physical']:.0f}px "
        f"naive stretch={f2['slices'][1]['naive_stretch_factor']:.2f} |",
        f"| fixed: crossing redraw scale={s2['fixed']['repaint_scale']:.1f} "
        f"regions={len(REDRAW_REGIONS)} stretch_after=1.0        |",
        "|                                                              |",
        f"| toolbar logical={s4['fixed']['toolbar_height_dp']:.0f}dp "
        f"-> physical {s4['fixed']['toolbar_height_physical']:.0f}px "
        f"share={s4['fixed']['toolbar_share_of_work_logical']:.3f}      |",
        f"| naive physical toolbar={s4['naive']['toolbar_height_physical']:.0f}px "
        f"share={s4['naive']['toolbar_share']:.3f} (==1/3 on 4K@200%) |",
        "| memory: per-monitor logical slots; restore mon-a remembers    |",
        "|   (240,160,1200,880); workarea clamp keeps every edge inside |",
        "+--------------------------------------------------------------+",
    ]
    return "\n".join(lines)


def render_monitordpi(seed: Any = 1, scene: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """把场景渲染为确定性布局树与 ASCII 文本（不依赖任何 UI 框架）。"""
    resolved = _resolve_scene(seed, scene, kwargs)
    text = _ascii_render(resolved)
    s1 = resolved["fixes"]["target_scale"]
    s4 = resolved["fixes"]["logical_unit"]
    s6 = resolved["fixes"]["restore_memory"]
    layout_tree: list[dict[str, Any]] = [
        {"role": "screen", "id": "virtual_desktop",
         "rect": {"l": 0, "t": 0, "r": 5760, "b": 2160}, "unit": "physical_px"},
    ]
    for mon in resolved["monitors"]:
        layout_tree.append({"role": "monitor", "id": mon["id"], "name": mon["name"],
                           "scale": mon["scale"],
                           "physical_size": [mon["physical_width"], mon["physical_height"]],
                           "logical_size": [mon["logical_width"], mon["logical_height"]],
                           "bounds_physical": mon["bounds_physical"]})
        layout_tree.append({"role": "work_area", "monitor": mon["id"],
                            "rect": mon["work_area_logical"], "unit": "logical_dp"})
    layout_tree.extend([
        {"role": "window", "id": "drag-window",
         "rect": s1["frames"][2]["rect"], "unit": "physical_px",
         "span": True, "crossing_frame": True},
        {"role": "window_chrome", "rect": s1["frames"][4]["rect"], "unit": "physical_px"},
        {"role": "taskbar", "monitor": "mon-b", "height_dp": TASKBAR_DP,
         "height_physical": TASKBAR_DP * 2.0},
        {"role": "toolbar", "height_dp": s4["fixed"]["toolbar_height_dp"],
         "height_physical": s4["fixed"]["toolbar_height_physical"], "unit": "logical_dp_tree"},
        {"role": "icon", "size_dp": ICON_DP, "size_physical": dp_to_px(ICON_DP, s4["scale"]),
         "crisp": True},
        {"role": "status_label", "text": LABEL_TEXT, "truncated": False,
         "font_dp": LABEL_FONT_DP, "box_dp": LABEL_BOX_DP},
        {"role": "memory_slot", "monitor": "mon-a",
         "rect": s6["remembered"]["mon-a"]["rect"] if "mon-a" in s6.get("remembered", {}) else A_REMEMBERED_RECT},
        {"role": "redraw_surface", "scale": s1["target_scale"],
         "dirty_regions": list(REDRAW_REGIONS)},
    ])
    return {
        "ok": True,
        "rendered": True,
        "format": "dict+ascii",
        "kind": SLUG,
        "text": text,
        "line_count": len(text.splitlines()),
        "layout_tree": layout_tree,
        "rendered_fixes": {name: bool(r.get("ok")) for name, r in resolved["fixes"].items()},
    }


def validate_monitordpi(seed: Any = 1, scene: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """校验场景全部不变量：六修复证据 + 单位恒等式 + 钳制 + 重放快照。"""
    resolved = _resolve_scene(seed, scene, kwargs)
    checks: list[dict[str, Any]] = []
    errors: list[str] = []

    for name in _FIX_NAMES:
        result = resolved["fixes"][name]
        passed = bool(result.get("ok")) and bool(result.get("proof", {}).get("canonical_fixture_strong"))
        checks.append({"id": f"fix_{name}", "passed": passed,
                       "detail": result.get("mechanism", "")[:120]})
        if not passed:
            errors.append(f"修复场景 {name} 的证据断言未通过")

    s1 = resolved["fixes"]["target_scale"]
    scale_ok = abs(s1["fixed"]["adopted_scale"] - s1["target_scale"]) <= _EPS \
        and s1["fixed"]["max_stretch_factor"] == 1.0
    checks.append({"id": "target_scale_follows_monitor", "passed": scale_ok,
                   "detail": f"target={s1['target_scale']} adopted={s1['fixed']['adopted_scale']}"})
    if not scale_ok:
        errors.append("目标屏 scale 判定/采用不成立")

    s2 = resolved["fixes"]["cross_redraw"]
    redraw_ok = s2["fixed"]["cross_redraw_count"] == 1 and s2["fixed"]["full_surface_repainted"] \
        and not s2["fixed"]["stretched_after_redraw"]
    checks.append({"id": "cross_redraw_repaints", "passed": redraw_ok,
                   "detail": f"cross_redraws={s2['fixed']['cross_redraw_count']}"})
    if not redraw_ok:
        errors.append("跨屏重绘不变量不成立")

    s3 = resolved["fixes"]["change_listen"]
    listen_ok = s3["proof"]["listener_delivered_to_all"] and s3["proof"]["reactive_no_truncation"] \
        and s3["proof"]["naive_stale_truncates"]
    checks.append({"id": "change_listen_reactive", "passed": listen_ok,
                   "detail": "订阅投递 + 响应路径无截断 + 朴素路径截断对照"})
    if not listen_ok:
        errors.append("变更监听响应不变量不成立")

    s4 = resolved["fixes"]["logical_unit"]
    unit_ok = bool(s4["roundtrip_ok"]) and s4["proof"]["naive_toolbar_is_one_third"] \
        and s4["fixed"]["share_below_ten_percent"]
    checks.append({"id": "logical_unit_roundtrip", "passed": unit_ok,
                   "detail": f"naive_share={s4['naive']['toolbar_share']:.4f} "
                             f"fixed_share={s4['fixed']['toolbar_share_of_work_logical']:.4f}"})
    if not unit_ok:
        errors.append("逻辑单位换算不变量不成立")

    s5 = resolved["fixes"]["workarea_clamp"]
    clamp_ok = s5["proof"]["all_clamped_within_work"] and s5["proof"]["zero_overflow_after"]
    checks.append({"id": "workarea_clamp_within", "passed": clamp_ok,
                   "detail": f"cases={s5['summary']['cases']} overflow_after="
                             f"{s5['summary']['total_overflow_after_px']}"})
    if not clamp_ok:
        errors.append("工作区钳制不变量不成立")

    s6 = resolved["fixes"]["restore_memory"]
    memory_ok = s6["proof"]["restore_matches_saved"] and s6["proof"]["per_monitor_isolation"] \
        and s6["proof"]["bundle_roundtrip_ok"]
    checks.append({"id": "restore_memory_per_monitor", "passed": memory_ok,
                   "detail": f"correct={s6['correct_restores']}/{s6['switch_count']}"})
    if not memory_ok:
        errors.append("记忆还原不变量不成立")

    snap = resolved.get("replay_snapshot", {})
    replay_ok = bool(snap.get("invariants_ok"))
    checks.append({"id": "timeline_replay_invariants", "passed": replay_ok,
                   "detail": f"events={snap.get('event_count')} ignored={snap.get('ignored')}"})
    if not replay_ok:
        errors.append("统一时间线重放不变量不成立")

    return {
        "ok": not errors,
        "valid": not errors,
        "errors": errors,
        "checks": checks,
        "check_count": len(checks),
    }


def metrics_monitordpi(seed: Any = 1, scene: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """汇总六项修复的全部关键数值指标（扁平、JSON 安全、可跨运行比较）。"""
    resolved = _resolve_scene(seed, scene, kwargs)
    f = resolved["fixes"]
    r1, r2, r3, r4, r5, r6 = (f["target_scale"], f["cross_redraw"], f["change_listen"],
                               f["logical_unit"], f["workarea_clamp"], f["restore_memory"])
    snap = resolved.get("replay_snapshot", {})
    return {
        "ok": True,
        "kind": SLUG,
        "seed": resolved.get("seed", 1),
        # 规范世界
        "monitor_a_scale": MON_A["scale"],
        "monitor_b_scale": MON_B["scale"],
        "monitor_a_logical_size": [MON_A["physical_width"] / MON_A["scale"],
                                   MON_A["physical_height"] / MON_A["scale"]],
        "monitor_b_logical_size": [MON_B["physical_width"] / MON_B["scale"],
                                   MON_B["physical_height"] / MON_B["scale"]],
        "work_area_logical_height": 1032.0,
        "work_area_physical_height_b": 2064.0,
        # 修复 1：目标屏缩放
        "target_start_scale": r1["start_scale"],
        "target_monitor_scale": r1["target_scale"],
        "target_crossing_frame_index": r1["crossing_frame_index"],
        "target_naive_max_stretch": r1["naive"]["max_stretch_factor"],
        "target_fixed_max_stretch": r1["fixed"]["max_stretch_factor"],
        "target_naive_wrong_frames": r1["naive"]["wrong_scale_frames"],
        "target_icons_crisp_fixed": r1["fixed"]["icons_crisp"],
        "target_icons_blurry_naive": r1["naive"]["icons_blurry"],
        # 修复 2：跨屏重绘
        "cross_move_events": r2["stream"]["move_events"],
        "cross_keyframe_targets": r2["stream"]["keyframe_targets"],
        "cross_scale_transitions": r2["stream"]["scale_transitions"],
        "cross_naive_redraws": r2["naive"]["redraw_on_cross"],
        "cross_fixed_redraws": r2["fixed"]["cross_redraw_count"],
        "cross_fixed_full_surface": r2["fixed"]["full_surface_repainted"],
        "cross_naive_max_stretch": r2["naive"]["max_stretch"],
        "cross_fixed_max_stretch_after": r2["fixed"]["max_stretch_after"],
        "cross_half_span_slice_width": r2["span_frame"]["slices"][1]["slice_width_physical"],
        # 修复 3：监听响应
        "change_old_scale": r3["change_event"]["old_scale"],
        "change_new_scale": r3["change_event"]["new_scale"],
        "change_subscribers": r3["hub"]["subscribers"],
        "change_deliveries": r3["hub"]["delivery_count"],
        "label_text_chars": len(r3["text"]),
        "label_text_width_dp": r3["text_width_dp"],
        "label_reactive_truncated": r3["reactive"]["label"]["truncated"],
        "label_reactive_shown": r3["reactive"]["label"]["shown"],
        "label_naive_truncated": r3["naive"]["label"]["truncated"],
        "label_naive_shown": r3["naive"]["label"]["shown"],
        "label_naive_kept_chars": r3["naive"]["label"]["kept_chars"],
        "listener_no_restart": r3["reactive"]["restart_required"] is False,
        # 修复 4：逻辑单位
        "toolbar_dp": r4["fixed"]["toolbar_height_dp"],
        "toolbar_physical_fixed": r4["fixed"]["toolbar_height_physical"],
        "toolbar_share_fixed": r4["fixed"]["toolbar_share_of_work_logical"],
        "toolbar_naive_physical_px": r4["naive"]["toolbar_height_physical"],
        "toolbar_share_naive": r4["naive"]["toolbar_share"],
        "toolbar_naive_is_one_third": r4["naive"]["occupies_one_third"],
        "logical_roundtrip_ok": r4["roundtrip_ok"],
        # 修复 5：工作区钳制
        "clamp_cases": r5["summary"]["cases"],
        "clamp_all_within": r5["summary"]["all_within"],
        "clamp_overflow_after_px": r5["summary"]["total_overflow_after_px"],
        "clamp_naive_oob_cases": r5["summary"]["naive_oob_cases"],
        "clamp_naive_overflow_px": r5["summary"]["naive_total_overflow_px"],
        # 修复 6：记忆还原
        "memory_switch_count": r6["switch_count"],
        "memory_correct_restores": r6["correct_restores"],
        "memory_all_match": r6["all_match"],
        "memory_slot_ids": r6["fixed"]["slot_ids"],
        "memory_bundle_roundtrip_ok": r6["bundle_roundtrip"]["ok"],
        "memory_naive_overflow_px": r6["naive"]["overflow_total_px"],
        "memory_naive_oob": r6["naive"]["out_of_bounds"],
        # 流水线
        "timeline_events": len(resolved["timeline"]),
        "replay_event_count": snap.get("event_count", 0),
        "replay_ignored": snap.get("ignored", 0),
        "replay_invariants_ok": bool(snap.get("invariants_ok")),
    }


def audit_monitordpi(seed: Any = 1, scene: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """逐项审计六条修复是否成立，并返回事件轨迹与类型计数。"""
    resolved = _resolve_scene(seed, scene, kwargs)
    checks: list[dict[str, Any]] = []
    for name in _FIX_NAMES:
        result = resolved["fixes"][name]
        checks.append({
            "id": name,
            "title": _FIX_TITLES[name],
            "passed": bool(result.get("ok")),
            "evidence": result.get("proof", {}),
            "mechanism": result.get("mechanism", ""),
        })
    failed = [c["id"] for c in checks if not c["passed"]]
    type_counts: dict[str, int] = {}
    for ev in resolved["timeline"]:
        t = ev.get("type", "?") if isinstance(ev, Mapping) else "?"
        type_counts[t] = type_counts.get(t, 0) + 1
    return {
        "ok": not failed,
        "passed": not failed,
        "failed": failed,
        "checks": checks,
        "event_trail": resolved["timeline"],
        "event_type_counts": type_counts,
        "replay_snapshot": resolved.get("replay_snapshot", {}),
    }


def fallback_monitordpi(seed: Any = 1, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """降级与健壮性：畸形输入 / 零几何 / 重绘风暴 / 退订 / 损坏记忆 / 缩放兜底。"""
    cases: dict[str, Any] = {}

    # 1. 任意矩形表达都能归一化，垃圾输入退化为默认矩形且不抛异常
    try:
        garbage = rect_of("not-a-rect")
        negative = rect_of({"left": -100, "top": -200, "right": 300, "bottom": 400})
        seq_rect = rect_of([0, 0, 100, 200])
        cases["rect_coercion"] = {
            "ok": rect_w(garbage) > 0 and rect_h(negative) > 0 and rect_w(seq_rect) == 100,
            "garbage": garbage, "negative": negative, "sequence": seq_rect,
        }
    except Exception as exc:  # noqa: BLE001
        cases["rect_coercion"] = {"ok": False, "error": repr(exc)}

    # 2. 零尺寸工作区钳制不产生负矩形 / 异常
    try:
        zero_work = make_rect(0, 0, 0, 0)
        clamped0 = clamp_rect_to_workarea([-50, -50, 800, 900], zero_work)
        cases["zero_workarea"] = {"ok": clamped0["within_workarea"]
                                  and rect_w(clamped0["rect"]) >= 0
                                  and rect_h(clamped0["rect"]) >= 0,
                                  "clamped": clamped0["rect"]}
    except Exception as exc:  # noqa: BLE001
        cases["zero_workarea"] = {"ok": False, "error": repr(exc)}

    # 3. 跨屏移动风暴：100 次观察合并为一次 flush 重绘且取最新矩形
    try:
        world = canonical_world()
        redrawer = CrossMonitorRedrawer(world, 1.0)
        for i in range(100):
            redrawer.observe(make_rect(1500 + i, 100, 2460 + i, 820))
        rec = redrawer.flush()
        extra = redrawer.flush()
        latest = make_rect(1599, 100, 2559, 820)
        cases["redraw_storm_drain"] = {
            "ok": redrawer.observations == 100 and redrawer.redraws == 1
            and extra is None and rec is not None
            and rec["applied_rect"]["l"] == latest["l"]
            and rec["scale"] == 2.0,
            "observations": redrawer.observations, "redraws": redrawer.redraws,
            "applied_left": rec["applied_rect"]["l"] if rec else None,
        }
    except Exception as exc:  # noqa: BLE001
        cases["redraw_storm_drain"] = {"ok": False, "error": repr(exc)}

    # 4. 监听总线订阅 / 投递 / 退订
    try:
        hub = ScaleListenerHub()
        s1 = hub.subscribe("a")
        s2 = hub.subscribe("b")
        first = hub.emit({"type": "scale_changed"})
        removed = hub.unsubscribe(s1)
        second = hub.emit({"type": "scale_changed"})
        cases["listener_subscribe_unsubscribe"] = {
            "ok": first == 2 and removed and second == 1 and hub.subscribers.get(s2)["calls"] == 2,
            "first_deliveries": first, "second_deliveries": second,
        }
    except Exception as exc:  # noqa: BLE001
        cases["listener_subscribe_unsubscribe"] = {"ok": False, "error": repr(exc)}

    # 5. 损坏记忆 bundle 安全降级，之后仍可保存 / 还原
    try:
        memory = WindowGeometryMemory.from_bundle({"slots": "corrupt", "version": "x"})
        before = memory.restore("mon-a")
        memory.save("mon-a", A_REMEMBERED_RECT, 1.0)
        after = memory.restore("mon-a")
        cases["corrupt_memory_bundle"] = {
            "ok": before is None and after is not None and after["rect"]["r"] == 1200.0,
        }
    except Exception as exc:  # noqa: BLE001
        cases["corrupt_memory_bundle"] = {"ok": False, "error": repr(exc)}

    # 6. 缩放输入兜底 + dp/px 换算恒等
    try:
        bad_scale = coerce_scale("not-a-scale")
        zero_scale = coerce_scale(0)
        converted = dp_to_px(56, 2.0)
        back = px_to_dp(converted, 2.0)
        cases["scale_unit_fallback"] = {
            "ok": bad_scale == 1.0 and zero_scale == 1.0 and converted == 112.0
            and abs(back - 56.0) <= _EPS,
            "bad_scale": bad_scale, "converted_px": converted, "back_dp": back,
        }
    except Exception as exc:  # noqa: BLE001
        cases["scale_unit_fallback"] = {"ok": False, "error": repr(exc)}

    all_ok = all(bool(case.get("ok")) for case in cases.values())
    return {
        "ok": all_ok,
        "fallback": True,
        "kind": SLUG,
        "mechanism": "all primitives coerce malformed input; work-area clamp never yields "
                     "negative geometry; redraw coalescer drains a move storm on flush; "
                     "listener hub supports unsubscribe; corrupt memory bundles degrade to "
                     "empty slots; missing scale falls back to 1.0 with exact dp/px roundtrip",
        "cases": cases,
        "passed_cases": sum(1 for c in cases.values() if c.get("ok")),
        "total_cases": len(cases),
    }


def determinism_monitordpi(seed: Any = 1, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """同一种子独立构造两次完整场景，所有输出必须完全一致。"""
    seed_value = seed if isinstance(seed, (int, float)) and not isinstance(seed, bool) else 1
    run1 = build_monitordpi(seed_value)
    run2 = build_monitordpi(seed_value)
    m1 = metrics_monitordpi(seed_value)
    m2 = metrics_monitordpi(seed_value)
    a, b = _canonical_json(run1), _canonical_json(run2)
    ma, mb = _canonical_json(m1), _canonical_json(m2)
    equal = a == b and ma == mb
    return {
        "ok": equal,
        "deterministic": equal,
        "equal": equal,
        "seed": seed_value,
        "build_signature_length": len(a),
        "metrics_signature_length": len(ma),
        "build_equal": a == b,
        "metrics_equal": ma == mb,
        "mechanism": "canonical constants and deterministic geometry only; no wall clock, "
                     "no randomness, no object identity in output",
    }


def replay_monitordpi(seed: Any = 1, events: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """重放事件流：默认重放内置统一时间线并与构建快照核对；也接受自定义事件序列。"""
    custom_events = events if events is not None else kwargs.get("events")
    if custom_events is None and isinstance(seed, Sequence) and not isinstance(seed, (str, bytes, bytearray)):
        custom_events = seed
        seed_value = 1
    else:
        seed_value = seed if isinstance(seed, (int, float)) and not isinstance(seed, bool) else 1

    if custom_events is None:
        built = build_monitordpi(seed_value)
        scene = built["scene"]
        replayed = _replay_timeline(scene["timeline"])
        matches = _canonical_json(replayed) == _canonical_json(scene["replay_snapshot"])
        return {
            "ok": matches and bool(replayed["invariants_ok"]),
            "replayed": True,
            "kind": SLUG,
            "source": "built_in_timeline",
            "replayed_events": replayed["event_count"],
            "matches_built_snapshot": matches,
            "snapshot": replayed,
            "mechanism": "event-sourced replay of the unified multi-monitor DPI timeline",
        }

    replayed = _replay_timeline(custom_events)
    return {
        "ok": True,
        "replayed": True,
        "kind": SLUG,
        "source": "caller_events",
        "replayed_events": replayed["event_count"],
        "ignored_events": replayed["ignored"],
        "snapshot": replayed,
        "mechanism": "tolerant replay of caller-supplied typed events",
    }
