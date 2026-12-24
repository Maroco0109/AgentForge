"""Fixtures for harness tests that run the real API, tool server and containers."""

import asyncio
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.gateway.auth import get_current_user
from backend.gateway.main import app
from backend.harness import bundle
from backend.harness.service import HarnessService
from backend.shared.config import settings
from backend.shared.models import Base, Harness, HarnessVersion, User
from tests import harness_fake_claude
from tests.unit.harness_fixtures import sample, write_inputs

OWNER = "owner@example.com"


@pytest.fixture(scope="session")
def docker_image():
    if shutil.which("docker") is None or subprocess.run(["docker", "info"], capture_output=True).returncode:
        pytest.skip("Docker is not running")
    name = settings.HARNESS_SANDBOX_IMAGE
    if subprocess.run(["docker", "image", "inspect", name], capture_output=True).returncode:
        subprocess.run(["docker", "pull", "-q", name], check=True, capture_output=True)


class World:
    """The running app as the owner sees it."""

    def __init__(self, tmp_path: Path, http: AsyncClient, service: HarnessService, owner: User):
        self.tmp, self.http, self.service, self.owner = tmp_path, http, service, owner

    def behave(self, code: str) -> None:
        settings.HARNESS_CLAUDE_BIN = harness_fake_claude.install(self.tmp / "bin", code)

    async def publish(self, harness=None) -> uuid.UUID:
        """Approve a sample harness directly, for tests that start at the work stage."""
        harness = harness or sample()
        draft, digest = bundle.write_draft(harness, str(uuid.uuid4()))
        bundle.publish(draft, digest, harness.name, 1, {})
        async with self.service.sessions() as db:
            row = Harness(user_id=self.owner.id, slug=harness.name, title=harness.title)
            db.add(row)
            await db.flush()
            version = HarnessVersion(harness_id=row.id, number=1, content_hash=digest, report={})
            db.add(version)
            await db.commit()
            return version.id

    async def call(self, method: str, path: str, expect: int | None = None, **kwargs):
        response = await self.http.request(method, f"/api/v1/harness{path}", **kwargs)
        assert expect is None or response.status_code == expect, response.text
        return response

    async def chat(self, mode="work", version_id=None, folder=True) -> str:
        body = {"mode": mode, "version_id": version_id and str(version_id)}
        chat_id = (await self.call("POST", "/chats", 201, json=body)).json()["id"]
        if folder:
            path = str(write_inputs(self.tmp / "work"))
            await self.call("PUT", f"/chats/{chat_id}/folder", 200, json={"path": path})
        return chat_id

    async def say(self, chat_id: str, text: str) -> list[dict]:
        start = await self.last_id(chat_id)
        await self.call("POST", f"/chats/{chat_id}/messages", 202, json={"text": text})
        return await self.settle(chat_id, start)

    def log(self, kind: str) -> str:
        """Every prompt the scripted model got for one kind of call."""
        path = self.tmp / "bin" / f"{kind}.log"
        return path.read_text() if path.exists() else ""

    async def last_id(self, chat_id: str) -> int:
        events = (await self.call("GET", f"/chats/{chat_id}/events")).json()["events"]
        return events[-1]["id"] if events else 0

    async def settle(self, chat_id: str, after: int = 0) -> list[dict]:
        """Wait for the chat's run to end and return its new events."""
        for _ in range(1200):
            page = (await self.call("GET", f"/chats/{chat_id}/events?after={after}")).json()
            if not page["running"]:
                # pytest shows this only when the test fails.
                print("run failed:", pick(page["events"], "run_failed") or "no")
                return page["events"]
            await asyncio.sleep(0.05)
        raise AssertionError("run did not end")


def pick(events: list[dict], kind: str) -> list[dict]:
    return [e["data"] for e in events if e["kind"] == kind]


@pytest_asyncio.fixture
async def world(tmp_path, monkeypatch, docker_image):
    monkeypatch.setattr(settings, "HARNESS_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(settings, "HARNESS_OWNER_EMAIL", OWNER)
    monkeypatch.setattr(settings, "HARNESS_CLAUDE_BIN", "/nonexistent/claude")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'h.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    owner = User(id=uuid.uuid4(), email=OWNER, hashed_password="x", display_name="Owner")
    async with sessions() as db:
        db.add(owner)
        await db.commit()
    service = HarnessService(sessions)
    await service.start()
    app.state.harness = service
    app.dependency_overrides[get_current_user] = lambda: owner
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        made = World(tmp_path, http, service, owner)
        yield made
    app.dependency_overrides.clear()
    app.state.harness = None
    await made.service.stop()  # a test may have started another one
    await engine.dispose()
