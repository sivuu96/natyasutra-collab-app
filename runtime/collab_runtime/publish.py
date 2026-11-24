"""The push setup for a session's clone, and the instructions that tell the agent what it may do there.

The agent runs its own git commands. The runtime only gives the clone a push credential, and only for a run that asked
for a push with the trigger. Git runs with hooks, fsmonitor and credential helpers switched off.
"""

import base64

from collab_runtime.github import GITHUB_WEB, _git

PROTECTED_REFS = frozenset({"main", "master"})
PUSH_TRIGGER = "#commit-push"

GIT_SAFETY = [
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "credential.helper=",
    "-c",
    "core.askPass=",
]


class PublishError(Exception):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.message = message


def _git_in(folder: str, args: list[str], token: str = ""):  # type: ignore[no-untyped-def]
    return _git(["git", *GIT_SAFETY, "-C", folder, *args], folder, token)


def forget_push_credential(folder: str) -> None:
    """Remove the push header left in a saved clone's config. Its token has expired, and a new one is set only when asked."""
    _git_in(folder, ["config", "--unset-all", "http.https://github.com/.extraheader"])


def write_instructions(ref: str, *, push_allowed: bool, push_requested: bool) -> str:
    base = (
        "You have full read and write access to the repository in your folder: you can read, edit, create and delete "
        "files and run commands there. Make the changes the user asked for."
    )
    if push_allowed:
        return base + (
            f" The user asked for a push. Commit your changes with a clear message, then push them with "
            f"`git push origin HEAD:refs/heads/{ref}`. Never push to main or master."
        )
    if push_requested:
        return base + (
            " The user asked for a push, but pushing is not available in this run. Say so in your reply, and do not "
            "try to push."
        )
    return base + (
        f" Do not commit or push unless the user's message contains {PUSH_TRIGGER}. Changes made in this run stay in its "
        "copy and are discarded when the run ends."
    )


def configure_push(folder: str, *, token: str, base_url: str = GITHUB_WEB) -> None:
    """Give the clone a credential for its own pushes, and a commit author. The token is written to the clone's config.

    The token lives in the clone for this run only. The agent can read it, so it is limited to one repository and
    expires within an hour. Raises PublishError if git cannot be configured.
    """
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    url = f"{base_url.rstrip('/')}/"
    steps = [
        ["config", f"http.{url}.extraHeader", f"Authorization: basic {basic}"],
        ["config", "user.name", "NatyaSutra agent"],
        ["config", "user.email", "agent@natyasutra.invalid"],
        ["config", "core.hooksPath", "/dev/null"],
    ]
    for args in steps:
        if _git_in(folder, args, token=token).returncode != 0:
            raise PublishError("git_config_failed")


__all__ = [
    "PROTECTED_REFS",
    "PUSH_TRIGGER",
    "PublishError",
    "configure_push",
    "forget_push_credential",
    "write_instructions",
]
