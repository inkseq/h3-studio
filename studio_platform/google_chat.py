"""Google AI Studio text adapter. No GPU, tools, retries, or credential copies."""

from __future__ import annotations

import base64
import sys
import time
from pathlib import Path

import httpx

from .llm_tracing import clip, digest, generation, usage as traced_usage
from .prompt_files import text as prompt_text

ORIGIN = "https://generativelanguage.googleapis.com"
PROFILE = "gemini--user-supplied"
# One story turn carries a whole script or all of a long story's cards: up to 20,000 + 30,000
# characters in one message, plus the instruction and recent history.
MAX_MESSAGE_CHARS = 60000
# The story assistant's rules plus the script rules (#1115) run to about 6.7k characters.
MAX_INSTRUCTION_CHARS = 9000
MAX_TOTAL_CHARS = 100000
# Photos the person attached to the latest message (#726): bounded previews only.
MAX_IMAGES = 4
MAX_IMAGE_BYTES = 1024 * 1024
IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp"}
MODELS = {"gemma-4-31b-it": "Gemma 4 31B IT", "gemini-3.8-flash": "Gemini 3.8 Flash"}
DEFAULT_INSTRUCTION = prompt_text("quick_chat_default")


class ChatError(Exception):
    def __init__(self, code, message, http_status=502):
        self.code, self.message, self.http_status = code, message, http_status
        super().__init__(code)


def central_config():
    import os

    root = Path(
        os.environ.get("AI_REGISTRY_ROOT", r"C:\Users\danmo\Desktop\AI-Registry")
    )
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from api_registry import load_api

    return load_api("gemini", profile=PROFILE)


def payload(
    model,
    messages,
    instruction=DEFAULT_INSTRUCTION,
    max_tokens=2048,
    json_mode=False,
    thinking=None,
):
    if not isinstance(model, str) or model not in MODELS:
        raise ChatError("model_not_allowed", "请选择已接入的两个模型之一。", 422)
    if not isinstance(messages, list) or not 1 <= len(messages) <= 40:
        raise ChatError("history_limit", "每个模型最多保留20轮，请另开一次对话。", 422)
    if not isinstance(instruction, str) or len(instruction) > MAX_INSTRUCTION_CHARS:
        raise ChatError(
            "invalid_instruction", f"助手指令不能超过{MAX_INSTRUCTION_CHARS}字。", 422
        )
    if type(max_tokens) is not int or not 64 <= max_tokens <= 16384:
        raise ChatError("output_limit", "输出上限必须在64–16384 tokens之间。", 422)
    contents = []
    total = len(instruction)
    for index, message in enumerate(messages):
        expected = "user" if index % 2 == 0 else "model"
        if (
            not isinstance(message, dict)
            or set(message) - {"images"} != {"role", "text"}
            or message.get("role") != expected
            or not isinstance(message.get("text"), str)
            or not message["text"].strip()
            or len(message["text"]) > MAX_MESSAGE_CHARS
        ):
            raise ChatError(
                "invalid_history",
                f"对话需从用户开始并按用户、助手交替，单条最多{MAX_MESSAGE_CHARS}字。",
                422,
            )
        total += len(message["text"])
        parts = [{"text": message["text"]}]
        if "images" in message:
            parts += _image_parts(
                model, message["images"], last=index == len(messages) - 1
            )
        contents.append({"role": expected, "parts": parts})
    if contents[-1]["role"] != "user" or total > MAX_TOTAL_CHARS:
        raise ChatError(
            "history_limit",
            f"请以用户消息结束；上下文总量最多{MAX_TOTAL_CHARS}字，超限请新建对话。",
            422,
        )
    # Both models receive the same user-role preamble. Do not assume Gemma
    # accepts Gemini's systemInstruction parameter.
    if instruction.strip():
        contents[0]["parts"].insert(
            0, {"text": "【创作助手工作约定】\n" + instruction + "\n【用户对话】"}
        )
    config = {"maxOutputTokens": max_tokens}
    if json_mode:
        # Gemini JSON mode: the reply is guaranteed to be valid JSON; the prompt defines
        # its shape. (A strict response schema degraded story-chat plans in real tests.)
        if not model.startswith("gemini"):
            raise ChatError("json_mode_not_supported", "该模型不支持JSON输出。", 422)
        config["responseMimeType"] = "application/json"
    if thinking:
        config["thinkingConfig"] = {"thinkingLevel": thinking}
    return {"contents": contents, "generationConfig": config}


# Gemini returns what it wrote before a policy stop (SAFETY, PROHIBITED_CONTENT,
# RECITATION, ...): a fragment, never an answer. Staging, 2026-11-19: an innocent
# story idea ended PROHIBITED_CONTENT 98 tokens into its JSON plan, and the same
# request completed on the next run. MAX_TOKENS is the caller's own limit.
_ANSWERED = frozenset({"STOP", "MAX_TOKENS", None})


