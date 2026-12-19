"""Run via exec in the disposable Chat container after E2E, with an owner JWT on stdin.

Start a second independent ASGI process next to the first one, bound to loopback.
One test message is written to the first non-archived ticket in the QA database.
"""

import asyncio
import json
import sys
from contextlib import suppress
from uuid import uuid4

import httpx
import uvicorn
from websockets.asyncio.client import connect
from yafd_chat.infrastructure.config import Settings
from yafd_chat.main import create_app


async def run(token: str) -> None:
    config = Settings()
    if config.upstream_url != "http://tickets:8000" or not token:
        raise ValueError("Use the disposable Compose environment and provide an access token")
    headers = {"Authorization": "Bearer " + token}
    server = uvicorn.Server(
        uvicorn.Config(
            create_app(config),
            host="127.0.0.1",
            port=8011,
            ws="wsproto",
            ws_max_size=1048576,
            access_log=False,
            log_level="warning",
        )
    )
    task = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(15):
            while not server.started:
                if task.done():
                    await task
                    raise RuntimeError("Probe instance did not start")
                await asyncio.sleep(0.1)
        async with httpx.AsyncClient(headers=headers, trust_env=False) as http:
            keys = await http.get(config.jwks_url)
            keys.raise_for_status()
            if [key["kid"] for key in keys.json()["keys"]] != ["qa-1"]:
                raise ValueError("This test requires the disposable QA key")
            tickets = await http.get(config.upstream_url + "/tickets")
            tickets.raise_for_status()
            for item in tickets.json():
                path = "/tickets/" + item["id"]
                response = await http.post(
                    config.upstream_url + "/internal/v1" + path + "/chat-access",
                    headers={"X-Chat-Secret": config.service_secret.get_secret_value()},
                    json={"action": "write"},
                )
                if response.status_code == 200:
                    break
            else:
                raise RuntimeError("No writable ticket for probe")
            async with (
                connect("ws://127.0.0.1:8000" + path + "/ws", additional_headers=headers) as a,
                connect("ws://127.0.0.1:8011" + path + "/ws", additional_headers=headers) as b,
            ):
                marker = str(uuid4())
                await a.send(json.dumps({"content": marker}))
                saved = json.loads(await asyncio.wait_for(a.recv(), 6))
                assert saved["content"] == marker
                second = await http.get("http://127.0.0.1:8011" + path + "/messages?limit=100")
                second.raise_for_status()
                assert saved["id"] in {message["id"] for message in second.json()}
                print("PASS committed message visible via HTTP on instance B")
                with suppress(TimeoutError):
                    await asyncio.wait_for(b.recv(), 2)
                    raise AssertionError("Unexpected cross-process broadcast")
                print("LIMIT instance B received no WS frame from instance A in 2 seconds")
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 10)


if __name__ == "__main__":
    asyncio.run(run(sys.stdin.readline().strip()))
