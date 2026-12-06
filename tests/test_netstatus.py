import pytest
import mobile.netstatus as mod

CASES = [
    ("nst_offline_notice", (1,)),
    ("nst_auto_retry", (1,)),
    ("nst_image_placeholder", (1,)),
    ("nst_submit_cache", (1,)),
    ("nst_resume_on_switch", (1,)),
    ("nst_type_hint", (1,)),
    ("load_netstatus", (1,)),
    ("build_netstatus", (1,)),
    ("render_netstatus", (1,)),
    ("validate_netstatus", (1,)),
    ("metrics_netstatus", (1,)),
    ("audit_netstatus", (1,)),
    ("fallback_netstatus", (1,)),
    ("determinism_netstatus", (1,)),
    ("replay_netstatus", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
