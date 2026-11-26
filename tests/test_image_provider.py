import pytest
from types import SimpleNamespace

from app.image_provider import OpenAIImageProvider


def test_provider_rejects_missing_environment_key() -> None:
    provider = OpenAIImageProvider(None)

    with pytest.raises(RuntimeError, match="OPENAI_API_KEY"):
        provider._read_api_key()


def test_provider_normalizes_environment_key() -> None:
    provider = OpenAIImageProvider("  sk-test-key  ")

    assert provider._read_api_key() == "sk-test-key"


def test_generation_sends_selected_model_and_low_moderation(monkeypatch) -> None:
    calls = []
    images = SimpleNamespace(generate=lambda **kwargs: (calls.append(kwargs) or SimpleNamespace(data=[SimpleNamespace(b64_json="aW1hZ2U=")], _request_id="req-1")))
    monkeypatch.setattr("app.image_provider.OpenAI", lambda **kwargs: SimpleNamespace(images=images))
    provider = OpenAIImageProvider("test")
    assert provider.generate("test", "landscape").content == b"image"
    provider.generate("test", "portrait", "gpt-image-2.5-sunburst")
    assert [call["model"] for call in calls] == ["gpt-image-2", "gpt-image-2.5-sunburst"]
    assert all(call["moderation"] == "low" for call in calls)
