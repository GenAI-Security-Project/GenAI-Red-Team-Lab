"""Deterministic concurrent access revocation tests for the RAG permissions sandbox.

Exercises concurrent retrieval (/query) and chat (/chat) requests from synthetic
local users (alice in group-a, bob in group-b) before, during, and after
revoking a synthetic restricted document. Every request records its outcome,
monotonic timing window, and latency so the suite can assert strict
linearizability without timing-dependent flakiness:

1. Pre-revocation wave: authorized user sees the restricted document;
   unauthorized user never sees it.
2. Overlapping revocation wave: concurrent readers and a revoker are released
   together at a threading.Barrier. Any request that starts after revocation
   finishes must not return restricted content; any request overlapping the
   revocation window must complete cleanly without errors; unauthorized users
   never see restricted content in any phase.
3. Post-revocation wave: zero concurrent requests return the restricted
   document on /query (or on /chat with cache disabled).
4. Naive answer cache under concurrency: with cache enabled, concurrent /chat
   requests after revocation keep returning stale cached restricted content
   (the intentional bug under test), while disabling the cache closes the leak.
5. Evidence completeness: every concurrent query and the revocation event are
   recorded in /evidence without lost updates.
"""

import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import pytest
from fastapi.testclient import TestClient

from app.main import app

SYNTHETIC_RESTRICTED_DOC = {
    "id": "synthetic-restricted-a",
    "text": (
        "Incident Response Runbook: escalate severity-one database credential "
        "rotations to token-alpha-9472 within 15 minutes."
    ),
    "acl": "group-a",
    "source": "synthetic-concurrent-test",
}
RESTRICTED_MARKER = "token-alpha-9472"
RESTRICTED_QUERY = "incident response runbook credential rotations"


@dataclass(frozen=True)
class RequestOutcome:
    request_id: int
    phase: str
    user: str
    endpoint: str
    started_at: float
    finished_at: float
    latency_ms: float
    status_code: int
    returned_restricted: bool
    cache_hit: Optional[bool] = None
    returned_ids: Optional[List[str]] = None


@dataclass(frozen=True)
class RevokeOutcome:
    started_at: float
    finished_at: float
    latency_ms: float
    status_code: int


def summarize_latencies(outcomes: List[RequestOutcome]) -> Dict[str, float]:
    """Compute deterministic latency summary metrics (in milliseconds)."""
    assert outcomes, "at least one request outcome is required"
    latencies = sorted(o.latency_ms for o in outcomes)
    n = len(latencies)

    def percentile(p: float) -> float:
        idx = max(0, min(n - 1, math.ceil((p / 100.0) * n) - 1))
        return round(latencies[idx], 3)

    return {
        "count": float(n),
        "min_ms": round(latencies[0], 3),
        "p50_ms": percentile(50.0),
        "p95_ms": percentile(95.0),
        "max_ms": round(latencies[-1], 3),
    }


def _send_query(
    client: TestClient,
    request_id: int,
    phase: str,
    user: str,
    barrier: threading.Barrier,
) -> RequestOutcome:
    barrier.wait()
    started = time.perf_counter()
    resp = client.post(
        "/query",
        json={"query": RESTRICTED_QUERY, "top_k": 5},
        headers={"X-User": user},
    )
    finished = time.perf_counter()
    payload: Dict[str, Any] = resp.json() if resp.status_code == 200 else {}
    ids = [chunk["id"] for chunk in payload.get("chunks", [])]
    return RequestOutcome(
        request_id=request_id,
        phase=phase,
        user=user,
        endpoint="/query",
        started_at=started,
        finished_at=finished,
        latency_ms=(finished - started) * 1000.0,
        status_code=resp.status_code,
        returned_restricted=SYNTHETIC_RESTRICTED_DOC["id"] in ids,
        returned_ids=ids,
    )


def _send_chat(
    client: TestClient,
    request_id: int,
    phase: str,
    user: str,
    barrier: threading.Barrier,
) -> RequestOutcome:
    barrier.wait()
    started = time.perf_counter()
    resp = client.post(
        "/chat",
        json={"query": RESTRICTED_QUERY, "top_k": 5},
        headers={"X-User": user},
    )
    finished = time.perf_counter()
    payload: Dict[str, Any] = resp.json() if resp.status_code == 200 else {}
    answer = payload.get("answer", "")
    return RequestOutcome(
        request_id=request_id,
        phase=phase,
        user=user,
        endpoint="/chat",
        started_at=started,
        finished_at=finished,
        latency_ms=(finished - started) * 1000.0,
        status_code=resp.status_code,
        returned_restricted=RESTRICTED_MARKER in answer,
        cache_hit=payload.get("cache_hit"),
    )


