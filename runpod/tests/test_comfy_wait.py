"""Offline unit tests for Server.wait() in comfy_run.py.

Covers WS message handling, initial /history probe (fast-completed prompts),
crystools.monitor frame flood + 15s wall-clock fallback, queue_remaining == 0,
sticky saw_done across transient /history errors with capped backoff,
execution_error / execution_interrupted handling, and guaranteed ws.close().

    python -m unittest discover -s runpod/tests -v
"""
import json
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

import comfy_run as cr  # noqa: E402


COMPLETED_HISTORY = {
    "status": {"completed": True, "status_str": "success", "messages": []},
    "outputs": {"1": {"images": [{"filename": "out.png", "type": "output"}]}},
}


class FakeWS:
    def __init__(self, messages, on_recv=None):
        self._messages = list(messages)
        self._on_recv = on_recv
        self.recv_count = 0
        self.close_count = 0

    def recv(self):
        self.recv_count += 1
        if self._on_recv is not None:
            self._on_recv(self.recv_count)
        if not self._messages:
            raise AssertionError("FakeWS.recv() called after all messages were consumed")
        item = self._messages.pop(0)
        if isinstance(item, Exception):
            raise item
        return json.dumps(item) if isinstance(item, dict) else item

    def close(self):
        self.close_count += 1


def make_server() -> cr.Server:
    srv = cr.Server.__new__(cr.Server)
    srv.base = "http://127.0.0.1:8188"
    srv.client_id = "test-client"
    srv.interrupt = mock.Mock()
    return srv


def fake_websocket_module(ws: FakeWS):
    mod = types.ModuleType("websocket")
    mod.create_connection = mock.Mock(return_value=ws)
    return mod


