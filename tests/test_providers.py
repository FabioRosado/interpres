from __future__ import annotations

import json
import unittest
import urllib.error
from dataclasses import replace
from io import BytesIO
from os import environ
from unittest.mock import patch

from interpres.config import load_config
from interpres.providers import ModelProvider, ProviderCallError


class ProviderStructuredOutputTest(unittest.TestCase):
    def test_ollama_schema_and_stop_metadata_are_preserved(self):
        config = load_config()
        provider = ModelProvider(config)
        spec = config.model("structural_parser", profile="smoke")
        schema = {
            "type": "object",
            "properties": {"sentences": {"type": "array"}},
            "required": ["sentences"],
        }
        ollama_result = {
            "message": {"content": '{"sentences":[]}'},
            "done": True,
            "done_reason": "length",
            "prompt_eval_count": 100,
            "eval_count": 5200,
        }
        with patch.object(
            ModelProvider, "_post_json", return_value=ollama_result
        ) as post:
            response = provider.chat(
                spec,
                "test prompt",
                json_mode=True,
                response_schema=schema,
            )
        payload = post.call_args.args[1]
        self.assertEqual(payload["format"], schema)
        self.assertEqual(response.metadata["done_reason"], "length")
        self.assertEqual(response.metadata["eval_count"], 5200)
        self.assertEqual(response.attempts[-1]["done_reason"], "length")

    def test_openrouter_disables_reasoning_when_thinking_is_false(self):
        config = load_config()
        provider = ModelProvider(config)
        spec = config.model("prosecutor")
        openrouter_result = {
            "choices": [
                {
                    "message": {"content": '{"issues":[]}'},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 12,
            },
        }
        with patch.dict(environ, {"OPENROUTER_API_KEY": "fixture-key"}), patch(
            "interpres.providers.urllib.request.urlopen",
            return_value=BytesIO(json.dumps(openrouter_result).encode("utf-8")),
        ) as urlopen:
            response = provider.chat(
                spec,
                "test prompt",
                json_mode=True,
                response_schema={"type": "object"},
            )

        request = urlopen.call_args.args[0]
        payload = json.loads(request.data.decode("utf-8"))
        self.assertEqual(
            request.full_url, "https://openrouter.ai/api/v1/chat/completions"
        )
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.get_header("Authorization"), "Bearer fixture-key")
        self.assertEqual(payload["reasoning"], {"effort": "none"})
        self.assertEqual(payload["max_completion_tokens"], 4200)
        self.assertNotIn("max_tokens", payload)
        self.assertEqual(payload["response_format"]["type"], "json_schema")
        self.assertEqual(response.content, '{"issues":[]}')
        self.assertEqual(response.metadata["finish_reason"], "stop")

    def test_timeout_retries_primary_then_uses_configured_fallback(self):
        config = load_config()
        provider = ModelProvider(config)
        spec = config.model("prosecutor")
        calls: list[tuple[str, str]] = []

        def fake_call(current, prompt, *, json_mode, response_schema):
            calls.append((current.provider, current.model))
            if current.provider == "openrouter":
                raise TimeoutError("fixture timeout")
            return '{"status":"ok"}', {"done_reason": "stop"}

        with patch.object(provider, "_call", side_effect=fake_call):
            response = provider.chat(spec, "fixture", json_mode=True)
        self.assertTrue(response.fallback_used)
        self.assertEqual(response.used_model["provider"], "ollama")
        self.assertEqual(response.used_model["model"], "gemma3:27b")
        self.assertEqual(
            calls,
            [
                ("openrouter", "nvidia/nemotron-3-ultra-550b-a55b:free"),
                ("openrouter", "nvidia/nemotron-3-ultra-550b-a55b:free"),
                ("ollama", "gemma3:27b"),
            ],
        )
        self.assertTrue(
            any(
                attempt.get("outcome") == "fallback_triggered"
                for attempt in response.attempts
            )
        )

    def test_openrouter_http_error_fails_without_fabricating_content(self):
        config = load_config()
        provider = ModelProvider(config)
        spec = replace(config.model("prosecutor"), retries=0, fallback=None)
        error_body = json.dumps(
            {
                "error": {
                    "message": "Invalid request: response_format is not supported by this model"
                }
            }
        ).encode("utf-8")
        http_error = urllib.error.HTTPError(
            url="https://openrouter.ai/api/v1/chat/completions",
            code=400,
            msg="Bad Request",
            hdrs=None,
            fp=BytesIO(error_body),
        )

        with patch.dict(environ, {"OPENROUTER_API_KEY": "fixture-key"}), patch(
            "interpres.providers.urllib.request.urlopen", side_effect=http_error
        ):
            with self.assertRaises(ProviderCallError) as raised:
                provider.chat(spec, "test prompt", json_mode=True)

        self.assertEqual(raised.exception.category, "provider_http_error")
        self.assertEqual(raised.exception.attempts[-1]["outcome"], "failed")
        self.assertNotIn("content", raised.exception.__dict__)
        self.assertIn("response_format is not supported", str(raised.exception))

    def test_missing_openrouter_key_uses_real_local_fallback_path(self):
        config = load_config()
        provider = ModelProvider(config)
        spec = config.model("prosecutor")
        key_name = config.section("providers")["openrouter"].get(
            "api_key_env", "OPENROUTER_API_KEY"
        )
        ollama_result = {
            "message": {"content": '{"issues":[]}'},
            "done": True,
            "done_reason": "stop",
        }

        with patch.dict(environ, {key_name: ""}), patch(
            "interpres.providers.urllib.request.urlopen",
            return_value=BytesIO(json.dumps(ollama_result).encode("utf-8")),
        ) as urlopen:
            response = provider.chat(spec, "test prompt", json_mode=True)

        self.assertTrue(response.fallback_used)
        self.assertEqual(response.content, '{"issues":[]}')
        self.assertEqual(response.used_model["provider"], "ollama")
        self.assertEqual(len(urlopen.call_args_list), 1)
        fallback_request = urlopen.call_args.args[0]
        self.assertEqual(
            fallback_request.full_url,
            config.section("providers")["ollama"]["base_url"],
        )
        self.assertFalse(
            any(
                "Authorization" in call.args[0].header_items()
                for call in urlopen.call_args_list
            )
        )
        self.assertTrue(
            any(
                attempt.get("category") == "provider_unavailable"
                and attempt.get("outcome") == "fallback_triggered"
                for attempt in response.attempts
            )
        )


if __name__ == "__main__":
    unittest.main()