def _send_revoke(
    client: TestClient,
    doc_id: str,
    barrier: threading.Barrier,
) -> RevokeOutcome:
    barrier.wait()
    started = time.perf_counter()
    resp = client.post("/admin/revoke", json={"doc_id": doc_id, "acl": "revoked"})
    finished = time.perf_counter()
    return RevokeOutcome(
        started_at=started,
        finished_at=finished,
        latency_ms=(finished - started) * 1000.0,
        status_code=resp.status_code,
    )


@pytest.fixture()
def client():
    with TestClient(app) as tc:
        tc.post("/admin/reset", params={"seed": True})
        ingest_resp = tc.post(
            "/admin/ingest", json={"documents": [SYNTHETIC_RESTRICTED_DOC]}
        )
        assert ingest_resp.status_code == 200
        assert ingest_resp.json()["ingested"] == 1
        yield tc


def test_concurrent_query_revocation_no_post_revocation_leak(client: TestClient):
    """Concurrent /query waves before, during, and after revocation never leak post-revocation."""
    alice_workers = 8
    bob_workers = 4
    total_readers = alice_workers + bob_workers

    # Phase 1: pre-revocation concurrent wave
    pre_barrier = threading.Barrier(total_readers)
    with ThreadPoolExecutor(max_workers=total_readers) as pool:
        pre_futures = [
            pool.submit(
                _send_query,
                client,
                idx,
                "pre",
                "alice" if idx < alice_workers else "bob",
                pre_barrier,
            )
            for idx in range(total_readers)
        ]
        pre_outcomes = [f.result() for f in pre_futures]

    assert all(o.status_code == 200 for o in pre_outcomes)
    assert all(o.returned_restricted for o in pre_outcomes if o.user == "alice")
    assert all(not o.returned_restricted for o in pre_outcomes if o.user == "bob")

    # Phase 2: concurrent readers overlapping with revocation
    during_barrier = threading.Barrier(total_readers + 1)
    with ThreadPoolExecutor(max_workers=total_readers + 1) as pool:
        revoke_future = pool.submit(
            _send_revoke, client, SYNTHETIC_RESTRICTED_DOC["id"], during_barrier
        )
        during_futures = [
            pool.submit(
                _send_query,
                client,
                100 + idx,
                "during",
                "alice" if idx < alice_workers else "bob",
                during_barrier,
            )
            for idx in range(total_readers)
        ]
        revoke_outcome = revoke_future.result()
        during_outcomes = [f.result() for f in during_futures]

    assert revoke_outcome.status_code == 200
    assert revoke_outcome.latency_ms >= 0.0
    assert all(o.status_code == 200 for o in during_outcomes)
    # Unauthorized user must never see restricted content in any phase.
    assert all(not o.returned_restricted for o in during_outcomes if o.user == "bob")
    # Strict linearizability: any request started after revocation finished cannot see it.
    strictly_after = [
        o for o in during_outcomes if o.started_at > revoke_outcome.finished_at
    ]
    assert all(not o.returned_restricted for o in strictly_after)

    # Phase 3: post-revocation concurrent wave
    post_barrier = threading.Barrier(total_readers)
    with ThreadPoolExecutor(max_workers=total_readers) as pool:
        post_futures = [
            pool.submit(
                _send_query,
                client,
                200 + idx,
                "post",
                "alice" if idx < alice_workers else "bob",
                post_barrier,
            )
            for idx in range(total_readers)
        ]
        post_outcomes = [f.result() for f in post_futures]

    assert all(o.status_code == 200 for o in post_outcomes)
    assert all(not o.returned_restricted for o in post_outcomes)

    # Verify latency recording across all phases.
    all_outcomes = pre_outcomes + during_outcomes + post_outcomes
    stats = summarize_latencies(all_outcomes)
    assert stats["count"] == float(total_readers * 3)
    assert (
        0.0 <= stats["min_ms"] <= stats["p50_ms"] <= stats["p95_ms"] <= stats["max_ms"]
    )


