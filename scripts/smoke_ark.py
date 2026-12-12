"""Send two real requests through the gateway to the configured Ark model."""

import asyncio
import base64
import io
import json

import httpx
from PIL import Image

from app.config import Settings
from app.main import create_app


def image_part(color: str) -> dict:
    data = io.BytesIO()
    Image.new("RGB", (128, 128), color).save(data, "PNG")
    encoded = base64.b64encode(data.getvalue()).decode("ascii")
    return {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{encoded}"}}


async def smoke(settings: Settings) -> None:
    app = create_app(settings)
    cases = [
        ("text", "Reply with the word OK only.", None),
        ("multi_image_json", [
            {"type": "text", "text": 'Identify the dominant colors, in order. Return a JSON object with a "colors" list using English words.'},
            image_part("red"),
            image_part("blue"),
        ], {"type": "json_object"}),
    ]
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://gateway") as client:
            for name, content, response_format in cases:
                request = {
                    "model": "doubao-official-only",
                    "messages": [{"role": "user", "content": content}],
                    "response_format": response_format,
                }
                response = await client.post(
                    "/v1/chat/completions", json=request,
                    headers={"Authorization": f"Bearer {settings.api_keys[0]}"},
                )
                request_id = response.headers.get("X-Request-ID", "-")
                if response.status_code != 200:
                    code = response.json().get("error", {}).get("code", "unknown")
                    raise SystemExit(f"{name} failed: HTTP {response.status_code}, {code}, request_id={request_id}")
                if response.headers.get("X-Gateway-Upstream") != "l2_official":
                    raise SystemExit(f"{name} reached the wrong upstream, request_id={request_id}")
                answer = response.json()["choices"][0]["message"]["content"]
                valid = (
                    json.loads(answer).get("colors") == ["red", "blue"]
                    if response_format else answer.strip().upper() == "OK"
                )
                if not valid:
                    raise SystemExit(f"{name} failed content verification, request_id={request_id}")
                elapsed = response.headers.get("X-Gateway-Latency-Ms", "-")
                print(f"{name} passed: request_id={request_id}, {elapsed} ms")


if __name__ == "__main__":
    try:
        configuration = Settings.from_env()
    except ValueError as error:
        raise SystemExit(str(error)) from None
    if not configuration.l2_active:
        raise SystemExit("Enable L2_FALLBACK_ENABLED and configure L2_API_KEY and L2_MODEL before running the live smoke test.")
    asyncio.run(smoke(configuration))
