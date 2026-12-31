"""Comet X (GL-RM4PE) behaviour observed on hardware (kvmd 4.82, GL firmware V1.8.1 release2).

* The streamer only runs while a /api/ws client subscribes with stream=true; with
  stream=false every /api/streamer/snapshot answers 503.
* After the subscription opens, snapshots answer 503 for ~1 s until the streamer
  has a frame.
* After a port switch the API reports "synced" at once, but snapshots show a NO VIDEO
  placeholder for ~2 s, until /api/streamer reports hdmi.signal = true.
* Port names set in the GL web UI live in /api/system/get_config (config.port_names);
  /api/switch keeps model.ports[].name empty.
"""
from __future__ import annotations

import io
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from PIL import Image

from tests.test_smoke import _load_module


def _jpeg() -> bytes:
    with io.BytesIO() as buffer:
        Image.new("RGB", (8, 8)).save(buffer, "JPEG")
        return buffer.getvalue()


class _FakeWs:
    async def send(self, _data):
        return None

    async def close(self):
        return None


class StreamSubscriptionTest(unittest.IsolatedAsyncioTestCase):
    async def test_control_socket_subscribes_to_the_stream(self):
        mod = _load_module()

        def handle(request):
            response = httpx.Response(200, json={"ok": True})
            response.headers["set-cookie"] = "auth_token=tok; Path=/"
            return response

        transport = httpx.MockTransport(handle)
        real_client = httpx.AsyncClient
        connect = AsyncMock(return_value=_FakeWs())
        for host, profile, stream in [
            ("kvm", "cometx", "true"), ("cometx", None, "true"),
            ("kvm", "comet-q", "false"), ("kvm", None, "false"),
        ]:
            creds = (f"https://{host}.example.test", "admin", "pw", profile)
            with self.subTest(host=host, profile=profile), \
                    patch.object(mod, "_load_credentials", return_value=creds), \
                    patch.object(mod.httpx, "AsyncClient", lambda **kw: real_client(transport=transport)), \
                    patch.object(mod.websockets, "connect", connect):
                await mod.kvm_connect()
                try:
                    self.assertIn(f"stream={stream}", connect.await_args.args[0])
                    self.assertEqual(connect.await_args.kwargs["close_timeout"], mod.WS_CLOSE_TIMEOUT_S)
                    self.assertEqual(mod._conn.live_snapshot_fallback, profile == "comet-q")
                finally:
                    await mod.kvm_disconnect()


class SnapshotWarmupTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.mod = _load_module()
        self.mod.SNAPSHOT_RETRY_S = 0
        self.jpeg = _jpeg()

    async def _screenshot(self, statuses, comet_q=False):
        calls = []

        def get(request):
            status = statuses[min(len(calls), len(statuses) - 1)]
            calls.append(status)
            if status == 200:
                return httpx.Response(200, content=self.jpeg, headers={"content-type": "image/jpeg"})
            return httpx.Response(status, content=b"")

        async with httpx.AsyncClient(transport=httpx.MockTransport(get)) as client:
            conn = self.mod.Connection("https://kvm.example.test", client, None, live_snapshot_fallback=comet_q, cometx=not comet_q)
            with patch.object(self.mod, "_conn", conn):
                result = await self.mod.kvm_screenshot()
        return result, calls

    async def test_waits_out_503_while_streamer_starts(self):
        result, calls = await self._screenshot([503, 503, 503, 200])
        self.assertEqual(result.data, self.jpeg)
        self.assertEqual(calls, [503, 503, 503, 200])

    async def test_full_snapshot_retries_after_preview_error(self):
        result, calls = await self._screenshot([500, 503, 200])
        self.assertEqual(result.data, self.jpeg)
        self.assertEqual(calls, [500, 503, 200])

    async def test_gives_up_after_warmup_window(self):
        self.mod.SNAPSHOT_WARMUP_S = 0
        with self.assertRaisesRegex(self.mod.ToolError, "HTTP 503"):
            await self._screenshot([503])

    async def test_other_errors_are_not_retried(self):
        with self.assertRaisesRegex(self.mod.ToolError, "HTTP 401"):
            await self._screenshot([401, 200])

    async def test_comet_q_keeps_immediate_live_fallback(self):
        capture = AsyncMock(return_value=self.jpeg)
        with patch.object(self.mod, "_capture_live_jpeg", capture):
            result, calls = await self._screenshot([503], comet_q=True)
        self.assertEqual(result.data, self.jpeg)
        self.assertEqual(calls, [503, 503])  # preview + full, no warm-up retries
        capture.assert_awaited_once()


def _switch_state(names):
    return {
        "ok": True,
        "result": {
            "summary": {"active_port": 2, "synced": True},
            "model": {"ports": [{"name": n, "unit": 0, "channel": i} for i, n in enumerate(names)]},
            "video": {"links": [True, True, True, False]},
            "usb_otg": {"links": [True, True, True, False]},
        },
    }


