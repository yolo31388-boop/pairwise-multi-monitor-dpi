"""多显示器缩放与窗口迁移的深度行为测试。

仓库自带的 ``test_monitordpi.py`` 只做 ``fn(1) is not None`` 契约检查；
本文件对 ``desktop.monitordpi`` 的六个修复场景与九条流水线入口做属性级
断言，任何一条修复回退都会在这里失败。

六条修复方针与入口一一对应：

1. ``mnd_target_scale``   缩放按目标屏
2. ``mnd_cross_redraw``   跨屏按重绘
3. ``mnd_change_listen``  变更按监听响应
4. ``mnd_logical_unit``   尺寸按逻辑单位
5. ``mnd_workarea_clamp`` 边界按工作区约束
6. ``mnd_restore_memory`` 还原按记忆值
"""

from __future__ import annotations

import json

import pytest

import desktop.monitordpi as mod

ENTRIES = [
    "mnd_target_scale", "mnd_cross_redraw", "mnd_change_listen",
    "mnd_logical_unit", "mnd_workarea_clamp", "mnd_restore_memory",
    "load_monitordpi", "build_monitordpi", "render_monitordpi",
    "validate_monitordpi", "metrics_monitordpi", "audit_monitordpi",
    "fallback_monitordpi", "determinism_monitordpi", "replay_monitordpi",
]

FIX_NAMES = [
    "target_scale", "cross_redraw", "change_listen",
    "logical_unit", "workarea_clamp", "restore_memory",
]


@pytest.mark.parametrize("name", ENTRIES)
def test_all_entries_return_ok_dict(name):
    result = getattr(mod, name)(1)
    assert isinstance(result, dict)
    assert result.get("ok") is True, f"{name}(1) 未返回 ok=True: {result}"


@pytest.mark.parametrize("seed", [1, 2, 3, 7, 42])
def test_scenarios_stable_across_seeds(seed):
    for name in ENTRIES[:6]:
        result = getattr(mod, name)(seed)
        assert result["ok"] is True
        assert result["proof"]["canonical_fixture_strong"] is True


def test_results_are_json_safe():
    for name in ENTRIES:
        json.dumps(getattr(mod, name)(1), ensure_ascii=False)  # 不抛异常即可


# --------------------------------------------------------------------------- #
#  修复 1：缩放按目标屏
# --------------------------------------------------------------------------- #


def test_target_scale_follows_destination_monitor():
    r = mod.mnd_target_scale(1)
    assert r["ok"] is True
    assert r["proof"]["canonical_fixture_strong"] is True

    # 规范世界：A=1920x1080@1.0（起始屏），B=3840x2160@2.0（目标屏）
    assert r["start_monitor_id"] == "mon-a"
    assert r["start_scale"] == 1.0
    assert r["target_monitor_id"] == "mon-b"
    assert r["target_scale"] == 2.0
    assert r["crossing_frame_index"] == 2
    assert [f["target_monitor_id"] for f in r["frames"]] == [
        "mon-a", "mon-a", "mon-b", "mon-b", "mon-b"]

    # 朴素实现锁死起始屏 scale：B 上拉伸 2x，3 个帧 scale 错配，图标模糊
    naive = r["naive"]
    assert naive["cached_scale"] == 1.0
    assert naive["wrong_scale_frames"] == 3
    assert naive["max_stretch_factor"] == 2.0
    assert naive["element_size_multiplier_on_target"] == 2.0
    assert naive["icon_source_px"] == 32.0
    assert naive["icon_display_px_after_bitmap_stretch"] == 64.0
    assert naive["icons_blurry"] is True
    assert r["proof"]["naive_stretch_demonstrated"] is True

    # 修复后按目标屏 scale 渲染：无拉伸，图标原生 64px 1:1 匹配
    fixed = r["fixed"]
    assert fixed["adopted_scale"] == 2.0
    assert fixed["max_stretch_factor"] == 1.0
    assert fixed["wrong_scale_frames"] == 0
    assert fixed["icon_render_physical_px"] == 64.0
    assert fixed["icon_pixel_match"] is True
    assert fixed["icons_crisp"] is True
    assert r["proof"]["fixed_no_stretch"] is True


