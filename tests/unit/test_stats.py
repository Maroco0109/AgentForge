"""Tests for the dashboard statistics routes."""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.exc import StatementError

from backend.shared.models import (
    Conversation,
    Message,
    MessageRole,
    PipelineExecution,
    PipelineExecutionStatus,
    User,
    UserDailyCost,
)


@pytest_asyncio.fixture
async def auth_headers(client):
    """Register a user and return auth headers."""
    resp = await client.post(
        "/api/v1/auth/register",
        json={
            "email": "stats@test.com",
            "password": "TestPass1",
            "display_name": "Stats User",
        },
    )
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


@pytest_asyncio.fixture
async def usage(auth_headers, test_session):
    """Two messages and a cost today, one message and a cost 10 days ago, one run."""
    user = (
        await test_session.execute(select(User).where(User.email == "stats@test.com"))
    ).scalar_one()
    # As the database stores it: UTC without a timezone. Read once, so that midnight
    # cannot fall between the rows.
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    conversation = Conversation(id=uuid.uuid4(), user_id=user.id, title="Stats")
    test_session.add(conversation)
    for age in (0, 0, 10):
        test_session.add(
            Message(
                conversation_id=conversation.id,
                role=MessageRole.USER,
                content="hi",
                created_at=now - timedelta(days=age),
            )
        )
    for age, cost in ((0, 0.5), (10, 0.25)):
        test_session.add(
            UserDailyCost(
                user_id=user.id,
                date=(now - timedelta(days=age)).strftime("%Y-%m-%d"),
                total_cost=cost,
            )
        )
    test_session.add(
        PipelineExecution(
            user_id=user.id,
            design_name="Design",
            status=PipelineExecutionStatus.COMPLETED,
            agent_count=2,
        )
    )
    await test_session.commit()


@pytest.mark.asyncio
async def test_usage_history_counts_messages_per_day(client, auth_headers, usage):
    """The query runs with a naive UTC start time and counts each day's messages."""
    response = await client.get(
        "/api/v1/stats/usage-history?days=30", headers=auth_headers
    )

    assert response.status_code == 200
    assert [(i["cost"], i["request_count"]) for i in response.json()] == [
        (0.25, 1),
        (0.5, 2),
    ]


@pytest.mark.asyncio
async def test_usage_history_leaves_out_days_before_the_range(
    client, auth_headers, usage
):
    """Only the requested number of days is returned."""
    response = await client.get(
        "/api/v1/stats/usage-history?days=5", headers=auth_headers
    )

    assert response.status_code == 200
    assert [(i["cost"], i["request_count"]) for i in response.json()] == [(0.5, 2)]


@pytest.mark.asyncio
async def test_summary_and_pipeline_history(client, auth_headers, usage):
    """The other two dashboard requests succeed as well."""
    summary = await client.get("/api/v1/stats/summary", headers=auth_headers)
    history = await client.get("/api/v1/stats/pipeline-history", headers=auth_headers)

    assert summary.status_code == 200
    assert summary.json() == {
        "total_conversations": 1,
        "total_messages": 3,
        "total_templates": 0,
        "total_pipelines": 1,
    }
    assert history.status_code == 200
    assert [run["design_name"] for run in history.json()] == ["Design"]


@pytest.mark.asyncio
async def test_sqlite_refuses_timezone_aware_values(test_session):
    """The guard in conftest works. Without it these tests miss PostgreSQL failures."""
    query = select(Message).where(Message.created_at >= datetime.now(timezone.utc))

    with pytest.raises(StatementError, match="timezone-aware"):
        await test_session.execute(query)