class VideoSignalAfterSwitchTest(unittest.IsolatedAsyncioTestCase):
    """After "synced", Comet X still shows NO VIDEO until streamer.hdmi.signal turns true (~2 s)."""

    async def asyncSetUp(self):
        self.mod = _load_module()
        self.mod.SNAPSHOT_RETRY_S = 0
        self.paths = []
        self.signals = []
        self.active = 2

        def handle(request):
            self.paths.append(request.url.path)
            if request.url.path == "/api/switch/set_active":
                self.active = int(request.url.params["port"])
                return httpx.Response(200, json={"ok": True})
            if request.url.path == "/api/streamer":
                signal = self.signals.pop(0) if self.signals else True
                hdmi = {} if signal is None else {"signal": signal}
                return httpx.Response(200, json={"ok": True, "result": {"streamer": {"hdmi": hdmi}}})
            if request.url.path == "/api/system/get_config":
                return httpx.Response(404)
            data = _switch_state(["a", "b", "c", "d"])
            data["result"]["summary"]["active_port"] = self.active
            return httpx.Response(200, json=data)

        self.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        self.mod._conn = self.mod.Connection("https://kvm.example.test", self.http, None)

    async def asyncTearDown(self):
        await self.http.aclose()
        self.mod._conn = None

    async def test_waits_for_hdmi_signal(self):
        self.signals = [False, False, True]
        result = await self.mod.kvm_switch_port(0)
        self.assertTrue(result["video_signal"])
        self.assertEqual(self.paths.count("/api/streamer"), 3)

    async def test_reports_missing_signal_after_wait(self):
        self.mod.VIDEO_SIGNAL_WAIT_S = 0.05
        self.mod.SNAPSHOT_RETRY_S = 1
        self.signals = [False]
        result = await self.mod.kvm_switch_port(0)
        self.assertIs(result["video_signal"], False)

    async def test_device_without_field_does_not_block(self):
        self.signals = [None]
        result = await self.mod.kvm_switch_port(0)
        self.assertIsNone(result["video_signal"])
        self.assertEqual(self.paths.count("/api/streamer"), 1)

    async def test_port_without_video_link_skips_wait(self):
        result = await self.mod.kvm_switch_port(3)
        self.assertNotIn("video_signal", result)
        self.assertNotIn("/api/streamer", self.paths)


class GlPortNamesTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.mod = _load_module()
        self.paths = []
        self.config_response = httpx.Response(200, json={
            "ok": True, "result": {"config": {"port_names": ["pc01", "pc02", "ms01"]}},
        })

        def handle(request):
            self.paths.append(request.url.path)
            if request.url.path == "/api/system/get_config":
                return self.config_response
            return httpx.Response(200, json=self.switch)

        self.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        self.mod._conn = self.mod.Connection("https://kvm.example.test", self.http, None)

    async def asyncTearDown(self):
        await self.http.aclose()
        self.mod._conn = None

    async def test_empty_names_are_filled_from_gl_config_once(self):
        self.switch = _switch_state(["", "", "", ""])
        first = await self.mod.kvm_switch_status()
        await self.mod.kvm_switch_status()
        self.assertEqual([p["name"] for p in first["ports"]], ["pc01", "pc02", "ms01", ""])
        self.assertEqual(self.paths.count("/api/system/get_config"), 1)

    async def test_names_from_switch_api_win(self):
        self.switch = _switch_state(["A", "B", "C", "D"])
        result = await self.mod.kvm_switch_status()
        self.assertEqual([p["name"] for p in result["ports"]], ["A", "B", "C", "D"])
        self.assertNotIn("/api/system/get_config", self.paths)

    async def test_missing_gl_endpoint_is_not_an_error(self):
        self.switch = _switch_state(["", "", "", ""])
        self.config_response = httpx.Response(404, text="404: Not Found")
        result = await self.mod.kvm_switch_status()
        self.assertEqual([p["name"] for p in result["ports"]], ["", "", "", ""])

    async def test_mixed_names_preserve_indexes_and_refresh_on_reconnect(self):
        self.switch = _switch_state(["A", "", "", "D"])
        first = await self.mod.kvm_switch_status()
        self.assertEqual([p["name"] for p in first["ports"]], ["A", "pc02", "ms01", "D"])
        self.mod._conn = self.mod.Connection("https://kvm.example.test", self.http, None)
        self.config_response = httpx.Response(200, json={"result": {"config": {"port_names": [None, 42, "C"]}}})
        second = await self.mod.kvm_switch_status()
        self.assertEqual([p["name"] for p in second["ports"]], ["A", "", "C", "D"])


if __name__ == "__main__":
    unittest.main()