def test_target_scale_custom_scale_override():
    r = mod.mnd_target_scale({"target_scale": 1.5, "start_scale": 1.0})
    assert r["ok"] is True
    assert r["target_scale"] == 1.5
    assert r["fixed"]["adopted_scale"] == 1.5
    assert r["naive"]["max_stretch_factor"] == 1.5
    assert r["fixed"]["icon_render_physical_px"] == 48.0  # 32dp * 1.5


# --------------------------------------------------------------------------- #
#  修复 2：跨屏按重绘
# --------------------------------------------------------------------------- #


def test_cross_redraw_detects_half_span_and_repaints():
    r = mod.mnd_cross_redraw(1)
    assert r["ok"] is True
    assert r["proof"]["canonical_fixture_strong"] is True

    stream = r["stream"]
    assert stream["move_events"] == 24
    assert stream["keyframe_count"] == 5
    assert stream["scale_transitions"] == 1

    # 半跨帧：边界 x=1920 把 960 宽窗口切成两个 480 物理像素切片
    slices = r["span_frame"]["slices"]
    assert [s["monitor_id"] for s in slices] == ["mon-a", "mon-b"]
    assert all(s["slice_width_physical"] == 480.0 for s in slices)
    assert slices[0]["naive_stretch_factor"] == 1.0
    assert slices[1]["naive_stretch_factor"] == 2.0

    # 朴素实现跨屏不重绘，保留拉伸切片
    naive = r["naive"]
    assert naive["redraw_on_cross"] == 0
    assert naive["stretched_half_present"] is True
    assert naive["blurry_slice_monitors"] == ["mon-b"]
    assert naive["max_stretch"] == 2.0

    # 修复后：跨屏恰好一次整面重绘，scale=目标 2.0，重绘后无拉伸
    fixed = r["fixed"]
    assert fixed["cross_redraw_count"] == 1
    assert fixed["full_surface_redraws"] == 1
    assert fixed["repaint_scale"] == 2.0
    assert fixed["dirty_regions"] == mod.REDRAW_REGIONS
    assert fixed["stretched_after_redraw"] is False
    assert fixed["max_stretch_after"] == 1.0
    assert fixed["icons_crisp"] is True
    assert r["proof"]["coalesced_single_repaint"] is True

    demo = r["redraw_demo"]
    assert demo["redraws_before_flush"] == 0
    assert demo["redraws_after_one_flush"] == 1
    assert demo["empty_flush_adds_redraw"] is False
    assert demo["applied_scale_is_target"] is True
    assert demo["applied_rect_are_latest"] is True


def test_cross_redraw_custom_stream_length():
    r = mod.mnd_cross_redraw({"move_events": 40})
    assert r["ok"] is True
    assert r["stream"]["move_events"] == 40
    assert r["fixed"]["cross_redraw_count"] == 1
    custom_events = [[0, 0, 100, 100], [1900, 0, 2000, 100], [2100, 0, 2200, 100]]
    r2 = mod.mnd_cross_redraw({"events": custom_events})
    assert r2["ok"] is True
    assert r2["stream"]["move_events"] == 3


# --------------------------------------------------------------------------- #
#  修复 3：变更按监听响应
# --------------------------------------------------------------------------- #


