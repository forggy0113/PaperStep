"""Run `uv run check_api.py` in a terminal to test a trusted Chat Completions API."""

import asyncio
import base64
import getpass
from io import BytesIO
import os
import random
import re
from typing import Literal, get_args
import warnings

import httpx
from PIL import Image, ImageDraw
from pydantic import BaseModel, ConfigDict

Color = Literal["red", "green", "blue"]
Shape = Literal["circle", "square"]


class Picture(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    number: int
    color: Color
    shape: Shape


def challenge():
    answer = Picture(number=random.randint(100, 999), color=random.choice(get_args(Color)),
                     shape=random.choice(get_args(Shape)))
    image = Image.new("RGB", (256, 320), "white")
    draw = ImageDraw.Draw(image)
    shape = draw.ellipse if answer.shape == "circle" else draw.rectangle
    shape((36, 16, 220, 200), fill=answer.color)
    draw.text((128, 254), str(answer.number), anchor="mm", fill="black", font_size=80)
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return answer, "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def settings():
    base = input("API Base URL（不含金鑰，例如 https://example.org/v1）：").strip()
    url = httpx.URL(base)
    if not url.host or url.userinfo or any(c in base for c in "?#\\"):
        raise httpx.InvalidURL("Invalid base URL")
    if url.scheme != "https":
        if not re.match(r"http://(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]+)?(?:/|$)", base, re.I | re.ASCII):
            raise httpx.InvalidURL("HTTP requires an explicit loopback host")
        # Pin localhost to loopback instead of relying on DNS or the hosts file.
        if url.host == "localhost":
            url = url.copy_with(host="127.0.0.1")
    model = input("模型名稱：").strip()
    if not model:
        raise ValueError
    consent = input("向指定服務傳送金鑰、模型名稱、合成文字與 PNG，最多 2 次，費用自付。同意？[y/N] ")
    if consent.strip().lower() != "y":
        raise EOFError
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        key = getpass.getpass("API 金鑰（不顯示）：").strip()
    if not key or not key.isascii() or not key.isprintable():
        raise ValueError
    return url, model, key


async def main(transport=None):
    try:
        url, model, key = settings()
    except (EOFError, KeyboardInterrupt):
        print("已取消，未送出。")
        return 1
    except httpx.InvalidURL:
        print("設定：FAIL，請用 HTTPS，不含帳密、查詢或片段。HTTP 僅限 localhost、127.0.0.1 或 [::1]。")
        return 1
    except (ValueError, OSError, getpass.GetPassWarning):
        print("設定：FAIL，請在支援隱藏輸入的終端機填寫有效模型和金鑰。")
        return 1

    # Disable inherited SDK logging, credentials and extra headers in this CLI process.
    for name in ("OPENAI_LOG", "OPENAI_CUSTOM_HEADERS", "AZURE_OPENAI_AD_TOKEN"):
        os.environ[name] = ""
    import openai

    async def ask(content):
        async with asyncio.timeout(120):
            response = await client.chat.completions.with_raw_response.create(
                model=model, messages=[{"role": "user", "content": content}]
            )
        # A successful HTTP response does not guarantee a usable completion.
        checks["連線"] = "PASS"
        checks[stage] = "FAIL"
        choice = response.parse().choices[0]
        text = choice.message.content
        if choice.finish_reason != "stop" or not isinstance(text, str) or not text.strip():
            raise ValueError
        return text.strip()

    checks = {"連線": "FAIL", "文字": "SKIP", "圖片": "SKIP", "結構化輸出": "SKIP"}
    stage = "文字"
    try:
        async with openai.AsyncOpenAI(
            base_url=url, api_key=key, admin_api_key="", organization="", project="", webhook_secret="",
            http_client=httpx.AsyncClient(transport=transport, follow_redirects=False, trust_env=False),
            max_retries=0, timeout=120,
        ) as client:
            text = await ask("What is 80 + 17? Reply with the digits only.")
            if text == "97":
                checks["文字"] = "PASS"
            stage = "圖片"
            checks["圖片"] = "FAIL"
            answer, png = challenge()
            result = await ask([
                {"type": "text", "text": "Read the image. Output only a JSON object with exactly three keys: "
                 "number (integer), color (red, green or blue), shape (circle or square)."},
                {"type": "image_url", "image_url": {"url": png}},
            ])
            checks["結構化輸出"] = "FAIL"
            actual = Picture.model_validate_json(result)
            checks["結構化輸出"] = "PASS"
            if actual == answer:
                checks["圖片"] = "PASS"
    except (TimeoutError, openai.APITimeoutError):
        print(f"{stage}請求逾時。")
    except openai.APIConnectionError:
        print(f"{stage}請求連線失敗，請檢查網路、網址與 TLS 憑證。")
    except openai.APIStatusError as exc:
        status = exc.status_code
        reason = {401: "認證失敗", 403: "權限不足", 429: "請求過多或額度不足"}.get(status, "請求未成功")
        if 300 <= status < 400:
            reason = "已拒絕重新導向"
        print(f"{stage}請求 HTTP {status}：{reason}。")
    except Exception:
        # Never display untrusted SDK exceptions, validation inputs or response bodies.
        print(f"{stage}檢查失敗，無法取得或驗證完整回覆。")
    if checks["圖片"] == "SKIP":
        print("未取得有效文字回覆，後續項目未測。")
    elif checks["結構化輸出"] == "FAIL":
        print("未取得合規 JSON，無法核對圖中內容。")
    for label, status in checks.items():
        print(f"{label}：{status}")
    return 0 if all(status == "PASS" for status in checks.values()) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
