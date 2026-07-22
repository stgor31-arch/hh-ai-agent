import pytest
import json

import ai_analyzer


def test_cover_letter_prompt_has_correct_identity():
    prompt = ai_analyzer.build_cover_letter_prompt("National KAM", "JBP и сети")

    assert "Станислав Городилов" in prompt
    assert "VisionForge" not in prompt
    assert "Евгений" not in prompt
    assert "не придумывай" in prompt.lower()


def test_analysis_prompt_targets_commercial_leadership():
    prompt = ai_analyzer.build_analysis_prompt("Директор по продажам", "FMCG")

    assert "ключев" in prompt.lower()
    assert "commercial" in prompt.lower()
    assert "написанием кода" not in prompt.lower()


@pytest.mark.asyncio
async def test_model_failure_raises_instead_of_creating_fallback(monkeypatch):
    async def fail(*args, **kwargs):
        raise OSError("offline")

    monkeypatch.setattr(ai_analyzer, "_call_ollama", fail)

    with pytest.raises(ai_analyzer.AIServiceError):
        await ai_analyzer.generate_cover_letter("National KAM", "JBP")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw_response",
    [
        "[]",
        '{"suitable": "false", "reason": "Подходит"}',
        '{"suitable": false, "reason": null}',
        '{"suitable": false, "reason": ""}',
        '{"suitable": false}',
    ],
)
async def test_analysis_rejects_malformed_model_response(monkeypatch, raw_response):
    async def respond(*args, **kwargs):
        return raw_response

    monkeypatch.setattr(ai_analyzer, "_call_ollama", respond)

    with pytest.raises(ai_analyzer.AIServiceError):
        await ai_analyzer.analyze_vacancy("National KAM", "JBP")


@pytest.mark.asyncio
async def test_analysis_transport_failure_raises(monkeypatch):
    async def fail(*args, **kwargs):
        raise OSError("offline")

    monkeypatch.setattr(ai_analyzer, "_call_ollama", fail)

    with pytest.raises(ai_analyzer.AIServiceError):
        await ai_analyzer.analyze_vacancy("National KAM", "JBP")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "letter",
    [
        "", "I am a developer at VisionForge.\nСтанислав Городилов",
        "Готов обсудить роль.\nЕвгений",
        "This is an English cover letter.\nСтанислав Городилов",
        "Работал в Microsoft и увеличил продажи на 900%.\nСтанислав Городилов",
    ],
)
async def test_cover_letter_ignores_unsafe_model_prose_and_renders_evidence(monkeypatch, letter):
    async def respond(*_args, **_kwargs):
        return json.dumps({"evidence_ids": ["fmcg_leadership", "key_accounts"], "letter": letter})

    monkeypatch.setattr(ai_analyzer, "_call_ollama", respond)

    result = await ai_analyzer.generate_cover_letter("National KAM", "JBP")
    assert "Станислав Городилов" in result
    assert "VisionForge" not in result
    assert "Microsoft" not in result


@pytest.mark.asyncio
async def test_cover_letter_accepts_russian_text_with_required_signature(monkeypatch):
    async def respond(*_args, **_kwargs):
        return json.dumps({"evidence_ids": ["fmcg_leadership", "key_accounts"], "letter": "Буду рад обсудить опыт работы с ключевыми клиентами.\nСтанислав Городилов"})

    monkeypatch.setattr(ai_analyzer, "_call_ollama", respond)

    result = await ai_analyzer.generate_cover_letter("National KAM", "JBP")
    assert "ключевыми" in result
    assert "Буду рад" in result


@pytest.mark.asyncio
async def test_cover_letter_uses_valid_evidence_when_model_prose_is_wrapped_or_mixed_language(monkeypatch):
    async def respond(*_args, **_kwargs):
        return 'Here is the letter:\n{"evidence_ids":["fmcg_leadership","key_accounts"],"letter":"English draft"}'

    monkeypatch.setattr(ai_analyzer, "_call_ollama", respond)

    result = await ai_analyzer.generate_cover_letter("National KAM", "JBP")

    assert "18 лет" in result
    assert "федеральными ключевыми клиентами" in result


@pytest.mark.asyncio
async def test_cover_letter_uses_safe_evidence_fallback_for_malformed_payload(monkeypatch):
    async def respond(*_args, **_kwargs):
        return "not json"

    monkeypatch.setattr(ai_analyzer, "_call_ollama", respond)

    result = await ai_analyzer.generate_cover_letter("National KAM", "JBP")

    assert "18 лет" in result
    assert "федеральными ключевыми клиентами" in result
