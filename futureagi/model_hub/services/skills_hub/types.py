"""Shared service inputs and results; no HTTP or persistence side effects."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, TypedDict

if TYPE_CHECKING:
    from accounts.models.user import OrgApiKey, User
    from model_hub.models.skills_hub import HubSkill, HubSkillVersion


class FileInput(TypedDict):
    path: str
    content: str


class FileRef(TypedDict):
    """A push item naming bytes that an earlier version of the skill holds."""

    path: str
    sha256: str


@dataclass(frozen=True)
class Actor:
    user: User | None
    api_key: OrgApiKey | None
    # The caller is a model: MCP or the in-app agent.
    agent: bool = False


MISSING = object()


@dataclass
class PublishResult:
    version: HubSkillVersion
    unchanged: bool
    checks: dict
    release_revision: int = 0
    evidence: dict | None = None


@dataclass
class ResolvedSkill:
    skill: HubSkill
    version: HubSkillVersion
    requested: dict
