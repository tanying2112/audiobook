"""Regression checks for the safest local/cloud-hybrid run profile."""

from pathlib import Path

import yaml


def test_cloud_hybrid_profile_is_single_book_local_kokoro():
    data = yaml.safe_load(Path("config/hardware_profile.yaml").read_text(encoding="utf-8"))
    assert data["active_profile"] == "cloud_hybrid"
    profile = data["profiles"]["cloud_hybrid"]
    assert profile["llm"]["backend"] == "litellm_router"
    assert profile["llm"]["max_concurrency"] == 1
    assert profile["tts"]["engine"] == "kokoro_onnx"
    assert profile["tts"]["providers"] == ["CPUExecutionProvider"]


def test_textbook_patterns_config_covers_expected_modes():
    data = yaml.safe_load(Path("config/textbook_patterns.yaml").read_text(encoding="utf-8"))
    patterns = [item["pattern"] for item in data["boilerplate_patterns"]]
    joined = "\n".join(patterns)
    for marker in ("图", "思维导图", "目标测试", "教材广告", "续表", "附录"):
        assert marker in joined