def test_change_listen_delivers_and_reflows_without_truncation():
    r = mod.mnd_change_listen(1)
    assert r["ok"] is True
    assert r["proof"]["canonical_fixture_strong"] is True

    ev = r["change_event"]
    assert ev == {"type": "scale_changed", "monitor_id": "mon-b",
                  "old_scale": 1.5, "new_scale": 2.0}
    assert len(r["text"]) == 10
    assert r["text_width_dp"] == 160.0  # 10 CJK * 16dp

    hub = r["hub"]
    assert hub["subscribers"] == 3
    assert hub["delivery_count"] == 3
    assert hub["after_unsubscribe_deliveries"] == 2

    reactive = r["reactive"]
    assert reactive["listener_registered"] is True
    assert reactive["app_instance_reused"] is True
    assert reactive["restart_required"] is False
    assert reactive["scale_store_after"]["mon-b"] == 2.0
    assert reactive["invalidations"] == 1
    assert reactive["icons_reloaded"] == 3
    label = reactive["label"]
    assert label["truncated"] is False
    assert label["shown"] == "多显示器缩放变更监听"
    assert r["proof"]["listener_delivered_to_all"] is True
    assert r["proof"]["reactive_no_truncation"] is True
    assert r["proof"]["unsubscribe_works"] is True

    # 朴素路径：无监听、缓存旧 scale 1.5；冻结物理盒 160*1.5=240，
    # 在新 scale 2.0 下折算有效逻辑宽 120dp -> 6 个全角字 + 省略号
    naive_label = r["naive"]["label"]
    assert r["naive"]["listener_registered"] is False
    assert r["naive"]["cached_scale"] == 1.5
    assert r["naive"]["frozen_label_box_px"] == 240.0
    assert r["naive"]["effective_label_box_dp_after_change"] == 120.0
    assert naive_label["truncated"] is True
    assert naive_label["shown"] == "多显示器缩放…"
    assert naive_label["kept_chars"] == 6
    assert naive_label["hidden_chars"] == 4
    assert r["proof"]["naive_stale_truncates"] is True


def test_change_listen_custom_text_and_scales():
    r = mod.mnd_change_listen(
        {"new_scale": 1.75, "old_scale": 1.25, "text": "自定义文本ABC", "font_dp": 14})
    assert r["ok"] is True
    assert r["change_event"]["new_scale"] == 1.75
    assert r["reactive"]["label"]["truncated"] is False
    assert r["reactive"]["all_subscribers_notified"] is True


# --------------------------------------------------------------------------- #
#  修复 4：尺寸按逻辑单位
# --------------------------------------------------------------------------- #


def test_logical_unit_math_and_one_third_contrast():
    r = mod.mnd_logical_unit(1)
    assert r["ok"] is True
    assert r["proof"]["canonical_fixture_strong"] is True

    assert r["scale"] == 2.0
    assert r["work_area_logical_height"] == 1032.0
    assert r["work_area_physical_height"] == 2064.0

    fixed = r["fixed"]
    assert fixed["toolbar_height_dp"] == 56.0
    assert fixed["toolbar_height_physical"] == 112.0
    assert abs(fixed["toolbar_share_of_work_logical"] - 56.0 / 1032.0) < 1e-9
    assert fixed["share_below_ten_percent"] is True
    assert fixed["content_height_dp"] == 976.0

    naive = r["naive"]
    assert naive["toolbar_height_physical"] == 688.0      # 2064 / 3
    assert abs(naive["toolbar_share"] - 1.0 / 3.0) < 1e-6
    assert naive["occupies_one_third"] is True
    assert r["proof"]["naive_toolbar_is_one_third"] is True
    assert r["proof"]["fixed_toolbar_small_share"] is True

    assert r["roundtrip_ok"] is True
    for row in r["unit_table"]:
        assert abs(row["roundtrip_dp"] - row["dp"]) < 1e-9
    # 同一 dp 令牌在 1.0/1.25/1.5/2.0 下逻辑高度不变
    assert all(row["toolbar_logical_dp"] == 56.0 for row in r["scale_invariance"])
    assert [row["toolbar_physical_px"] for row in r["scale_invariance"]] == [
        56.0, 70.0, 84.0, 112.0]


# --------------------------------------------------------------------------- #
#  修复 5：边界按工作区约束
# --------------------------------------------------------------------------- #


