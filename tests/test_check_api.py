"""Offline CLI checks: no live endpoint, credentials or documents."""

import asyncio
import base64
from contextlib import redirect_stderr, redirect_stdout
from io import BytesIO, StringIO
import json
import unittest
from unittest.mock import patch

import httpx
from PIL import Image

from check_api import main


def reply(content, finish="stop"):
    return httpx.Response(200, json={"choices": [
        {"finish_reason": finish, "message": {"role": "assistant", "content": content}}
    ]})


class CheckAPI(unittest.TestCase):
    def run_cli(self, *responses, url="https://unit.invalid/v1", consent="y"):
        requests = []
        output = StringIO()

        def handler(request):
            requests.append(request)
            result = responses[len(requests) - 1]
            if isinstance(result, Exception):
                raise result
            return result

        with (
            patch("builtins.input", side_effect=[url, "demo", consent]),
            patch("getpass.getpass", return_value="private-key") as get_key,
            patch("random.randint", return_value=572),
            patch("random.choice", side_effect=["red", "circle"]),
            redirect_stdout(output), redirect_stderr(output),
        ):
            code = asyncio.run(main(httpx.MockTransport(handler)))
        if not responses:
            get_key.assert_not_called()
        log = output.getvalue()
        for secret in ("private-key", "private-reply", "unit.invalid", "572"):
            self.assertNotIn(secret, log)
        return code, log, requests

    def test_two_requests_one_model_and_real_png(self):
        code, log, requests = self.run_cli(reply("97"), reply('{"number":572,"color":"red","shape":"circle"}'))
        self.assertEqual(code, 0, log)
        for label in ("連線", "文字", "圖片", "結構化輸出"):
            self.assertIn(f"{label}：PASS", log)
        self.assertEqual(len(requests), 2)
        for request in requests:
            self.assertEqual(request.url, "https://unit.invalid/v1/chat/completions")
            self.assertEqual(request.headers["authorization"], "Bearer private-key")
            self.assertEqual(json.loads(request.content)["model"], "demo")
        parts = json.loads(requests[1].content)["messages"][0]["content"]
        self.assertNotIn("572", parts[0]["text"])
        prefix, data = parts[1]["image_url"]["url"].split(",")
        self.assertEqual(prefix, "data:image/png;base64")
        with Image.open(BytesIO(base64.b64decode(data, validate=True))) as image:
            self.assertEqual(image.format, "PNG")
            self.assertEqual(image.getpixel((image.width // 2, 40)), (255, 0, 0))
            self.assertIn((0, 0, 0), [rgb for _, rgb in image.getcolors(1024)])

    def test_wrong_answers_differ_from_invalid_json(self):
        code, log, _ = self.run_cli(reply("private-reply"), reply('{"number":573,"color":"red","shape":"circle"}'))
        self.assertNotEqual(code, 0)
        self.assertIn("文字：FAIL", log)
        self.assertIn("圖片：FAIL", log)
        self.assertIn("結構化輸出：PASS", log)
        for content in ("private-reply", '{"number":"572","color":"red","shape":"circle"}',
                        '{"number":572,"color":"red","shape":"circle","extra":1}'):
            with self.subTest(content=content):
                code, log, _ = self.run_cli(reply("97"), reply(content))
                self.assertNotEqual(code, 0)
                self.assertIn("文字：PASS", log)
                self.assertIn("圖片：FAIL", log)
                self.assertIn("結構化輸出：FAIL", log)

    def test_request_failure_stops_without_retry_or_redirect(self):
        for result, message in [
            (httpx.ConnectError("private-reply"), "連線失敗"),
            (httpx.ReadTimeout("private-reply"), "逾時"),
            (httpx.Response(401, text="private-reply"), "認證"),
            (httpx.Response(403, text="private-reply"), "權限"),
            (httpx.Response(429, text="private-reply"), "429"),
            (httpx.Response(307, headers={"Location": "https://elsewhere.invalid"}), "重新導向"),
        ]:
            with self.subTest(message=message):
                code, log, requests = self.run_cli(result)
                self.assertEqual(len(requests), 1)
                self.assertNotEqual(code, 0)
                self.assertIn(message, log)
                self.assertIn("連線：FAIL", log)
                self.assertEqual(log.count("：SKIP"), 3)

    def test_http_success_with_unusable_text_skips_image(self):
        for response in (
            httpx.Response(200, content=b""), httpx.Response(200, json={"choices": []}),
            reply(""), reply("  \n"), reply("97", finish="length"),
        ):
            with self.subTest(response=response):
                code, log, requests = self.run_cli(response)
                self.assertNotEqual(code, 0)
                self.assertEqual(len(requests), 1)
                self.assertIn("連線：PASS", log)
                self.assertIn("文字：FAIL", log)
                self.assertIn("圖片：SKIP", log)
                self.assertIn("結構化輸出：SKIP", log)

    def test_http_only_connects_to_explicit_loopback_addresses(self):
        for host, target in (("localhost", "127.0.0.1"), ("127.0.0.1", "127.0.0.1"), ("[::1]", "[::1]")):
            with self.subTest(host=host):
                code, log, requests = self.run_cli(
                    reply("97"), reply('{"number":572,"color":"red","shape":"circle"}'),
                    url=f"http://{host}:8080/v1",
                )
                self.assertEqual(code, 0, log)
                self.assertEqual(len(requests), 2)
                for request in requests:
                    self.assertEqual(request.url, f"http://{target}:8080/v1/chat/completions")

    def test_bad_endpoint_or_no_consent_never_requests_a_key(self):
        for url in (
            "http://unit.invalid", "https://user:private-key@unit.invalid/v1",
            "https://unit.invalid?token=private-key", "https://unit.invalid:private-key",
            "http://localhost.evil.invalid", "http://localhost@evil.invalid",
            "http://evil.invalid@localhost", "http://localhost:1234@evil.invalid",
            "http://localhost.", "http://ｌocalhost", "http://127.0.0.1.evil.invalid",
            "http://127.0.0.2", "http://127.1", "http://[::ffff:127.0.0.1]", "http://[::2]",
        ):
            with self.subTest(url=url):
                code, _, requests = self.run_cli(url=url)
                self.assertNotEqual(code, 0)
                self.assertFalse(requests)
        code, _, requests = self.run_cli(consent="n")
        self.assertNotEqual(code, 0)
        self.assertFalse(requests)

    def test_image_request_error_keeps_text_results(self):
        code, log, requests = self.run_cli(reply("97"), httpx.Response(400, text="private-reply"))
        self.assertEqual(len(requests), 2)
        self.assertNotEqual(code, 0)
        self.assertIn("400", log)
        self.assertIn("連線：PASS", log)
        self.assertIn("文字：PASS", log)
        self.assertIn("圖片：FAIL", log)
        self.assertIn("結構化輸出：SKIP", log)
