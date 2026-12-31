"""Tests for the per-session pub/sub (_SessionEvents) and the shared SSE response."""

import asyncio
import queue
import threading
import unittest

from server import _autocal_events, _llm_events, _sse_response


class TestLlmSubscribeUnsubscribeBroadcast(unittest.TestCase):
    """Tests for the subscribe / unsubscribe / broadcast trio."""

    def setUp(self):
        _llm_events.clear()

    def tearDown(self):
        _llm_events.clear()

    def test_concurrent_subscribe_unsubscribe(self):
        """20 threads calling subscribe/broadcast/unsubscribe should all complete without error."""
        sid = "test-concurrent"
        results = []

        def worker():
            q = _llm_events.subscribe(sid)
            _llm_events.broadcast(sid, {"event": "ping"})
            _llm_events.unsubscribe(sid, q)
            results.append("ok")

        threads = [threading.Thread(target=worker) for _ in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        self.assertEqual(len(results), 20)

    def test_subscribe_broadcast_unsubscribe(self):
        """Single-threaded happy path: subscribe, broadcast, receive, unsubscribe."""
        sid = "test-happy-path"
        q = _llm_events.subscribe(sid)

        _llm_events.broadcast(sid, {"event": "ping", "data": 42})
        msg = q.get(timeout=5)
        self.assertEqual(msg, {"event": "ping", "data": 42})

        _llm_events.unsubscribe(sid, q)

        with self.assertRaises(queue.Empty):
            q.get(timeout=1)

    def test_unsubscribe_nonexistent_queue(self):
        """Unsubscribing a queue that was never subscribed should not raise."""
        sid = "test-nonexistent"
        fake_q = queue.Queue()
        _llm_events.unsubscribe(sid, fake_q)
        # Should reach here without raising
        self.assertTrue(True)

    def test_broadcast_to_no_subscribers(self):
        """Broadcasting to a session with no subscribers should not raise."""
        sid = "test-no-subscribers"
        _llm_events.broadcast(sid, {"event": "ping"})
        # Should reach here without raising
        self.assertTrue(True)

    def test_queue_capacity_overflow(self):
        """When a queue is full, broadcast should drop the event with a warning, not crash."""
        sid = "test-full-queue"
        _llm_events.subscribe(sid)

        # Fill the queue (maxsize=100)
        for i in range(100):
            _llm_events.broadcast(sid, {"event": "fill", "i": i})

        # Next broadcast should not raise, even though queue is full
        _llm_events.broadcast(sid, {"event": "overflow"})
        # Should reach here without raising
        self.assertTrue(True)

    def test_multiple_subscribers_receive_broadcast(self):
        """Multiple subscribers for the same session all receive the broadcast."""
        sid = "test-multi-sub"
        q1 = _llm_events.subscribe(sid)
        q2 = _llm_events.subscribe(sid)

        _llm_events.broadcast(sid, {"event": "multi"})

        msg1 = q1.get(timeout=5)
        msg2 = q2.get(timeout=5)
        self.assertEqual(msg1, {"event": "multi"})
        self.assertEqual(msg2, {"event": "multi"})

        _llm_events.unsubscribe(sid, q1)
        _llm_events.unsubscribe(sid, q2)

    def test_unsubscribe_cleans_up_empty_session(self):
        """After unsubscribing the last listener, the session key should be removed."""
        sid = "test-cleanup"
        q = _llm_events.subscribe(sid)
        self.assertIn(sid, _llm_events._queues)

        _llm_events.unsubscribe(sid, q)
        self.assertNotIn(sid, _llm_events._queues)

    def test_unsubscribe_removes_only_one_queue(self):
        """Unsubscribing one queue should not affect other queues for the same session."""
        sid = "test-partial-unsub"
        q1 = _llm_events.subscribe(sid)
        q2 = _llm_events.subscribe(sid)

        self.assertEqual(len(_llm_events._queues[sid]), 2)

        _llm_events.unsubscribe(sid, q1)
        self.assertEqual(len(_llm_events._queues[sid]), 1)
        self.assertIn(q2, _llm_events._queues[sid])

        _llm_events.unsubscribe(sid, q2)
        self.assertNotIn(sid, _llm_events._queues)

    def test_subscribe_creates_maxsize_100_queue(self):
        """Each subscribe call creates a queue with maxsize=100."""
        q = _llm_events.subscribe("test-maxsize")
        self.assertEqual(q.maxsize, 100)
        _llm_events.unsubscribe("test-maxsize", q)

    def test_llm_and_autocal_events_are_separate(self):
        """A session's LLM listeners must not see its autocal events."""
        q = _llm_events.subscribe("test-separate")
        _autocal_events.broadcast("test-separate", {"event": "autocal_done"})
        self.assertTrue(q.empty())


def _read_stream(ev_queue, count, **kwargs):
    """Read *count* chunks, close the stream, and report whether on_close ran."""
    closed = []

    async def _run():
        resp = _sse_response(ev_queue, lambda: closed.append(True), **kwargs)
        chunks = [
            await asyncio.wait_for(resp.body_iterator.__anext__(), timeout=5) for _ in range(count)
        ]
        assert not closed
        await resp.body_iterator.aclose()
        return chunks

    return asyncio.run(_run()), closed


def _queue_of(*payloads):
    q = queue.Queue()
    for payload in payloads:
        q.put(payload)
    return q


def test_sse_response_names_events_when_given_a_default():
    chunks, closed = _read_stream(
        _queue_of({"event": "llm_start", "data": {"a": 1}}, {"data": "x"}),
        2,
        default_event="llm_insight",
    )
    assert chunks == [
        'event: llm_start\ndata: {"a": 1}\n\n',
        'event: llm_insight\ndata: "x"\n\n',
    ]
    assert closed == [True]


def test_sse_response_sends_whole_payload_without_a_default_event():
    chunks, _ = _read_stream(
        _queue_of({"event": "import"}), 2, on_connect=lambda: ["data: first\n\n"]
    )
    assert chunks == ["data: first\n\n", 'data: {"event": "import"}\n\n']


def test_sse_response_keeps_alive_when_idle():
    idle = iter([["data: changed\n\n"], []])
    chunks, closed = _read_stream(_queue_of(), 2, on_idle=lambda: next(idle), timeout=0.01)
    assert chunks == ["data: changed\n\n", ": keep-alive\n\n"]
    assert closed == [True]

    chunks, _ = _read_stream(_queue_of(), 1, timeout=0.01)
    assert chunks == [": keep-alive\n\n"]


if __name__ == "__main__":
    unittest.main()