def test_workarea_clamp_canonical_cases():
    r = mod.mnd_workarea_clamp(1)
    assert r["ok"] is True
    assert r["proof"]["canonical_fixture_strong"] is True
    assert r["target_monitor_id"] == "mon-a"
    assert r["work_area_logical"] == {"l": 0.0, "t": 0.0, "r": 1920.0, "b": 1032.0}

    by_name = {c["name"]: c for c in r["cases"]}
    assert set(by_name) == {
        "highdpi_physical_misread", "bottom_right_overflow", "negative_origin",
        "taskbar_invasion", "already_inside"}

    # 超大矩形先缩放到工作区再归位
    assert by_name["highdpi_physical_misread"]["clamped_rect"] == {
        "l": 0.0, "t": 0.0, "r": 1920.0, "b": 1032.0}
    assert by_name["highdpi_physical_misread"]["shrunk_to_fit"] is True
    # 右下溢出：尺寸保留，原点被钳到 (820, 352)
    assert by_name["bottom_right_overflow"]["clamped_rect"] == {
        "l": 820.0, "t": 352.0, "r": 1920.0, "b": 1032.0}
    # 负原点归 0
    assert by_name["negative_origin"]["clamped_rect"] == {
        "l": 0.0, "t": 0.0, "r": 700.0, "b": 800.0}
    # 侵入任务栏：上移使底边贴工作区底 1032
    assert by_name["taskbar_invasion"]["clamped_rect"] == {
        "l": 100.0, "t": 902.0, "r": 1800.0, "b": 1032.0}
    # 已在工作区内原样保留
    inside = by_name["already_inside"]
    assert inside["clamped_rect"] == inside["raw_rect"]
    assert inside["changed"] is False

    summary = r["summary"]
    assert summary["cases"] == 5
    assert summary["all_within"] is True
    assert summary["total_overflow_after_px"] == 0.0
    assert summary["naive_oob_cases"] == 4
    assert summary["naive_total_overflow_px"] == 3944.0
    assert r["proof"]["zero_overflow_after"] is True
    assert r["proof"]["naive_overflow_demonstrated"] is True
    assert r["custom_workarea_demo"]["within_workarea"] is True


def test_workarea_clamp_custom_rects():
    r = mod.mnd_workarea_clamp({"cases": [[0, 0, 100, 100], [500, 500, 5000, 5000]]})
    assert r["ok"] is True
    assert len(r["cases"]) == 2
    assert all(c["within_workarea"] for c in r["cases"])
    assert r["summary"]["total_overflow_after_px"] == 0.0


# --------------------------------------------------------------------------- #
#  修复 6：还原按记忆值
# --------------------------------------------------------------------------- #


def test_restore_memory_per_monitor_slots():
    r = mod.mnd_restore_memory(1)
    assert r["ok"] is True
    assert r["proof"]["canonical_fixture_strong"] is True

    assert r["switch_count"] == 4
    assert r["correct_restores"] == 4
    assert r["all_match"] is True
    assert r["fixed"]["slot_ids"] == ["mon-a", "mon-b"]

    expected = {
        "mon-a": {"l": 240.0, "t": 160.0, "r": 1200.0, "b": 880.0},
        "mon-b": {"l": 160.0, "t": 120.0, "r": 1760.0, "b": 840.0},
    }
    for t in r["transitions"]:
        assert t["matches_memory"] is True
        assert t["within_workarea"] is True
        assert t["restored_rect"] == expected[t["monitor_id"]]

    assert r["bundle_roundtrip"]["ok"] is True
    assert r["bundle_roundtrip"]["restored_a_rect"] == expected["mon-a"]
    assert r["corrupt_bundle_demo"]["ok"] is True
    assert r["proof"]["bundle_roundtrip_ok"] is True

    # 朴素全局物理记忆：B 的物理矩形 (320,240,3520,1680) 被当成 A 逻辑矩形
    naive = r["naive"]
    assert naive["out_of_bounds"] is True
    assert naive["overflow_right_px"] == 1600.0
    assert naive["overflow_bottom_px"] == 648.0
    assert naive["overflow_total_px"] == 2248.0
    assert r["proof"]["naive_global_physical_overflow"] is True


