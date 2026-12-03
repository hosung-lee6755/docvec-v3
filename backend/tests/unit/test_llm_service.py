"""Coverage for app.services.llm — provider classes, registry lookup and cost
estimation. openai/anthropic are replaced by fakes injected into sys.modules and the
inference server is replaced by httpx.MockTransport, so no network call is made."""

import base64
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest

from app.services import llm

# ----------------------------------------------------------- base provider


class _Echo(llm.LLMProvider):
    def generate(self, system_prompt, messages):
        return f"{system_prompt}|{len(messages)}"


def test_base_stream_default_generates_then_emits_once():
    seen = []

    out = _Echo().generate_stream("sys", [{"role": "user", "content": "x"}], seen.append)

    assert out == "sys|1"
    assert seen == ["sys|1"]


def test_base_vision_not_supported():
    with pytest.raises(NotImplementedError, match="_Echo does not support vision"):
        _Echo().generate_vision("s", b"img", "image/png", "p")


# ------------------------------------------------------ 추론 서버(Ollama) provider
# 2026-11-13: 로컬 LLM을 워커 프로세스 안(transformers)에서 돌리지 않고 별도 추론 서버로 뺐다.
# 워커가 LLM·임베딩·재순위를 한 GPU 프로세스에 함께 올려 약 10GB를 써서, 추출과 겹치면 12GB를 넘었다.


def _server(handler):
    calls = []

    def _record(request):
        calls.append(request)
        return handler(request)

    provider = llm.LLMServerProvider("qwen2.5:3b-instruct-q4_K_M", transport=httpx.MockTransport(_record))
    return provider, calls


def _chat_reply(content):
    return httpx.Response(200, json={"message": {"role": "assistant", "content": content}, "done": True})


def test_server_generate_sends_system_prompt_and_greedy_options():
    provider, calls = _server(lambda _req: _chat_reply("생성된 답"))

    out = provider.generate("sys", [{"role": "user", "content": "hi"}])

    assert out == "생성된 답"
    body = json.loads(calls[0].content)
    assert calls[0].url.path == "/api/chat"
    assert body["model"] == "qwen2.5:3b-instruct-q4_K_M"
    assert body["messages"] == [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}]
    assert body["stream"] is False
    assert body["keep_alive"] == llm.settings.llm_server_keep_alive
    options = body["options"]
    # 예전 로컬 생성과 같은 조건: 탐욕 생성, 최대 512토큰, 반복 억제 1.15, 길이 하한 없음
    assert options["temperature"] == 0
    assert options["num_predict"] == 512
    assert options["repeat_penalty"] == pytest.approx(1.15)
    # Ollama 기본 문맥(2~4천 토큰)은 RAG 발췌문을 잘라 버리므로 명시한다
    assert options["num_ctx"] == llm.settings.llm_server_num_ctx


def test_server_generate_cuts_leaked_chat_template():
    provider, _ = _server(lambda _req: _chat_reply("알 수 없습니다.[1]<tool_call>\n질문: 지어낸 질문"))

    assert provider.generate("sys", []) == "알 수 없습니다.[1]"


def _stream_reply(pieces):
    lines = [json.dumps({"message": {"content": p}, "done": False}) for p in pieces]
    lines.append(json.dumps({"message": {"content": ""}, "done": True}))
    return httpx.Response(200, content="\n".join(lines).encode())


def test_server_stream_reports_accumulated_text_and_cuts_leaks():
    provider, calls = _server(lambda _req: _stream_reply(["답", "입니다.", "<tool_call>", " 지어낸 질문"]))
    seen = []

    out = provider.generate_stream("sys", [], seen.append)

    assert out == "답입니다."
    assert seen[:2] == ["답", "답입니다."]
    assert all("<tool_call>" not in s for s in seen)
    assert json.loads(calls[0].content)["stream"] is True


def test_server_stream_ignores_callback_errors():
    provider, _ = _server(lambda _req: _stream_reply(["a", "b"]))

    def boom(_text):
        raise RuntimeError("redis down")

    assert provider.generate_stream("s", [], boom) == "ab"


def test_server_unreachable_raises_a_clear_error():
    def refuse(request):
        raise httpx.ConnectError("refused", request=request)

    provider, _ = _server(refuse)

    with pytest.raises(llm.LLMServerError, match="추론 서버에 연결하지 못했습니다"):
        provider.generate("s", [])


@pytest.mark.parametrize("call", ["generate", "generate_stream"])
def test_server_timeout_is_not_reported_as_an_unreachable_server(call):
    # 2026-11-27: 서버는 닿았지만 GPU 메모리가 모자라 모델을 5분 안에 올리지 못했는데, 화면에는 "연결하지 못했습니다"로
    # 나와 서버가 꺼진 것으로 오해했다. 제한 시간 초과는 따로 알린다
    def slow(request):
        raise httpx.ReadTimeout("timed out", request=request)

    provider, _ = _server(slow)
    args = ("s", [], lambda _t: None) if call == "generate_stream" else ("s", [])

    with pytest.raises(llm.LLMServerError) as caught:
        getattr(provider, call)(*args)

    assert "제한 시간" in str(caught.value) and "연결하지 못했습니다" not in str(caught.value)


