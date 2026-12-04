import pytest
import desktop.monitordpi as mod

CASES = [
    ("mnd_target_scale", (1,)),
    ("mnd_cross_redraw", (1,)),
    ("mnd_change_listen", (1,)),
    ("mnd_logical_unit", (1,)),
    ("mnd_workarea_clamp", (1,)),
    ("mnd_restore_memory", (1,)),
    ("load_monitordpi", (1,)),
    ("build_monitordpi", (1,)),
    ("render_monitordpi", (1,)),
    ("validate_monitordpi", (1,)),
    ("metrics_monitordpi", (1,)),
    ("audit_monitordpi", (1,)),
    ("fallback_monitordpi", (1,)),
    ("determinism_monitordpi", (1,)),
    ("replay_monitordpi", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
