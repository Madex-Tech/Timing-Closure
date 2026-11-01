import pytest

from gli_flow import _physical_iteration_strategy, _resolve_inference_caller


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


@pytest.mark.parametrize(
    ("iteration", "previous_timing_met", "llm_available", "initial_plan_applied", "expected"),
    [
        (1, True, True, False, "PnR"),
        (1, False, True, True, "AI"),
        (1, False, True, False, "PnR"),
        (2, False, True, False, "PnR"),
        (3, False, True, False, "AI"),
        (3, False, False, False, "PnR"),
    ],
)
def test_physical_iteration_label_matches_executed_strategy(
    iteration, previous_timing_met, llm_available, initial_plan_applied, expected
):
    assert _physical_iteration_strategy(
        iteration, previous_timing_met, llm_available, initial_plan_applied
    ) == expected


def test_empty_provider_key_is_not_treated_as_configured(monkeypatch):
    from src.core.llm_client import AICREDITS_OPTIMIZER, GEMINI_FLASH

    monkeypatch.setenv("AICREDITS_API_KEY", "")
    monkeypatch.setenv("GEMINI_API_KEY", "")

    assert not AICREDITS_OPTIMIZER.available
    assert not GEMINI_FLASH.available