def test_restore_memory_custom_sequence_and_bundle():
    r = mod.mnd_restore_memory({"sequence": ["mon-a", "mon-b", "mon-a"]})
    assert r["ok"] is True
    assert r["switch_count"] == 3
    assert r["correct_restores"] == 3
    assert r["all_match"] is True

    bundle = {"version": 1, "slots": {
        "mon-a": {"rect": [10, 20, 310, 220], "scale": 1.0},
        "mon-c": {"rect": [0, 0, 800, 600], "scale": 1.25}}}
    rb = mod.mnd_restore_memory({"memory": bundle, "sequence": ["mon-a", "mon-c"]})
    assert rb["ok"] is True
    assert rb["correct_restores"] == 2
    assert rb["remembered"]["mon-a"]["rect"] == {"l": 10.0, "t": 20.0, "r": 310.0, "b": 220.0}


# --------------------------------------------------------------------------- #
#  基础设施流水线
# --------------------------------------------------------------------------- #


def test_load_accepts_loose_inputs():
    assert mod.load_monitordpi(1)["ok"] is True
    loaded = mod.load_monitordpi({"seed": 5, "target_scale": 1.5})
    assert loaded["config"]["target_scale"] == 1.5
    assert loaded["seed"] == 5
    assert mod.load_monitordpi('{"seed": 9}')["seed"] == 9
    assert mod.load_monitordpi([{"type": "topology"}])["event_count"] == 1
    raw = mod.load_monitordpi("not-json")
    assert raw["config"]["raw_text"] == "not-json"
    assert mod.load_monitordpi(object())["ok"] is True


def test_build_scene_pipeline():
    built = mod.build_monitordpi(1)
    assert built["ok"] is True and built["built"] is True
    assert built["summary"]["all_fixes_ok"] is True
    assert built["summary"]["replay_invariants_ok"] is True
    assert set(built["summary"]["fixes"]) == set(FIX_NAMES)
    scene = built["scene"]
    assert set(scene["fixes"]) == set(FIX_NAMES)
    assert len(scene["timeline"]) >= 20
    assert scene["replay_snapshot"]["invariants_ok"] is True
    assert len(scene["monitors"]) == 2


def test_render_outputs_tree_and_ascii():
    r = mod.render_monitordpi(1)
    assert r["ok"] is True and r["rendered"] is True
    assert "pairwise-multi-monitor-dpi" in r["text"]
    roles = {node["role"] for node in r["layout_tree"]}
    assert {"screen", "monitor", "work_area", "window", "toolbar",
            "icon", "status_label"} <= roles
    assert len(r["layout_tree"]) >= 8
    assert all(r["rendered_fixes"].values())
    # ASCII 图里必须出现两条屏幕的关键缩放与三分之一对照
    assert "200%" in r["text"] and "1/3" in r["text"] or "0.333" in r["text"]


def test_validate_passes_with_no_errors():
    r = mod.validate_monitordpi(1)
    assert r["ok"] is True and r["valid"] is True
    assert r["errors"] == []
    ids = {c["id"] for c in r["checks"]}
    assert {f"fix_{name}" for name in FIX_NAMES} <= ids
    assert {"target_scale_follows_monitor", "cross_redraw_repaints",
            "change_listen_reactive", "logical_unit_roundtrip",
            "workarea_clamp_within", "restore_memory_per_monitor",
            "timeline_replay_invariants"} <= ids
    assert all(c["passed"] for c in r["checks"])