def test_server_missing_model_tells_how_to_pull_it():
    provider, _ = _server(lambda _req: httpx.Response(404, json={"error": "model not found"}))

    with pytest.raises(llm.LLMServerError, match="ollama pull qwen2.5:3b-instruct-q4_K_M"):
        provider.generate("s", [])


def test_pulled_local_models_reads_server_tags_and_caches_them():
    calls = []

    def tags(request):
        calls.append(request)
        return httpx.Response(200, json={"models": [{"name": "qwen2.5:3b-instruct-q4_K_M"}]})

    with patch.dict(llm._pulled_models_cache, {}, clear=True):
        first = llm.pulled_local_models(transport=httpx.MockTransport(tags))
        second = llm.pulled_local_models(transport=httpx.MockTransport(tags))

    assert first == second == {"qwen2.5:3b-instruct-q4_K_M"}
    assert len(calls) == 1 and calls[0].url.path == "/api/tags"


def test_pulled_local_models_is_empty_when_the_server_is_down():
    def refuse(request):
        raise httpx.ConnectError("refused", request=request)

    with patch.dict(llm._pulled_models_cache, {}, clear=True):
        assert llm.pulled_local_models(transport=httpx.MockTransport(refuse)) == set()


# ----------------------------------------------------------- openai provider


def _openai_provider():
    openai_mod = MagicMock()
    with patch.dict("sys.modules", {"openai": openai_mod}):
        provider = llm.OpenAILLMProvider("gpt-4o-mini", "sk-test")
    return provider, openai_mod.OpenAI.return_value, openai_mod


def _openai_response(content, usage=(10, 5)):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
        usage=SimpleNamespace(prompt_tokens=usage[0], completion_tokens=usage[1]) if usage else None,
    )


def test_openai_generate_prepends_system_prompt_and_records_usage():
    provider, client, openai_mod = _openai_provider()
    client.chat.completions.create.return_value = _openai_response("답변", usage=(12, 7))

    out = provider.generate("sys", [{"role": "user", "content": "q"}])

    assert out == "답변"
    openai_mod.OpenAI.assert_called_once_with(api_key="sk-test")
    kwargs = client.chat.completions.create.call_args.kwargs
    assert kwargs["model"] == "gpt-4o-mini"
    assert kwargs["messages"][0] == {"role": "system", "content": "sys"}
    assert provider.last_usage == {"input_tokens": 12, "output_tokens": 7}


def test_openai_generate_handles_missing_usage_and_empty_content():
    provider, client, _ = _openai_provider()
    client.chat.completions.create.return_value = _openai_response(None, usage=None)

    assert provider.generate("s", []) == ""
    assert provider.last_usage is None


def test_openai_vision_sends_base64_data_url():
    provider, client, _ = _openai_provider()
    client.chat.completions.create.return_value = _openai_response("설명")

    out = provider.generate_vision("sys", b"\x89PNG", "image/png", "describe")

    assert out == "설명"
    content = client.chat.completions.create.call_args.kwargs["messages"][1]["content"]
    assert content[0] == {"type": "text", "text": "describe"}
    expected = "data:image/png;base64," + base64.b64encode(b"\x89PNG").decode()
    assert content[1]["image_url"]["url"] == expected


# --------------------------------------------------------- anthropic provider


def _anthropic_provider():
    anthropic_mod = MagicMock()
    with patch.dict("sys.modules", {"anthropic": anthropic_mod}):
        provider = llm.AnthropicLLMProvider("claude-x", "ak")
    return provider, anthropic_mod.Anthropic.return_value, anthropic_mod


def _anthropic_response(blocks, usage=(3, 4)):
    return SimpleNamespace(
        content=[SimpleNamespace(type=t, text=x) for t, x in blocks],
        usage=SimpleNamespace(input_tokens=usage[0], output_tokens=usage[1]) if usage else None,
    )


def test_anthropic_generate_joins_text_blocks_only_and_records_usage():
    provider, client, anthropic_mod = _anthropic_provider()
    client.messages.create.return_value = _anthropic_response(
        [("text", "하나"), ("tool_use", "IGNORED"), ("text", "둘")]
    )

    out = provider.generate("sys", [{"role": "user", "content": "q"}])

    assert out == "하나둘"
    anthropic_mod.Anthropic.assert_called_once_with(api_key="ak")
    kwargs = client.messages.create.call_args.kwargs
    assert kwargs["system"] == "sys" and kwargs["max_tokens"] == 1024
    assert provider.last_usage == {"input_tokens": 3, "output_tokens": 4}


