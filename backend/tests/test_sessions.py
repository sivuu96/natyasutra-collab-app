"""Dedicated agent sessions: turns, one turn at a time, privacy, sharing, and closing."""

import uuid
from collections.abc import Callable
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from helpers import API, add_member, create_project, csrf_headers, general_channel, register

from app.models.agents import Agent, AgentInvocation, ProjectAgent
from app.models.enums import InvocationStatus

HANDLE = "session-claude"


@pytest.fixture
def world(app: FastAPI, client_factory: Callable[[], TestClient]) -> dict[str, Any]:
    owner = client_factory()
    owner_user = register(owner, "session-owner@example.com", "Owner")
    project = create_project(owner, "Session Project")
    pid = project["id"]
    member = client_factory()
    member_user = register(member, "session-member@example.com", "Member")
    add_member(owner, pid, "session-member@example.com", role="member")
    with app.state.session_factory() as db:
        agent = Agent(
            owner_user_id=uuid.UUID(owner_user["id"]),
            handle=HANDLE,
            display_name="Session Claude",
            harness="claude_code",
        )
        db.add(agent)
        db.flush()
        db.add(ProjectAgent(project_id=uuid.UUID(pid), agent_id=agent.id, added_by_user_id=uuid.UUID(owner_user["id"])))
        db.commit()
        agent_id = str(agent.id)
    return {
        "app": app,
        "owner": owner,
        "member": member,
        "member_user": member_user,
        "pid": pid,
        "channel": general_channel(owner, pid),
        "agent_id": agent_id,
    }


def open_session(w: dict[str, Any], visibility: str = "private") -> dict[str, Any]:
    response = w["owner"].post(
        f"{API}/projects/{w['pid']}/sessions",
        json={"agent_id": w["agent_id"], "title": "Architecture", "visibility": visibility},
        headers=csrf_headers(w["owner"]),
    )
    assert response.status_code == 201, response.text
    return response.json()


def send_turn(client: TestClient, w: dict[str, Any], session_id: str, body: str) -> Any:
    return client.post(
        f"{API}/projects/{w['pid']}/sessions/{session_id}/turns",
        json={"body": body},
        headers=csrf_headers(client),
    )


def test_a_turn_queues_a_run_in_the_session(world: dict[str, Any]) -> None:
    session = open_session(world)

    response = send_turn(world["owner"], world, session["id"], "Review the schema.")

    assert response.status_code == 201, response.text
    assert response.json()["status"] == InvocationStatus.QUEUED.value
    with world["app"].state.session_factory() as db:
        invocation = db.get(AgentInvocation, uuid.UUID(response.json()["invocation_id"]))
        assert invocation is not None
        assert str(invocation.session_id) == session["id"]
        assert invocation.prompt == "Review the schema."


def test_a_second_turn_waits_until_the_first_is_finished(world: dict[str, Any]) -> None:
    session = open_session(world)
    assert send_turn(world["owner"], world, session["id"], "first").status_code == 201

    second = send_turn(world["owner"], world, session["id"], "second")

    assert second.status_code == 409
    assert second.json()["detail"] == "A turn is already in progress"


def test_a_private_session_is_hidden_from_other_members(world: dict[str, Any]) -> None:
    session = open_session(world, visibility="private")

    assert world["member"].get(f"{API}/projects/{world['pid']}/sessions/{session['id']}").status_code == 404
    assert world["member"].get(f"{API}/projects/{world['pid']}/sessions/{session['id']}/messages").status_code == 404
    listed = world["member"].get(f"{API}/projects/{world['pid']}/sessions").json()
    assert all(item["id"] != session["id"] for item in listed)


def test_a_shared_session_is_readable_by_members_but_not_writable(world: dict[str, Any]) -> None:
    session = open_session(world, visibility="project")

    assert world["member"].get(f"{API}/projects/{world['pid']}/sessions/{session['id']}/messages").status_code == 200
    denied = send_turn(world["member"], world, session["id"], "can I write?")
    assert denied.status_code == 403


def test_making_a_session_shared_lets_members_read_it(world: dict[str, Any]) -> None:
    session = open_session(world, visibility="private")

    changed = world["owner"].post(
        f"{API}/projects/{world['pid']}/sessions/{session['id']}/visibility",
        json={"visibility": "project"},
        headers=csrf_headers(world["owner"]),
    )

    assert changed.status_code == 200
    assert world["member"].get(f"{API}/projects/{world['pid']}/sessions/{session['id']}").status_code == 200


def test_a_closed_session_takes_no_turns(world: dict[str, Any]) -> None:
    session = open_session(world)
    closed = world["owner"].post(
        f"{API}/projects/{world['pid']}/sessions/{session['id']}/close", headers=csrf_headers(world["owner"])
    )
    assert closed.status_code == 200

    response = send_turn(world["owner"], world, session["id"], "still there?")

    assert response.status_code == 409
    assert response.json()["detail"] == "This session is closed"


def test_a_member_cannot_close_someone_elses_session(world: dict[str, Any]) -> None:
    session = open_session(world, visibility="project")

    response = world["member"].post(
        f"{API}/projects/{world['pid']}/sessions/{session['id']}/close", headers=csrf_headers(world["member"])
    )

    assert response.status_code == 403


def test_my_agents_lists_only_the_agents_you_own(world: dict[str, Any]) -> None:
    owned = world["owner"].get(f"{API}/me/agents")
    assert owned.status_code == 200, owned.text
    assert [a["handle"] for a in owned.json()] == [HANDLE]
    assert world["member"].get(f"{API}/me/agents").json() == []