def test_metrics_match_canonical_numbers():
    m = mod.metrics_monitordpi(1)
    assert m["ok"] is True
    assert m["monitor_a_scale"] == 1.0
    assert m["monitor_b_scale"] == 2.0
    assert m["target_monitor_scale"] == 2.0
    assert m["target_crossing_frame_index"] == 2
    assert m["target_naive_max_stretch"] == 2.0
    assert m["cross_fixed_redraws"] == 1
    assert m["cross_half_span_slice_width"] == 480
    assert m["change_subscribers"] == 3
    assert m["change_deliveries"] == 3
    assert m["label_naive_shown"] == "多显示器缩放…"
    assert m["label_reactive_truncated"] is False
    assert m["toolbar_dp"] == 56
    assert m["toolbar_physical_fixed"] == 112
    assert m["toolbar_naive_physical_px"] == 688
    assert m["toolbar_naive_is_one_third"] is True
    assert m["clamp_cases"] == 5
    assert m["clamp_overflow_after_px"] == 0
    assert m["clamp_naive_oob_cases"] == 4
    assert m["clamp_naive_overflow_px"] == 3944.0
    assert m["memory_switch_count"] == 4
    assert m["memory_correct_restores"] == 4
    assert m["memory_naive_overflow_px"] == 2248.0
    assert m["memory_bundle_roundtrip_ok"] is True
    assert m["replay_invariants_ok"] is True
    json.dumps(m, ensure_ascii=False)


def test_audit_lists_six_passed_checks():
    r = mod.audit_monitordpi(1)
    assert r["ok"] is True and r["failed"] == []
    assert len(r["checks"]) == 6
    assert [c["id"] for c in r["checks"]] == FIX_NAMES
    assert all(c["passed"] for c in r["checks"])
    counts = r["event_type_counts"]
    assert counts["scale_changed"] == 1
    assert counts["workarea_clamp"] == 5
    assert counts["switch_monitor"] == 4
    assert counts["listener_subscribe"] == 3
    assert counts["monitor_cross"] == 1


def test_fallback_all_cases_pass():
    r = mod.fallback_monitordpi(1)
    assert r["ok"] is True
    assert r["passed_cases"] == r["total_cases"] == 6
    assert set(r["cases"]) == {
        "rect_coercion", "zero_workarea", "redraw_storm_drain",
        "listener_subscribe_unsubscribe", "corrupt_memory_bundle",
        "scale_unit_fallback"}
    for case in r["cases"].values():
        assert case["ok"] is True


def test_determinism_across_runs():
    r = mod.determinism_monitordpi(1)
    assert r["ok"] is True and r["deterministic"] is True
    assert r["build_equal"] is True and r["metrics_equal"] is True


def test_replay_default_and_custom_events():
    expected_events = len(mod.build_monitordpi(1)["scene"]["timeline"])
    r = mod.replay_monitordpi(1)
    assert r["ok"] is True
    assert r["matches_built_snapshot"] is True
    assert r["replayed_events"] == expected_events == 26
    assert r["snapshot"]["invariants_ok"] is True

    custom = mod.replay_monitordpi([
        {"type": "scale_changed", "monitor": "mon-b", "new_scale": 1.5},
        {"type": "switch_monitor", "to": "mon-a"},
        {"type": "weird_unknown"},
    ])
    assert custom["ok"] is True
    assert custom["replayed_events"] == 3
    assert custom["ignored_events"] == 1
    assert custom["snapshot"]["scale_changes"] == 1
    assert custom["snapshot"]["memory_restores"] == 1


# --------------------------------------------------------------------------- #
#  输入健壮性：各种奇葩输入都不得抛异常，且返回 dict
# --------------------------------------------------------------------------- #


WEIRD_INPUTS = [
    lambda: mod.mnd_target_scale("garbage"),
    lambda: mod.mnd_cross_redraw(None),
    lambda: mod.mnd_change_listen([1, 2, 3]),
    lambda: mod.mnd_logical_unit(object()),
    lambda: mod.mnd_workarea_clamp(-5),
    lambda: mod.mnd_restore_memory("garbage"),
    lambda: mod.load_monitordpi(object()),
    lambda: mod.build_monitordpi({"seed": 3, "target_scale": 1.5}),
    lambda: mod.validate_monitordpi(),
    lambda: mod.replay_monitordpi("not-a-list"),
    lambda: mod.audit_monitordpi(None),
    lambda: mod.metrics_monitordpi(0),
]


@pytest.mark.parametrize("idx", range(len(WEIRD_INPUTS)))
def test_weird_inputs_never_raise(idx):
    result = WEIRD_INPUTS[idx]()
    assert isinstance(result, dict)
    json.dumps(result, ensure_ascii=False)
