from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

# Settings every command in a hosted E2B sandbox runs with, whatever the caller asked for. Like
# PATH, they are passed with each command rather than counted on to arrive from the image's ENV.
# ALK_HANDLER_ISOLATION runs environment-authored handlers, setup and checks in their own user
# namespace. It is passed explicitly so the setting depends neither on the image's ENV nor on the
# agent-learning-kit's default.
#
# ALK_BUILD_ID is not among them: the platform holds the E2B template's build, which is not the
# kit revision the image was built from, and has no source for that revision of its own.
PLATFORM_COMMAND_ENV: Mapping[str, str] = MappingProxyType(
    {"ALK_HANDLER_ISOLATION": "namespace"}
)


def hosted_command_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment a hosted sandbox command runs with: the caller's settings, then the
    platform's. The platform's are applied last, so a caller cannot weaken or clear them."""
    return {**(env or {}), **PLATFORM_COMMAND_ENV}