def _member_shares_a_session(w: dict[str, Any], visibility: str = "project") -> dict[str, Any]:
    response = w["member"].post(
        f"{API}/projects/{w['pid']}/sessions",
        json={"agent_id": w["agent_id"], "title": "Member's chat", "visibility": visibility},
        headers=csrf_headers(w["member"]),
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_a_project_owner_can_send_in_a_shared_session_someone_else_started(world: dict[str, Any]) -> None:
    session = _member_shares_a_session(world)

    response = send_turn(world["owner"], world, session["id"], "Owner follow-up.")

    assert response.status_code == 201, response.text
    with world["app"].state.session_factory() as db:
        invocation = db.get(AgentInvocation, uuid.UUID(response.json()["invocation_id"]))
        assert invocation is not None and invocation.requested_by_user_id is not None
    listed = world["owner"].get(f"{API}/projects/{world['pid']}/sessions").json()
    seen = next(item for item in listed if item["id"] == session["id"])
    assert seen["is_owner"] is False
    assert seen["can_send"] is True


def test_the_session_starter_keeps_sending_and_other_members_still_cannot(
    world: dict[str, Any], client_factory: Callable[[], TestClient]
) -> None:
    session = _member_shares_a_session(world)
    assert send_turn(world["member"], world, session["id"], "Starter.").status_code == 201

    bystander = client_factory()
    register(bystander, "session-bystander@example.com", "Bystander")
    add_member(world["owner"], world["pid"], "session-bystander@example.com", role="member")

    assert send_turn(bystander, world, session["id"], "Can I?").status_code == 403
    listed = bystander.get(f"{API}/projects/{world['pid']}/sessions").json()
    seen = next(item for item in listed if item["id"] == session["id"])
    assert seen["can_send"] is False


def test_a_project_admin_cannot_send_in_someone_elses_shared_session(
    world: dict[str, Any], client_factory: Callable[[], TestClient]
) -> None:
    session = _member_shares_a_session(world)
    admin = client_factory()
    register(admin, "session-admin@example.com", "Admin")
    add_member(world["owner"], world["pid"], "session-admin@example.com", role="admin")

    assert send_turn(admin, world, session["id"], "Admin here.").status_code == 403


def test_a_project_owner_cannot_see_or_send_in_someone_elses_private_session(world: dict[str, Any]) -> None:
    session = _member_shares_a_session(world, visibility="private")

    assert world["owner"].get(f"{API}/projects/{world['pid']}/sessions/{session['id']}").status_code == 404
    assert send_turn(world["owner"], world, session["id"], "Hello?").status_code == 404


def test_a_turn_uses_the_default_model_unless_one_is_chosen(world: dict[str, Any]) -> None:
    session = open_session(world)

    response = send_turn(world["owner"], world, session["id"], "no model chosen")

    assert response.status_code == 201, response.text
    with world["app"].state.session_factory() as db:
        invocation = db.get(AgentInvocation, uuid.UUID(response.json()["invocation_id"]))
        assert invocation is not None
        assert invocation.model == "claude-haiku-5-5"


def test_each_turn_can_choose_its_own_model_even_in_an_older_session(world: dict[str, Any]) -> None:
    session = open_session(world)
    first = send_turn(world["owner"], world, session["id"], "first")
    with world["app"].state.session_factory() as db:
        done = db.get(AgentInvocation, uuid.UUID(first.json()["invocation_id"]))
        assert done is not None
        done.status = InvocationStatus.COMPLETED.value
        done.model = None  # a turn from before models could be chosen
        db.commit()

    second = world["owner"].post(
        f"{API}/projects/{world['pid']}/sessions/{session['id']}/turns",
        json={"body": "second", "model": "claude-opus-5-5"},
        headers=csrf_headers(world["owner"]),
    )

    assert second.status_code == 201, second.text
    with world["app"].state.session_factory() as db:
        invocation = db.get(AgentInvocation, uuid.UUID(second.json()["invocation_id"]))
        assert invocation is not None
        assert invocation.model == "claude-opus-5-5"


def test_a_model_that_is_not_on_the_list_is_refused(world: dict[str, Any]) -> None:
    session = open_session(world)

    response = world["owner"].post(
        f"{API}/projects/{world['pid']}/sessions/{session['id']}/turns",
        json={"body": "hi", "model": "gpt-4"},
        headers=csrf_headers(world["owner"]),
    )

    assert response.status_code == 422
    assert world["owner"].get(f"{API}/projects/{world['pid']}/sessions/{session['id']}/messages").json() == []


def test_the_model_list_names_the_default(world: dict[str, Any]) -> None:
    listed = world["owner"].get(f"{API}/agent-models")

    assert listed.status_code == 200
    ids = [item["id"] for item in listed.json()]
    assert ids == ["claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5", "claude-fable-5-2"]
    assert [item["id"] for item in listed.json() if item["is_default"]] == ["claude-haiku-5-5"]


def test_a_saved_reply_shows_the_model_that_wrote_it(world: dict[str, Any]) -> None:
    from app.models.sessions import AgentSessionMessage

    session = open_session(world)
    sent = send_turn(world["owner"], world, session["id"], "Which model?")
    invocation_id = uuid.UUID(sent.json()["invocation_id"])
    with world["app"].state.session_factory() as db:
        invocation = db.get(AgentInvocation, invocation_id)
        assert invocation is not None
        invocation.model = "claude-sonnet-5-5"
        db.add(
            AgentSessionMessage(
                session_id=uuid.UUID(session["id"]),
                project_id=uuid.UUID(world["pid"]),
                role="agent",
                agent_id=invocation.agent_id,
                invocation_id=invocation_id,
                body="An answer.",
            )
        )
        db.commit()

    messages = world["owner"].get(f"{API}/projects/{world['pid']}/sessions/{session['id']}/messages").json()

    assert [(m["role"], m["model"]) for m in messages] == [("user", None), ("agent", "Sonnet 5.5")]
