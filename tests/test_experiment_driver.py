from pathlib import Path

from experiments.three_designs import run_experiments


def test_gemini_key_can_come_from_process_environment(
    monkeypatch,
    tmp_path: Path,
):
    monkeypatch.setattr(run_experiments, "PROJECT_ROOT", tmp_path)
    monkeypatch.setenv("GEMINI_API_KEY", "configured-but-never-logged")

    assert run_experiments._gemini_key_is_configured()


def test_gemini_key_can_come_from_ignored_dotenv(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(run_experiments, "PROJECT_ROOT", tmp_path)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    (tmp_path / ".env").write_text(
        "GLI_LLM_PROVIDER=gemini\nGEMINI_API_KEY=configured-locally\n",
        encoding="utf-8",
    )

    assert run_experiments._gemini_key_is_configured()


def test_missing_gemini_key_is_rejected(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(run_experiments, "PROJECT_ROOT", tmp_path)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    assert not run_experiments._gemini_key_is_configured()