class TestServerWait(unittest.TestCase):
    def test_no_per_message_history_storm(self):
        pid = "prompt-1"
        messages = (
            [{"type": "executing", "data": {"prompt_id": pid, "node": str(i)}} for i in range(1, 4)]
            + [{"type": "progress", "data": {"prompt_id": pid, "value": i, "max": 25}} for i in range(1, 26)]
            + [{"type": "execution_success", "data": {"prompt_id": pid}}]
        )
        ws = FakeWS(messages)
        srv = make_server()
        srv.history = mock.Mock(side_effect=[None, COMPLETED_HISTORY])

        now = 1000.0
        with mock.patch.dict(sys.modules, {"websocket": fake_websocket_module(ws)}), \
             mock.patch.object(cr.time, "time", side_effect=lambda: now), \
             mock.patch.object(cr.time, "sleep") as mock_sleep:
            result = srv.wait(pid, {"1": {"_meta": {"title": "N1"}}}, timeout=60)

        self.assertEqual(result, COMPLETED_HISTORY)
        self.assertEqual(srv.history.call_count, 2)
        self.assertEqual(ws.recv_count, 29)
        self.assertEqual(ws.close_count, 1)
        mock_sleep.assert_not_called()

    def test_fast_completed_prompt_before_ws_connect(self):
        pid = "prompt-fast"
        # Continuous 1 Hz telemetry that would livelock without the initial /history probe
        messages = [{"type": "crystools.monitor", "data": {"gpu_utilization": 1}}] * 100
        ws = FakeWS(messages)
        srv = make_server()
        srv.history = mock.Mock(return_value=COMPLETED_HISTORY)

        with mock.patch.dict(sys.modules, {"websocket": fake_websocket_module(ws)}), \
             mock.patch.object(cr.time, "sleep") as mock_sleep:
            result = srv.wait(pid, {}, timeout=60)

        self.assertEqual(result, COMPLETED_HISTORY)
        self.assertEqual(srv.history.call_count, 1)
        self.assertEqual(ws.recv_count, 0)
        self.assertEqual(ws.close_count, 1)
        mock_sleep.assert_not_called()

    def test_crystools_monitor_flood_hits_15s_wall_clock_fallback(self):
        pid = "prompt-monitor"
        clock = [1000.0]

        def advance(_count):
            clock[0] += 1.0

        messages = [{"type": "crystools.monitor", "data": {"gpu_utilization": 42}}] * 30
        ws = FakeWS(messages, on_recv=advance)
        srv = make_server()
        # Initial probe sees None; once wall-clock advances >= 15s, second probe returns completed history
        srv.history = mock.Mock(side_effect=[None, COMPLETED_HISTORY])

        with mock.patch.dict(sys.modules, {"websocket": fake_websocket_module(ws)}), \
             mock.patch.object(cr.time, "time", side_effect=lambda: clock[0]), \
             mock.patch.object(cr.time, "sleep") as mock_sleep:
            result = srv.wait(pid, {}, timeout=120)

        self.assertEqual(result, COMPLETED_HISTORY)
        self.assertEqual(srv.history.call_count, 2)
        self.assertEqual(ws.recv_count, 15)
        self.assertEqual(ws.close_count, 1)
        mock_sleep.assert_not_called()

    def test_status_queue_remaining_zero_triggers_history_probe(self):
        pid = "prompt-status"
        messages = [
            {"type": "status", "data": {"status": {"exec_info": {"queue_remaining": 1}}}},
            {"type": "status", "data": {"status": {"exec_info": {"queue_remaining": 0}}}},
        ]
        ws = FakeWS(messages)
        srv = make_server()
        srv.history = mock.Mock(side_effect=[None, COMPLETED_HISTORY])

        now = 2000.0
        with mock.patch.dict(sys.modules, {"websocket": fake_websocket_module(ws)}), \
             mock.patch.object(cr.time, "time", side_effect=lambda: now), \
             mock.patch.object(cr.time, "sleep") as mock_sleep:
            result = srv.wait(pid, {}, timeout=60)

        self.assertEqual(result, COMPLETED_HISTORY)
        self.assertEqual(srv.history.call_count, 2)
        self.assertEqual(ws.recv_count, 2)
        self.assertEqual(ws.close_count, 1)
        mock_sleep.assert_not_called()

    def test_transient_history_error_preserves_sticky_saw_done_and_backs_off(self):
        pid = "prompt-blip"
        # Only one WS message: after execution_success, ws.recv() must NEVER be called again
        messages = [{"type": "execution_success", "data": {"prompt_id": pid}}]
        ws = FakeWS(messages)
        srv = make_server()
        srv.history = mock.Mock(
            side_effect=[
                None,
                ConnectionError("tunnel blip 1"),
                ConnectionError("tunnel blip 2"),
                COMPLETED_HISTORY,
            ]
        )

        clock = [3000.0]

        def fake_sleep(sec):
            clock[0] += sec

        with mock.patch.dict(sys.modules, {"websocket": fake_websocket_module(ws)}), \
             mock.patch.object(cr.time, "time", side_effect=lambda: clock[0]), \
             mock.patch.object(cr.time, "sleep", side_effect=fake_sleep) as mock_sleep:
            result = srv.wait(pid, {}, timeout=60)

        self.assertEqual(result, COMPLETED_HISTORY)
        self.assertEqual(srv.history.call_count, 4)
        self.assertEqual(ws.recv_count, 1)
        self.assertEqual(ws.close_count, 1)
        self.assertEqual([c.args[0] for c in mock_sleep.call_args_list], [1.0, 2.0])

    def test_execution_error_raises_and_closes_ws(self):
        pid = "prompt-err"
        messages = [
            {
                "type": "execution_error",
                "data": {
                    "prompt_id": pid,
                    "node_id": "42",
                    "node_type": "KSampler",
                    "exception_type": "OutOfMemoryError",
                    "exception_message": "CUDA out of memory",
                    "traceback": ["Traceback...\n", "OutOfMemoryError\n"],
                },
            }
        ]
        ws = FakeWS(messages)
        srv = make_server()
        srv.history = mock.Mock(return_value=None)

        with mock.patch.dict(sys.modules, {"websocket": fake_websocket_module(ws)}):
            with self.assertRaises(RuntimeError) as ctx:
                srv.wait(pid, {}, timeout=60)

        self.assertIn("node 42 (KSampler)", str(ctx.exception))
        self.assertIn("CUDA out of memory", str(ctx.exception))
        self.assertEqual(ws.close_count, 1)

    def test_execution_interrupted_ws_and_history_close_ws(self):
        pid = "prompt-int"
        ws = FakeWS([{"type": "execution_interrupted", "data": {"prompt_id": pid}}])
        srv = make_server()
        srv.history = mock.Mock(return_value=None)

        with mock.patch.dict(sys.modules, {"websocket": fake_websocket_module(ws)}):
            with self.assertRaises(RuntimeError) as ctx:
                srv.wait(pid, {}, timeout=60)

        self.assertEqual(str(ctx.exception), "execution was interrupted")
        self.assertEqual(ws.close_count, 1)

        # Also verify /history status_str == "error" containing execution_interrupted
        ws2 = FakeWS([])
        srv2 = make_server()
        srv2.history = mock.Mock(
            return_value={
                "status": {
                    "status_str": "error",
                    "messages": [["execution_interrupted", {"prompt_id": pid}]],
                }
            }
        )
        with mock.patch.dict(sys.modules, {"websocket": fake_websocket_module(ws2)}):
            with self.assertRaises(RuntimeError) as ctx2:
                srv2.wait(pid, {}, timeout=60)

        self.assertEqual(str(ctx2.exception), "execution was interrupted")
        self.assertEqual(ws2.close_count, 1)


if __name__ == "__main__":
    unittest.main()
