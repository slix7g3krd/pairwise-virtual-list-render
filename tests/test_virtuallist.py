import pytest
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
