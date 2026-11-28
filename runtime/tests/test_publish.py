"""The write token's scope, the edit rules for a write run, and the push setup and instructions for the agent's clone."""

import json
import subprocess

import httpx

from collab_runtime.github import installation_token
from collab_runtime.harness import build_claude_args, git_dir_denials, tool_rules


def test_the_write_token_is_a_contents_write_token_for_one_repository() -> None:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(201, json={"token": "t"})

    installation_token(
        httpx.Client(transport=httpx.MockTransport(handler)),
        app_id="1",
        installation_id="2",
        private_key_pem=pem,
        repo_full_name="owner/name",
        write=True,
    )
    assert seen["body"] == {"repositories": ["name"], "permissions": {"contents": "write", "workflows": "write"}}


def test_a_write_run_may_edit_its_folder_but_not_git_and_a_read_run_may_not_edit(tmp_path) -> None:
    folder = str(tmp_path / "repo")
    read_only = build_claude_args(["claude"], model="m", prompt="p", folder=folder)
    writing = build_claude_args(["claude"], model="m", prompt="p", folder=folder, write=True)

    assert not any(rule.startswith(("Edit(", "Write(")) for rule in tool_rules(folder))
    assert not any(part.startswith(("Edit(", "Write(")) for part in read_only)
    allowed = writing[writing.index("--allowedTools") + 1 : writing.index("--disallowedTools")]
    assert any(rule.startswith("Edit(") for rule in allowed)
    assert all(rule in writing for rule in git_dir_denials(folder))
    assert writing[writing.index("--disallowedTools") + 1 : writing.index("--disallowedTools") + 3] == git_dir_denials(folder)


def test_configure_push_sets_the_clone_credential_and_author(tmp_path) -> None:
    from collab_runtime.publish import configure_push

    folder = str(tmp_path)
    subprocess.run(["git", "init", "-q", folder], check=True)
    configure_push(folder, token="SECRET-WRITE-TOKEN")

    def config(key: str) -> str:
        return subprocess.run(
            ["git", "-C", folder, "config", "--get", key], capture_output=True, text=True, check=False
        ).stdout.strip()

    header = config("http.https://github.com/.extraheader")
    assert header.startswith("Authorization: basic ")
    assert "SECRET-WRITE-TOKEN" not in header  # the token is base64 encoded in the header, not stored as plain text
    assert config("user.name") == "NatyaSutra agent"
    assert config("core.hooksPath") == "/dev/null"


def test_write_instructions_say_what_the_run_may_do() -> None:
    from collab_runtime.publish import PUSH_TRIGGER, write_instructions

    allowed = write_instructions("feature-x", push_allowed=True, push_requested=True)
    assert "git push origin HEAD:refs/heads/feature-x" in allowed and "Never push to main" in allowed
    refused = write_instructions("feature-x", push_allowed=False, push_requested=True)
    assert "not available in this run" in refused and "git push" not in refused
    idle = write_instructions("feature-x", push_allowed=False, push_requested=False)
    assert PUSH_TRIGGER in idle and "git push origin" not in idle
    assert "full read and write access" in idle