def _answered(text, candidate):
    if not text.strip() or candidate.get("finishReason") not in _ANSWERED:
        raise ChatError(
            "empty_or_blocked",
            "没有收到可展示的文本，可能被拦截或输出额度耗尽；没有自动重试。",
        )


def _image_parts(model, images, last):
    """Inline pictures for the latest user message only; never history."""
    if (
        not last
        or not model.startswith("gemini")
        or not isinstance(images, list)
        or not 1 <= len(images) <= MAX_IMAGES
        or any(
            not isinstance(item, dict)
            or set(item) != {"mime", "data"}
            or item["mime"] not in IMAGE_TYPES
            or not isinstance(item["data"], bytes)
            or not 0 < len(item["data"]) <= MAX_IMAGE_BYTES
            for item in images
        )
    ):
        raise ChatError(
            "invalid_images",
            f"每条消息最多附{MAX_IMAGES}张图片，且只随最新一条发送。",
            422,
        )
    return [
        {
            "inlineData": {
                "mimeType": item["mime"],
                "data": base64.b64encode(item["data"]).decode("ascii"),
            }
        }
        for item in images
    ]


class GoogleChatClient:
    def __init__(self, loader=central_config, transport=None, *, timeout=None):
        self.loader, self.transport = loader, transport
        self.timeout = timeout or httpx.Timeout(120, connect=15)

    def _request(self, method, path, body=None):
        try:
            config = self.loader()
            if config.base_url != ORIGIN or not config.api_key:
                raise ChatError(
                    "profile_mismatch", "中央Google配置端点或凭据不匹配。", 503
                )
            with httpx.Client(
                base_url=ORIGIN,
                headers={"x-goog-api-key": config.api_key},
                timeout=self.timeout,
                follow_redirects=False,
                transport=self.transport,
            ) as client:
                response = client.request(method, path, json=body)
        except ChatError:
            raise
        except httpx.TimeoutException:
            raise ChatError(
                "upstream_timeout",
                "Google响应超时，调用可能已执行并计费；没有自动重发。",
            ) from None
        except Exception:
            raise ChatError(
                "connection_failed",
                "无法完成Google连接，请检查中央配置或网络；没有自动重发。",
                503,
            ) from None
        if response.status_code != 200:
            code = response.status_code
            messages = {
                400: "Google拒绝了当前参数。",
                401: "Google凭据未获授权。",
                403: "Google拒绝访问，请检查该Key的权限及地区设置。",
                404: "Google未提供这个准确的模型ID。",
                429: "Google额度或速率限制，请稍后再试。",
            }
            raise ChatError(
                "google_http_" + str(code),
                messages.get(code, "Google服务暂时未完成请求。"),
                502,
            )
        try:
            return response.json()
        except Exception:
            raise ChatError(
                "invalid_response", "Google返回了无法解析的响应。"
            ) from None

    def models(self):
        result = []
        for model, label in MODELS.items():
            try:
                data = self._request("GET", "/v1beta/models/" + model)
                available = data.get(
                    "name"
                ) == "models/" + model and "generateContent" in data.get(
                    "supportedGenerationMethods", []
                )
                result.append(
                    {
                        "id": model,
                        "label": label,
                        "catalog_available": available,
                        "input_token_limit": data.get("inputTokenLimit"),
                        "output_token_limit": data.get("outputTokenLimit"),
                    }
                )
            except ChatError as error:
                result.append(
                    {
                        "id": model,
                        "label": label,
                        "catalog_available": False,
                        "error": error.code,
                        "message": error.message,
                    }
                )
        return result

    def generate(
        self,
        model,
        messages,
        instruction=DEFAULT_INSTRUCTION,
        max_tokens=2048,
        json_mode=False,
        thinking=None,
    ):
        body = payload(model, messages, instruction, max_tokens, json_mode, thinking)
        with generation(
            "gemini-generate",
            model=model,
            input=clip(messages[-1]["text"]),
            model_parameters={
                "max_tokens": max_tokens,
                "json_mode": json_mode,
                "thinking": thinking,
            },
            metadata={
                "instruction": digest(instruction),
                "turns": len(messages),
                # Picture bytes never enter the trace; only how many were sent.
                "images": len(messages[-1].get("images") or []),
            },
        ) as traced:
            result = self._generate(model, body)
            usage = result["usage"]
            traced.update(
                output=clip(result["text"]),
                usage_details=traced_usage(
                    usage.get("promptTokenCount", 0),
                    usage.get("candidatesTokenCount", 0)
                    + usage.get("thoughtsTokenCount", 0),
                    usage.get("cachedContentTokenCount", 0),
                ),
                metadata={"finish_reason": result["finish_reason"]},
            )
        return result

    def generate_stream(
        self,
        model,
        messages,
        instruction=DEFAULT_INSTRUCTION,
        max_tokens=2048,
        json_mode=False,
        thinking=None,
        on_text=None,
        deadline=None,
    ):
        """Same result as generate(); on_text(text_so_far) is called as it arrives.

        `deadline` (time.monotonic()) ends a stream still writing past it (#1186).
        """
        body = payload(model, messages, instruction, max_tokens, json_mode, thinking)
        with generation(
            "gemini-generate",
            model=model,
            input=clip(messages[-1]["text"]),
            model_parameters={
                "max_tokens": max_tokens,
                "json_mode": json_mode,
                "thinking": thinking,
                "stream": True,
            },
            metadata={"instruction": digest(instruction), "turns": len(messages)},
        ) as traced:
            result = self._generate_stream(model, body, on_text, deadline)
            usage = result["usage"]
            traced.update(
                output=clip(result["text"]),
                usage_details=traced_usage(
                    usage.get("promptTokenCount", 0),
                    usage.get("candidatesTokenCount", 0)
                    + usage.get("thoughtsTokenCount", 0),
                    usage.get("cachedContentTokenCount", 0),
                ),
                metadata={"finish_reason": result["finish_reason"]},
            )
        return result

    def _generate_stream(self, model, body, on_text, deadline=None):
        import json

        started = time.monotonic()
        text, last = "", {}
        try:
            config = self.loader()
            if config.base_url != ORIGIN or not config.api_key:
                raise ChatError(
                    "profile_mismatch", "中央Google配置端点或凭据不匹配。", 503
                )
            with httpx.Client(
                base_url=ORIGIN,
                headers={"x-goog-api-key": config.api_key},
                timeout=self.timeout,
                follow_redirects=False,
                transport=self.transport,
            ) as client:
                with client.stream(
                    "POST",
                    "/v1beta/models/" + model + ":streamGenerateContent",
                    params={"alt": "sse"},
                    json=body,
                ) as response:
                    if response.status_code != 200:
                        raise ChatError(
                            "google_http_" + str(response.status_code),
                            "Google服务暂时未完成请求。",
                            502,
                        )
                    for line in response.iter_lines():
                        if deadline is not None and time.monotonic() > deadline:
                            # The read timeout is per read; this bounds the whole answer.
                            raise ChatError(
                                "upstream_timeout",
                                "Google回答超过总时限，已停止；没有自动重发。",
                            )
                        if not line.startswith("data:"):
                            continue
                        try:
                            chunk = json.loads(line[5:].strip())
                        except ValueError:
                            raise ChatError(
                                "invalid_response", "Google返回了无法解析的响应。"
                            ) from None
                        last = chunk
                        candidates = chunk.get("candidates") or [{}]
                        parts = candidates[0].get("content", {}).get("parts", [])
                        added = "".join(
                            p["text"]
                            for p in parts
                            if isinstance(p.get("text"), str) and not p.get("thought")
                        )
                        if added:
                            text += added
                            if on_text is not None:
                                on_text(text)
        except ChatError:
            raise
        except httpx.TimeoutException:
            raise ChatError(
                "upstream_timeout",
                "Google响应超时，调用可能已执行并计费；没有自动重发。",
            ) from None
        except Exception:
            raise ChatError(
                "connection_failed",
                "无法完成Google连接，请检查中央配置或网络；没有自动重发。",
                503,
            ) from None
        candidate = (last.get("candidates") or [{}])[0]
        _answered(text, candidate)
        usage = last.get("usageMetadata", {})
        return {
            "model": model,
            "reported_model_version": last.get("modelVersion"),
            "text": text,
            "finish_reason": candidate.get("finishReason"),
            "elapsed_seconds": round(time.monotonic() - started, 2),
            "usage": {
                k: usage[k]
                for k in (
                    "promptTokenCount",
                    "candidatesTokenCount",
                    "thoughtsTokenCount",
                    "cachedContentTokenCount",
                    "totalTokenCount",
                )
                if k in usage
            },
        }

    def _generate(self, model, body):
        started = time.monotonic()
        data = self._request(
            "POST", "/v1beta/models/" + model + ":generateContent", body
        )
        candidates = data.get("candidates", [])
        candidate = candidates[0] if candidates else {}
        parts = candidate.get("content", {}).get("parts", [])
        # Gemini 3 splits one answer across parts mid-word; they join with nothing.
        text = "".join(
            p["text"]
            for p in parts
            if isinstance(p.get("text"), str) and not p.get("thought")
        )
        _answered(text, candidate)
        usage = data.get("usageMetadata", {})
        return {
            "model": model,
            "reported_model_version": data.get("modelVersion"),
            "text": text,
            "finish_reason": candidate.get("finishReason"),
            "elapsed_seconds": round(time.monotonic() - started, 2),
            "usage": {
                k: usage[k]
                for k in (
                    "promptTokenCount",
                    "candidatesTokenCount",
                    "thoughtsTokenCount",
                    "cachedContentTokenCount",
                    "totalTokenCount",
                )
                if k in usage
            },
        }
