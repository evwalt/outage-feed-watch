"""Queue, service, and tracing tests.

Queue tests need a real Redis: set REDIS_URL (CI runs a redis:7 service container).
They are skipped without it. Install requirements-dev.txt to run this module.
"""
import json
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

try:
    from arq import create_pool
    from arq.connections import RedisSettings
    from arq.worker import Retry, Worker
    from fastapi.testclient import TestClient
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    import service
    import tasks
    import telemetry
except ImportError as exc:
    raise unittest.SkipTest(f"service dependencies are not installed: {exc}")

REDIS_URL = os.environ.get("REDIS_URL")


@unittest.skipUnless(REDIS_URL, "REDIS_URL is not set")
class QueueTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pool = await create_pool(RedisSettings.from_dsn(REDIS_URL))
        self.addAsyncCleanup(self.pool.aclose)
        self.run_id = uuid4().hex[:8]
        self.slot = "20261211T2045Z"
        self.dead = f"test-dead-letter-{self.run_id}"
        self.enterContext(patch.object(tasks, "DEAD_LETTER_KEY", self.dead))
        self.enterContext(patch.object(tasks, "idem_key", lambda slot, kind: f"test:{self.run_id}:{slot}:{kind}"))
        self.polls = self.enterContext(patch.object(tasks.watch, "poll", return_value=0))
        self.addAsyncCleanup(self.pool.delete, self.dead)

    def ctx(self, try_number=1):
        return {"redis": self.pool, "job_try": try_number, "job_id": f"poll:{self.slot}"}

    async def test_duplicate_delivery_polls_once(self):
        self.assertEqual(await tasks.poll_feed(self.ctx(), self.slot), "done")
        self.assertEqual(await tasks.poll_feed(self.ctx(), self.slot), "duplicate")
        self.assertEqual(self.polls.call_count, 1)

    async def test_concurrent_claim_is_refused(self):
        await self.pool.set(tasks.idem_key(self.slot, "lock"), "other", ex=30)
        self.assertEqual(await tasks.poll_feed(self.ctx(), self.slot), "in_progress")
        self.polls.assert_not_called()

    async def test_failure_retries_with_exponential_backoff_and_releases_claim(self):
        self.polls.return_value = 1
        for try_number, delay in ((1, 5), (2, 10), (3, 20), (4, 40)):
            with self.assertRaises(Retry) as caught:
                await tasks.poll_feed(self.ctx(try_number), self.slot)
            self.assertEqual(caught.exception.defer_score, delay * 1000)
        self.assertIsNone(await self.pool.get(tasks.idem_key(self.slot, "lock")))
        self.polls.return_value = 0
        self.assertEqual(await tasks.poll_feed(self.ctx(5), self.slot), "done")

    def test_backoff_is_capped(self):
        self.assertEqual(tasks.backoff_seconds(20), tasks.BACKOFF_CAP_SECONDS)

    async def test_exhausted_retries_go_to_dead_letter_list(self):
        self.polls.side_effect = OSError("secret feed body")
        self.assertEqual(await tasks.poll_feed(self.ctx(tasks.MAX_TRIES), self.slot), "dead_letter")
        entries = [json.loads(item) for item in await self.pool.lrange(self.dead, 0, -1)]
        self.assertEqual(entries, [{"job_id": f"poll:{self.slot}", "slot": self.slot,
                                    "tries": tasks.MAX_TRIES, "error": "OSError"}])
        self.assertIsNone(await self.pool.get(tasks.idem_key(self.slot, "done")))

    async def test_enqueue_dedupes_and_worker_runs_job(self):
        slot = "20261211T2100Z"
        self.assertIsNotNone(await tasks.enqueue_poll(self.pool, slot))
        self.assertIsNone(await tasks.enqueue_poll(self.pool, slot))
        worker = Worker(functions=[tasks.poll_feed], redis_pool=self.pool, burst=True,
                        max_tries=tasks.MAX_TRIES, handle_signals=False)
        await worker.main()
        self.assertEqual(worker.jobs_complete, 1)
        self.assertEqual(self.polls.call_count, 1)
        self.assertEqual(await self.pool.get(tasks.idem_key(slot, "done")), f"poll:{slot}".encode())
        await worker.close()
        await self.pool.delete(f"arq:job:poll:{slot}", f"arq:result:poll:{slot}")


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.polls = self.enterContext(patch.object(tasks.watch, "poll", return_value=0))
        self.enterContext(patch.dict(os.environ, {"POLL_TOKEN": "t0ken"}))
        self.client = self.enterContext(TestClient(service.app))

    def test_health_needs_no_token(self):
        self.assertEqual(self.client.get("/healthz").json(), {"status": "ok", "queue": False})

    def test_poll_requires_token_and_runs_inline_without_redis(self):
        self.assertEqual(self.client.post("/poll").status_code, 401)
        response = self.client.post("/poll?slot=20261211T2045Z", headers={"Authorization": "Bearer t0ken"})
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json(), {"slot": "20261211T2045Z", "mode": "inline", "poll_exit": 0})
        self.polls.assert_called_once()

    def test_rejects_malformed_slot(self):
        response = self.client.post("/poll?slot=../etc", headers={"Authorization": "Bearer t0ken"})
        self.assertEqual(response.status_code, 422)


class TracingTests(unittest.IsolatedAsyncioTestCase):
    async def test_job_span_carries_ids_only(self):
        exporter = InMemorySpanExporter()
        telemetry.setup()
        provider = telemetry.trace.get_tracer_provider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        self.addCleanup(exporter.shutdown)
        with patch.object(tasks.watch, "poll", return_value=0):
            class Redis:
                async def get(self, key): return None
                async def set(self, *args, **kwargs): return True
                async def delete(self, *args): return 1
            await tasks.poll_feed({"redis": Redis(), "job_try": 1, "job_id": "poll:x"}, "20261211T2045Z")
        provider.force_flush()
        span = next(s for s in exporter.get_finished_spans() if s.name == "poll_feed")
        self.assertEqual(dict(span.attributes), {"job.id": "poll:x", "job.slot": "20261211T2045Z",
                                                 "job.try": 1, "job.outcome": "done"})


if __name__ == "__main__":
    unittest.main()
