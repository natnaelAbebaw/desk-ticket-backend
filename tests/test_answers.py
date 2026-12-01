"""Draft answers through the API, with a scripted LLM.

What the model says is scripted, so these tests check everything around it: who may ask,
what reaches the prompt, what is checked, streamed, and saved.
"""

import asyncio
import json
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from typing import Any

import anyio
import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.api import sse
from app.api.deps import get_llm
from app.core.config import Settings, get_settings
from app.embeddings import FakeEmbedder
from app.ingestion import worker
from app.llm import FakeLLM, LLMError, Message
from app.llm.base import Delta
from app.main import app
from app.models.answer import Answer

from helpers import Account, add_member, create_ticket, create_workspace, signup

REFUNDS = """# Refunds
Customers can get a full refund within 14 days of their first payment."""

# The only chunk is S1 for any question that finds it.
GOOD_REPLY = json.dumps(
    {
        "answerable": True,
        "citations": [{"source": "S1", "quote": "full refund within 14 days"}],
        "answer": "Yes, within 14 days of the first payment. [S1]",
    }
)


@dataclass
class Workspace:
    id: str
    owner: Account
    url: str
    source_id: str

    async def ask(self, client: AsyncClient, **options: Any) -> dict[str, Any]:
        response = await client.post(
            f"{self.url}/answers",
            json={"question": "Can I get a refund?", "stream": False, **options},
            headers=self.owner.headers,
        )
        assert response.status_code == 200, response.text
        return response.json()


async def _workspace(
    client: AsyncClient,
    factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    embedder: FakeEmbedder,
    slug: str = "acme",
) -> Workspace:
    owner = await signup(client, f"owner@{slug}.test", "Owner")
    workspace_id = await create_workspace(client, owner, slug=slug)
    url = f"/api/v1/workspaces/{workspace_id}"
    response = await client.post(
        f"{url}/knowledge", json={"title": "Billing", "body": REFUNDS}, headers=owner.headers
    )
    assert response.status_code == 201, response.text
    while await worker.run_once(factory, settings, embedder):
        pass
    return Workspace(workspace_id, owner, url, response.json()["id"])


@pytest.fixture
async def ws(
    client: AsyncClient,
    factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    embedder: FakeEmbedder,
) -> Workspace:
    return await _workspace(client, factory, settings, embedder)


def events(body: str) -> list[tuple[str, Any]]:
    """Parse a server-sent event stream."""
    parsed = []
    for block in body.strip().split("\n\n"):
        if block.startswith(":"):
            continue
        name, data = block.split("\n", 1)
        parsed.append((name.removeprefix("event: "), json.loads(data.removeprefix("data: "))))
    return parsed


async def _count(factory: async_sessionmaker[AsyncSession]) -> int:
    async with factory() as session:
        return await session.scalar(select(func.count()).select_from(Answer)) or 0


# ---------------------------------------------------------------- answering


async def test_answer_with_citation(client: AsyncClient, ws: Workspace, llm: FakeLLM) -> None:
    llm.replies = [GOOD_REPLY]
    answer = await ws.ask(client)
    assert answer["status"] == "answered"
    assert answer["answer"] == "Yes, within 14 days of the first payment. [S1]"
    [citation] = answer["citations"]
    assert citation["source_id"] == ws.source_id
    assert (citation["label"], citation["source_version"]) == ("S1", 1)
    assert citation["quote"] == "full refund within 14 days"
    assert answer["model"] == "fake-llm" and answer["prompt_version"]

    # Saved, and readable again.
    response = await client.get(f"{ws.url}/answers/{answer['id']}", headers=ws.owner.headers)
    assert response.json() == answer


async def test_i_do_not_know(client: AsyncClient, ws: Workspace, llm: FakeLLM) -> None:
    answer = await ws.ask(client, question="Do you sell bananas?")
    assert (answer["status"], answer["no_answer_reason"]) == ("no_answer", "not_answerable")
    assert answer["answer"] is None and answer["citations"] == []
    # What the model was given is kept, to tell a search problem from a model problem.
    assert answer["sources"]