def test_anthropic_generate_without_usage_keeps_last_usage_none():
    provider, client, _ = _anthropic_provider()
    client.messages.create.return_value = _anthropic_response([("text", "x")], usage=None)

    provider.generate("s", [])

    assert provider.last_usage is None


def test_anthropic_vision_builds_image_source_block():
    provider, client, _ = _anthropic_provider()
    client.messages.create.return_value = _anthropic_response([("text", "그림 설명")])

    out = provider.generate_vision("sys", b"jpg", "image/jpeg", "prompt")

    assert out == "그림 설명"
    content = client.messages.create.call_args.kwargs["messages"][0]["content"]
    assert content[0]["source"] == {
        "type": "base64", "media_type": "image/jpeg", "data": base64.b64encode(b"jpg").decode(),
    }
    assert content[1] == {"type": "text", "text": "prompt"}


# -------------------------------------------------------------- registry/cost


@pytest.mark.parametrize(
    "model,inp,out,expected",
    [
        ("gpt-4o-mini", 1_000_000, 1_000_000, 0.75),
        ("gpt-4o", 1000, 500, 0.0075),
        ("claude-3-5-haiku", 0, 0, 0.0),
        ("qwen2.5-3b", 5000, 5000, 0.0),  # local models are free
        ("unknown-model", 1, 1, 0.0),
    ],
)
def test_estimate_cost_usd(model, inp, out, expected):
    assert llm.estimate_cost_usd(model, inp, out) == pytest.approx(expected)


def test_get_llm_provider_unknown_model_raises():
    with pytest.raises(ValueError, match="Unknown LLM model"):
        llm.get_llm_provider("nope")


def test_get_llm_provider_caches_local_model_instances():
    created = []

    class FakeServer:
        def __init__(self, model_tag, disable_thinking=False):
            created.append(model_tag)

    with patch.dict(llm._local_provider_cache, {}, clear=True), \
         patch.object(llm, "LLMServerProvider", FakeServer):
        first = llm.get_llm_provider("qwen2.5-3b")
        second = llm.get_llm_provider("qwen2.5-3b")

    assert first is second
    assert created == ["qwen2.5:3b-instruct-q4_K_M"]


@pytest.mark.parametrize(
    "model,message", [("gpt-4o", "OpenAI API 키"), ("claude-3-5-sonnet", "Anthropic API 키")]
)
def test_get_llm_provider_cloud_requires_api_key(model, message):
    with pytest.raises(ValueError, match=message):
        llm.get_llm_provider(model)


def test_get_llm_provider_builds_cloud_providers_with_registry_repo_ids():
    with patch.object(llm, "OpenAILLMProvider", return_value="OAI") as oai, \
         patch.object(llm, "AnthropicLLMProvider", return_value="ANT") as ant:
        assert llm.get_llm_provider("gpt-4o-mini", api_key="k1") == "OAI"
        assert llm.get_llm_provider("claude-3-5-haiku", api_key="k2") == "ANT"

    oai.assert_called_once_with("gpt-4o-mini", "k1")
    ant.assert_called_once_with("claude-3-5-haiku-20241022", "k2")


def test_get_llm_provider_unsupported_backend_raises():
    registry = {"x": {"repo_id": "r", "backend": "mystery", "label": "l"}}
    with patch.object(llm, "LLM_MODEL_REGISTRY", registry):
        with pytest.raises(ValueError, match="Unsupported LLM backend"):
            llm.get_llm_provider("x")


# -- Qwen3.5(2026-12-02): 생각 모드를 끈다 -------------------------------------------------

def test_thinking_models_are_asked_not_to_think():
    calls = []
    transport = httpx.MockTransport(lambda req: calls.append(req) or _chat_reply("답"))
    provider = llm.LLMServerProvider("qwen3.5:4b", transport=transport, disable_thinking=True)

    provider.generate("sys", [{"role": "user", "content": "hi"}])

    assert json.loads(calls[0].content)["think"] is False


def test_models_without_thinking_get_no_think_field():
    provider, calls = _server(lambda _req: _chat_reply("답"))

    provider.generate("sys", [{"role": "user", "content": "hi"}])

    assert "think" not in json.loads(calls[0].content)


def test_qwen35_models_are_registered_with_thinking_off():
    for key, tag in (("qwen3.5-2b", "qwen3.5:2b"), ("qwen3.5-4b", "qwen3.5:4b"), ("qwen3.5-9b", "qwen3.5:9b")):
        spec = llm.LLM_MODEL_REGISTRY[key]
        assert (spec["repo_id"], spec["backend"], spec.get("disable_thinking")) == (tag, "local", True)


def test_leftover_think_block_is_removed_from_the_answer():
    provider, _ = _server(lambda _req: _chat_reply("<think>\n고민\n</think>\n\n최종 답입니다"))

    assert provider.generate("sys", [{"role": "user", "content": "hi"}]) == "최종 답입니다"
