import pytest

from gli_flow import _resolve_inference_caller


def test_no_ai_does_not_construct_external_llm_callers():
    def unexpected_factory():
        pytest.fail("LLM caller factory must not run when --no-ai is set")

    assert _resolve_inference_caller(
        True,
        unexpected_factory,
        unexpected_factory,
    ) is None


def test_inference_prefers_rtl_caller_and_falls_back_to_optimizer():
    rtl_caller = object()
    optimizer_caller = object()

    assert _resolve_inference_caller(
        False,
        lambda: rtl_caller,
        lambda: optimizer_caller,
    ) is rtl_caller
    assert _resolve_inference_caller(
        False,
        lambda: None,
        lambda: optimizer_caller,
    ) is optimizer_caller
