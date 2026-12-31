"""Per-request Ollama tuning must be opt-in and preserve the tool contract."""
import json

import httpx
import pytest
from pydantic import ValidationError

from assistantd.config.models import LlmConfig
from assistantd.llm.provider import OllamaProvider
from assistantd.llm.service import TOOL_SCHEMAS


@pytest.mark.parametrize("settings,expected_options", [({}, {"temperature": 0}),
    ({"think": False, "num_ctx": 8192, "num_predict": 1024},
     {"temperature": 0, "num_ctx": 8192, "num_predict": 1024})])
async def test_ollama_tuning_payload(settings, expected_options):
    config = LlmConfig.model_validate(settings)
    sent = []
    def respond(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"message": {"content": "ok"}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        provider = OllamaProvider(config.base_url, config.model, config.timeout, client=client,
                                  think=config.think, num_ctx=config.num_ctx, num_predict=config.num_predict)
        await provider.chat([{"role": "user", "content": "status"}], TOOL_SCHEMAS)
    assert sent[0]["options"] == expected_options
    assert sent[0]["tools"] == TOOL_SCHEMAS
    assert ("think" in sent[0]) == (config.think is not None)
    if config.think is not None:
        assert sent[0]["think"] is False


@pytest.mark.parametrize("settings", [{"num_ctx": 0}, {"num_ctx": 999999}, {"num_predict": 0},
                                       {"num_predict": True}, {"think": "false"}])
def test_ollama_tuning_rejects_invalid_values(settings):
    with pytest.raises(ValidationError):
        LlmConfig.model_validate(settings)