async def test_empty_knowledge_base_never_calls_the_model(
    client: AsyncClient, llm: FakeLLM
) -> None:
    owner = await signup(client, "owner@empty.test")
    workspace_id = await create_workspace(client, owner, slug="empty")
    response = await client.post(
        f"/api/v1/workspaces/{workspace_id}/answers",
        json={"question": "Can I get a refund?", "stream": False},
        headers=owner.headers,
    )
    assert response.json()["no_answer_reason"] == "no_sources"
    assert llm.calls == []


async def test_an_invented_quote_is_never_returned(
    client: AsyncClient, ws: Workspace, llm: FakeLLM
) -> None:
    llm.replies = [GOOD_REPLY.replace("14 days", "90 days")] * 2
    answer = await ws.ask(client)
    assert (answer["status"], answer["no_answer_reason"]) == ("no_answer", "failed_checks")
    assert answer["answer"] is None
    assert len(answer["problems"]) == 2


async def test_source_withdrawn_while_the_model_writes(
    client: AsyncClient, ws: Workspace, llm: FakeLLM
) -> None:
    class SlowLLM(FakeLLM):
        async def stream(
            self, messages: list[Message], *, schema: dict[str, Any]
        ) -> AsyncGenerator[Delta, None]:
            # An owner archives the source between the search and the end of the answer.
            response = await client.post(
                f"{ws.url}/knowledge/{ws.source_id}/archive", headers=ws.owner.headers
            )
            assert response.status_code == 200, response.text
            async for delta in super().stream(messages, schema=schema):
                yield delta

    app.dependency_overrides[get_llm] = lambda: SlowLLM([GOOD_REPLY])
    answer = await ws.ask(client)
    assert (answer["status"], answer["no_answer_reason"]) == ("no_answer", "source_changed")
    assert answer["answer"] is None and answer["citations"] == []


async def test_no_database_connection_is_held_while_the_model_writes(
    client: AsyncClient, ws: Workspace, db_engine: AsyncEngine
) -> None:
    held: list[int] = []

    class WatchingLLM(FakeLLM):
        async def stream(
            self, messages: list[Message], *, schema: dict[str, Any]
        ) -> AsyncGenerator[Delta, None]:
            held.append(db_engine.pool.checkedout())  # type: ignore[attr-defined]
            async for delta in super().stream(messages, schema=schema):
                yield delta

    watching = WatchingLLM([GOOD_REPLY, GOOD_REPLY])
    app.dependency_overrides[get_llm] = lambda: watching
    await ws.ask(client)
    # Streaming too: there the request's own session lives as long as the response.
    await client.post(f"{ws.url}/answers", json={"question": "refund?"}, headers=ws.owner.headers)
    assert held == [0, 0]


# ---------------------------------------------------------------- streaming


