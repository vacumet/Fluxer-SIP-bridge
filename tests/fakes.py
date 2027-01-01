"""Fake Fluxer gateway and fake LiveKit room for the tests."""
import asyncio
import json

import numpy as np
from aiohttp import web
from websockets.asyncio.server import serve

from bridge.audio import FRAME_SAMPLES, RATE


class FakeGateway:
    """Follows the gateway documentation in fluxer_docs for what the bridge uses."""

    def __init__(self):
        self.identifies, self.resumes, self.voice = [], [], []
        self.ws = None
        self.error = None
        self.connections = 0
        self.seq = 0
        self.posts, self.files, self.http_errors, self.attachments = [], [], [], {}

    async def start_api(self):
        """The part of the HTTP API that the bridge uses. Returns the instance URL."""
        async def discovery(request):
            base = f"http://{request.host}"
            return web.json_response({"endpoints": {
                "gateway": self.url, "api": f"{base}/private", "api_public": f"{base}/api"}})

        async def create_message(request):
            assert request.headers["Authorization"] == "Bot t"
            if self.http_errors:
                status = self.http_errors.pop(0)
                return web.json_response({}, status=status, headers={"Retry-After": "1"})
            if request.content_type == "multipart/form-data":
                form = await request.post()
                body = json.loads(form["payload_json"])
                names = [a["filename"] for a in body["attachments"]]
                fields = [form[f"files[{a['id']}]"] for a in body["attachments"]]
                assert names == [f.filename for f in fields]
                self.files.append([f.file.read() for f in fields])
            else:
                body = await request.json()
            self.posts.append((request.match_info["channel"], body))
            return web.json_response({"id": "1"})

        async def attachment(request):
            return web.Response(body=self.attachments[request.match_info["name"]])

        app = web.Application(client_max_size=50 * 1024 * 1024)
        app.router.add_get("/files/{name}", attachment)
        app.router.add_get("/.well-known/fluxer", discovery)
        app.router.add_post("/api/v1/channels/{channel}/messages", create_message)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.http = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
        return self.http

    @property
    def texts(self):
        return [body["content"] for _, body in self.posts]

    async def say(self, text, channel="20", bot=False, roles=(), files=()):
        await self.dispatch("MESSAGE_CREATE", {
            "channel_id": channel, "guild_id": "10", "content": text,
            "author": {"id": "5", "bot": bot}, "member": {"roles": list(roles)},
            "attachments": [{"filename": n, "url": f"{self.http}/files/{n}"} for n in files]})

    async def start(self):
        self.server = await serve(self._client, "127.0.0.1", 0)
        self.url = f"ws://127.0.0.1:{self.server.sockets[0].getsockname()[1]}/"
        return self.url

    async def dispatch(self, name, data):
        self.seq += 1
        await self.ws.send(json.dumps({"op": 0, "t": name, "s": self.seq, "d": data}))

    async def grant(self, connection_id, channel="20"):
        await self.dispatch("VOICE_SERVER_UPDATE", {
            "token": "tok", "endpoint": "ws://livekit", "guild_id": "10",
            "channel_id": channel, "connection_id": connection_id, "e2ee_key": "key",
        })

    async def _client(self, ws):
        assert "v=1" in ws.request.path
        self.ws = ws
        await ws.send(json.dumps({"op": 10, "d": {"heartbeat_interval": 500}}))
        async for raw in ws:
            msg = json.loads(raw)
            op, d = msg["op"], msg["d"]
            if op == 1:
                await ws.send(json.dumps({"op": 11}))
            elif op == 2:
                self.identifies.append(d)
                self.seq = 0
                await self.dispatch("READY", {"session_id": "s1", "user": {"id": "99", "username": "sip"}})
            elif op == 6:
                self.resumes.append(d)
                await self.dispatch("RESUMED", {})
            elif op == 4:
                self.voice.append(d)
                if self.error:
                    await ws.send(json.dumps({"op": 12, "d": self.error}))
                elif d["channel_id"]:
                    self.connections += 1
                    await self.grant(f"c{self.connections}")


class FakeRoom:
    """Plays a tone into the channel and stores what the bridge sends there."""

    instances = []
    tone = 440

    def __init__(self, mixer, uplink, on_lost):
        self.mixer, self.uplink, self.on_lost = mixer, uplink, on_lost
        self.sent, self.closed, self.args = bytearray(), False, None
        self.tasks = []
        FakeRoom.instances.append(self)

    async def connect(self, endpoint, token, e2ee_key):
        self.args = (endpoint, token, e2ee_key)
        self.tasks = [asyncio.create_task(self._play()), asyncio.create_task(self._record())]

    async def _play(self):
        loop, n = asyncio.get_running_loop(), 0
        start = loop.time()
        while True:
            t = np.arange(n * FRAME_SAMPLES, (n + 1) * FRAME_SAMPLES) / RATE
            self.mixer.push("user", (8000 * np.sin(2 * np.pi * self.tone * t)).astype("<i2").tobytes())
            n += 1
            await asyncio.sleep(max(0, start + n * 0.02 - loop.time()))

    async def _record(self):
        while True:
            self.sent += await self.uplink.get()

    async def close(self):
        self.closed = True
        for t in self.tasks:
            t.cancel()
        self.mixer.clear()


def level(pcm, rate, freq):
    """The amplitude of the tone, scaled so that a pure sine gives its own amplitude."""
    x = np.frombuffer(bytes(pcm), dtype="<i2").astype(float)
    if len(x) < rate // 2:
        return 0.0
    t = np.arange(len(x)) / rate
    return 2 * abs(np.mean(x * np.hanning(len(x)) * 2 * np.exp(-2j * np.pi * freq * t)))
