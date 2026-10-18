import pytest

from src.analyzers.ai_inference import AIInferenceEngine


def test_malformed_llm_json_is_rejected():
    engine = AIInferenceEngine()

    with pytest.raises(ValueError, match="optimization-plan JSON"):
        engine._parse_response("not JSON", "demo")


def test_llm_plan_requires_core_fields():
    engine = AIInferenceEngine()

    with pytest.raises(ValueError, match="missing 'rtl_changes'"):
        engine._parse_response('{"summary": "ok"}', "demo")