async def test_stream(client: AsyncClient, ws: Workspace, llm: FakeLLM) -> None:
    llm.replies = [GOOD_REPLY]
    response = await client.post(
        f"{ws.url}/answers", json={"question": "Can I get a refund?"}, headers=ws.owner.headers
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    received = events(response.text)
    names = [name for name, _ in received]
    assert names[0] == "sources" and names[-1] == "done"
    assert names.index("progress") < names.index("token")
    done = received[-1][1]
    assert "".join(data["text"] for name, data in received if name == "token") == done["answer"]
    # The model's private reasoning is not part of the stream.
    assert "Let me look" not in response.text
    stored = await client.get(f"{ws.url}/answers/{done['id']}", headers=ws.owner.headers)
    assert stored.json() == done


async def test_stream_sends_heartbeats_while_waiting(
    client: AsyncClient, ws: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sse, "HEARTBEAT_SECONDS", 0.01)

    class SlowLLM(FakeLLM):
        async def stream(
            self, messages: list[Message], *, schema: dict[str, Any]
        ) -> AsyncGenerator[Delta, None]:
            await asyncio.sleep(0.1)
            async for delta in super().stream(messages, schema=schema):
                yield delta

    app.dependency_overrides[get_llm] = lambda: SlowLLM([GOOD_REPLY])
    response = await client.post(
        f"{ws.url}/answers", json={"question": "refund?"}, headers=ws.owner.headers
    )
    assert ": keep-alive" in response.text
    assert events(response.text)[-1][0] == "done"


async def test_closing_the_stream_cancels_the_work() -> None:
    stopped = asyncio.Event()

    async def work(send: sse.Send) -> None:
        try:
            await send("token", {"text": "first"})
            await asyncio.sleep(60)
        finally:
            stopped.set()

    stream = sse.sse_response(work).body_iterator
    assert "first" in await anext(stream)  # type: ignore[arg-type]
    await stream.aclose()  # type: ignore[union-attr]
    assert stopped.is_set()


async def test_repeated_cancellation_does_not_interrupt_cleanup() -> None:
    """When a client disconnects, Starlette cancels the stream through an anyio scope,
    which cancels again on every step until it exits. Only one may reach the work, or
    closing the connection to the model is cut short and the model runs on."""
    cleaned_up = asyncio.Event()

    async def work(send: sse.Send) -> None:
        try:
            await asyncio.sleep(60)
        finally:
            for _ in range(5):  # like closing a network connection: several awaits
                await asyncio.sleep(0.01)
            cleaned_up.set()

    async def consume() -> None:
        async for _ in sse.sse_response(work).body_iterator:
            pass

    async with anyio.create_task_group() as group:
        group.start_soon(consume)
        await asyncio.sleep(0.05)
        group.cancel_scope.cancel()
    await asyncio.wait_for(cleaned_up.wait(), 1)


# ---------------------------------------------------------------- failures


async def test_model_down(
    client: AsyncClient, ws: Workspace, llm: FakeLLM, factory: async_sessionmaker[AsyncSession]
) -> None:
    body = {"question": "Can I get a refund?", "stream": False}
    llm.replies = [LLMError("Cannot reach Ollama at http://secret-host")]
    response = await client.post(f"{ws.url}/answers", json=body, headers=ws.owner.headers)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "llm_unavailable"
    assert "secret-host" not in response.text

    # In a stream the 200 is already sent, so the error is an event.
    llm.replies = [LLMError("Cannot reach Ollama at http://secret-host")]
    response = await client.post(
        f"{ws.url}/answers", json={"question": "refund?"}, headers=ws.owner.headers
    )
    name, data = events(response.text)[-1]
    assert (name, data["code"]) == ("error", "llm_unavailable")
    assert "secret-host" not in response.text
    assert await _count(factory) == 0


async def test_too_slow(
    client: AsyncClient, ws: Workspace, factory: async_sessionmaker[AsyncSession]
) -> None:
    class StuckLLM(FakeLLM):
        async def stream(
            self, messages: list[Message], *, schema: dict[str, Any]
        ) -> AsyncGenerator[Delta, None]:
            await asyncio.sleep(60)
            async for delta in super().stream(messages, schema=schema):
                yield delta

    app.dependency_overrides[get_llm] = lambda: StuckLLM()
    quick = get_settings().model_copy(update={"llm_timeout_seconds": 0.05})
    app.dependency_overrides[get_settings] = lambda: quick
    response = await client.post(
        f"{ws.url}/answers",
        json={"question": "Can I get a refund?", "stream": False},
        headers=ws.owner.headers,
    )
    assert response.status_code == 504
    assert response.json()["error"]["code"] == "answer_timeout"
    assert await _count(factory) == 0


# ---------------------------------------------------------------- tickets


async def test_ticket_draft_uses_public_text_only(
    client: AsyncClient, ws: Workspace, llm: FakeLLM
) -> None:
    customer = await signup(client, "cust@acme.test", "Cust Omer")
    await add_member(client, ws.id, ws.owner, customer, role="member")
    ticket_id = await create_ticket(client, ws.id, customer, subject="Refund please")
    messages = f"{ws.url}/tickets/{ticket_id}/messages"
    for account, body, kind in (
        (ws.owner, "When did you pay?", "reply"),
        (customer, "I paid last week", "reply"),
        (ws.owner, "SECRET: known fraudster", "internal_note"),
    ):
        response = await client.post(
            messages, json={"body": body, "message_type": kind}, headers=account.headers
        )
        assert response.status_code == 201, response.text

    llm.replies = [GOOD_REPLY]
    response = await client.post(
        f"{ws.url}/tickets/{ticket_id}/answers", json={"stream": False}, headers=ws.owner.headers
    )
    assert response.status_code == 200, response.text
    assert response.json()["ticket_id"] == ticket_id
    prompt = "\n".join(message.content for message in llm.calls[0])
    assert "Subject: Refund please" in prompt
    assert "Support: When did you pay?" in prompt
    assert "Customer: I paid last week" in prompt
    assert "SECRET" not in prompt and "Cust Omer" not in prompt
    # A draft is not a message: nothing was posted to the ticket.
    listed = await client.get(messages, headers=customer.headers)
    assert listed.json()["total"] == 3


# ---------------------------------------------------------------- access


async def test_only_staff_can_use_answers(client: AsyncClient, ws: Workspace, llm: FakeLLM) -> None:
    answer = await ws.ask(client)
    ticket_id = await create_ticket(client, ws.id, ws.owner)
    member = await signup(client, "member@acme.test")
    await add_member(client, ws.id, ws.owner, member, role="member")
    agent = await signup(client, "agent@acme.test")
    await add_member(client, ws.id, ws.owner, agent, role="agent")
    outsider = await signup(client, "outsider@else.test")

    calls_before = len(llm.calls)
    for headers, status in ((member.headers, 403), (outsider.headers, 404), ({}, 401)):
        for method, path, body in (
            ("POST", "/answers", {"question": "refund?"}),
            ("POST", f"/tickets/{ticket_id}/answers", {}),
            ("GET", f"/answers/{answer['id']}", None),
            ("PUT", f"/answers/{answer['id']}/rating", {"rating": "good"}),
        ):
            response = await client.request(method, ws.url + path, json=body, headers=headers)
            assert response.status_code == status, (method, path, response.text)
    assert len(llm.calls) == calls_before

    response = await client.get(f"{ws.url}/answers/{answer['id']}", headers=agent.headers)
    assert response.status_code == 200


async def test_tenants_are_isolated(
    client: AsyncClient,
    ws: Workspace,
    llm: FakeLLM,
    factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    embedder: FakeEmbedder,
) -> None:
    answer = await ws.ask(client)
    ticket_id = await create_ticket(client, ws.id, ws.owner)
    other = await signup(client, "owner@other.test")
    other_id = await create_workspace(client, other, slug="other")
    other_url = f"/api/v1/workspaces/{other_id}"

    # Another workspace's answer and ticket do not exist here, even with a valid id.
    response = await client.get(f"{other_url}/answers/{answer['id']}", headers=other.headers)
    assert response.status_code == 404
    response = await client.put(
        f"{other_url}/answers/{answer['id']}/rating",
        json={"rating": "bad"},
        headers=other.headers,
    )
    assert response.status_code == 404
    response = await client.post(
        f"{other_url}/tickets/{ticket_id}/answers", json={}, headers=other.headers
    )
    assert response.status_code == 404

    # Nor does its knowledge reach this workspace's prompts.
    calls_before = len(llm.calls)
    response = await client.post(
        f"{other_url}/answers",
        json={"question": "Can I get a refund?", "stream": False},
        headers=other.headers,
    )
    assert response.json()["sources"] == []
    assert len(llm.calls) == calls_before


async def test_rating_and_validation(client: AsyncClient, ws: Workspace) -> None:
    answer = await ws.ask(client)
    url = f"{ws.url}/answers/{answer['id']}/rating"
    for rating, note in (("good", None), ("bad", "Wrong number of days")):
        response = await client.put(
            url, json={"rating": rating, "note": note}, headers=ws.owner.headers
        )
        assert response.status_code == 200
        assert (response.json()["rating"], response.json()["rating_note"]) == (rating, note)
    response = await client.put(url, json={"rating": "meh"}, headers=ws.owner.headers)
    assert response.status_code == 422
    response = await client.post(
        f"{ws.url}/answers", json={"question": ""}, headers=ws.owner.headers
    )
    assert response.status_code == 422
