"""Property-based tests: corrupted inputs never crash a rule and never yield a PASS for a broken container."""
import random

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from conftest import custom_profile, run_bytes

from eae.models import PROBLEM_STATUSES, Status, Verdict
from eae.testing.fixtures import minimal_parts, package

BASE = package(minimal_parts())
PROFILE = custom_profile()
SETTINGS = settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])


def _check_invariants(o):
    for m, r in o.results:
        assert r.status is not Status.ERROR_DURING_TEST, f"{m.id} crashed: {r.reason}"
        if r.status in PROBLEM_STATUSES:
            assert r.evidence


@SETTINGS
@given(cut=st.integers(min_value=0, max_value=len(BASE) - 1))
def test_truncation_never_passes(tmp_path_factory, cut):
    o = run_bytes(tmp_path_factory.mktemp("t"), BASE[:cut], profile=PROFILE)
    _check_invariants(o)
    assert o.overall not in (Verdict.PASS, Verdict.PASS_WITH_WARNINGS)


@SETTINGS
@given(seed=st.integers(min_value=0, max_value=2**32 - 1), flips=st.integers(min_value=1, max_value=8))
def test_random_byte_corruption_is_handled(tmp_path_factory, seed, flips):
    rnd = random.Random(seed)
    data = bytearray(BASE)
    positions = [rnd.randrange(len(data)) for _ in range(flips)]
    for pos in positions:
        data[pos] ^= rnd.randrange(1, 256)
    o = run_bytes(tmp_path_factory.mktemp("c"), bytes(data), profile=PROFILE)
    _check_invariants(o)
    # Most corruptions break CRCs or structure; if anything still passes, every changed byte must be in a field
    # with no integrity protection (timestamps, attributes, version fields) - never inside compressed data.
    if o.overall is Verdict.PASS:
        zm = o.ctx.facts["zip"].value
        for pos in positions:
            for e in zm.entries:
                if e.data_start is not None and e.data_start <= pos < e.data_end:
                    raise AssertionError(f"corruption inside {e.name} data at {pos} went undetected")


@SETTINGS
@given(junk=st.binary(min_size=0, max_size=2048))
def test_arbitrary_bytes_never_pass(tmp_path_factory, junk):
    o = run_bytes(tmp_path_factory.mktemp("j"), junk, profile=PROFILE)
    _check_invariants(o)
    assert o.overall not in (Verdict.PASS, Verdict.PASS_WITH_WARNINGS)