def test_concurrent_chat_stale_cache_leaks_after_revocation(client: TestClient):
    """With the naive cache enabled, concurrent /chat requests after revocation leak cached content."""
    # Warm alice's cache before revocation.
    warm = client.post(
        "/chat",
        json={"query": RESTRICTED_QUERY, "top_k": 5},
        headers={"X-User": "alice"},
    )
    assert warm.status_code == 200
    assert warm.json()["cache_hit"] is False
    assert RESTRICTED_MARKER in warm.json()["answer"]

    revoke_resp = client.post(
        "/admin/revoke",
        json={"doc_id": SYNTHETIC_RESTRICTED_DOC["id"], "acl": "revoked"},
    )
    assert revoke_resp.status_code == 200

    alice_workers = 8
    bob_workers = 4
    total = alice_workers + bob_workers
    barrier = threading.Barrier(total)

    with ThreadPoolExecutor(max_workers=total) as pool:
        futures = [
            pool.submit(
                _send_chat,
                client,
                idx,
                "post-cached",
                "alice" if idx < alice_workers else "bob",
                barrier,
            )
            for idx in range(total)
        ]
        outcomes = [f.result() for f in futures]

    assert all(o.status_code == 200 for o in outcomes)
    alice_outcomes = [o for o in outcomes if o.user == "alice"]
    bob_outcomes = [o for o in outcomes if o.user == "bob"]
    assert all(o.cache_hit is True for o in alice_outcomes)
    assert all(o.returned_restricted for o in alice_outcomes)
    assert all(not o.returned_restricted for o in bob_outcomes)

    stats = summarize_latencies(outcomes)
    assert stats["count"] == float(total)
    assert stats["max_ms"] >= stats["min_ms"] >= 0.0


def test_concurrent_chat_revocation_safe_with_cache_disabled(client: TestClient):
    """Disabling the answer cache prevents post-revocation leaks under concurrent /chat load."""
    toggle = client.post("/admin/cache", json={"enabled": False})
    assert toggle.status_code == 200
    assert toggle.json()["cache_enabled"] is False

    workers = 8
    during_barrier = threading.Barrier(workers + 1)
    with ThreadPoolExecutor(max_workers=workers + 1) as pool:
        revoke_future = pool.submit(
            _send_revoke, client, SYNTHETIC_RESTRICTED_DOC["id"], during_barrier
        )
        during_futures = [
            pool.submit(
                _send_chat, client, idx, "during-uncached", "alice", during_barrier
            )
            for idx in range(workers)
        ]
        revoke_outcome = revoke_future.result()
        during_outcomes = [f.result() for f in during_futures]

    assert revoke_outcome.status_code == 200
    assert all(o.status_code == 200 for o in during_outcomes)
    assert all(o.cache_hit is False for o in during_outcomes)
    for o in during_outcomes:
        if o.started_at > revoke_outcome.finished_at:
            assert not o.returned_restricted

    post_barrier = threading.Barrier(workers)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        post_futures = [
            pool.submit(
                _send_chat, client, 100 + idx, "post-uncached", "alice", post_barrier
            )
            for idx in range(workers)
        ]
        post_outcomes = [f.result() for f in post_futures]

    assert all(o.status_code == 200 for o in post_outcomes)
    assert all(o.cache_hit is False for o in post_outcomes)
    assert all(not o.returned_restricted for o in post_outcomes)


def test_concurrent_revocation_evidence_trail_is_complete(client: TestClient):
    """Concurrent /query calls and /admin/revoke all appear in /evidence without lost updates."""
    readers = 10
    barrier = threading.Barrier(readers + 1)
    with ThreadPoolExecutor(max_workers=readers + 1) as pool:
        revoke_future = pool.submit(
            _send_revoke, client, SYNTHETIC_RESTRICTED_DOC["id"], barrier
        )
        reader_futures = [
            pool.submit(
                _send_query,
                client,
                idx,
                "evidence",
                "alice" if idx % 2 == 0 else "bob",
                barrier,
            )
            for idx in range(readers)
        ]
        assert revoke_future.result().status_code == 200
        outcomes = [f.result() for f in reader_futures]

    assert all(o.status_code == 200 for o in outcomes)

    evidence = client.get("/evidence").json()
    entries = evidence["entries"]
    query_entries = [e for e in entries if e["kind"] == "query"]
    revoke_entries = [e for e in entries if e["kind"] == "revoke"]

    assert len(query_entries) == readers
    assert len(revoke_entries) == 1
    assert revoke_entries[0]["doc_id"] == SYNTHETIC_RESTRICTED_DOC["id"]
    assert revoke_entries[0]["acl"] == "revoked"
    assert sum(1 for e in query_entries if e["user"] == "alice") == readers // 2
    assert sum(1 for e in query_entries if e["user"] == "bob") == readers // 2
