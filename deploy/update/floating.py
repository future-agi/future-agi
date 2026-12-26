"""Images a Compose model would run at whatever the registry serves that day.

A `latest` or untagged reference without a digest is not a release: two pulls
of it can fetch different code. The shipped compose files pin every image, but
a compose override or an env value can still select a floating one. bin/update
refuses to apply a release while one of the other (non Future AGI) services
would run such an image, unless the operator opts in with
FI_ALLOW_FLOATING_IMAGES=1 in the shell or the env file. Future AGI services
are not checked here: the release plan pins them to the signed manifest's tags
and digests (Updater._check_config).
"""

from __future__ import annotations

from typing import Any, Collection, List, Mapping, Optional, Tuple

from .manifest import ManifestError, parse_image_ref

ALLOW_VARIABLE = "FI_ALLOW_FLOATING_IMAGES"
_TRUE = ("1", "true", "yes")


def is_floating(image: str) -> bool:
    """Whether `image` names no digest and no tag, or the tag `latest`."""

    try:
        ref = parse_image_ref(image)
    except ManifestError:
        # Compose refuses an invalid reference itself; it is not a floating one.
        return False
    if ref.digest:
        return False
    return not ref.tag or ref.tag == "latest"


def floating_images(config: Mapping[str, Any], skip: Collection[str] = ()) -> List[Tuple[str, str]]:
    """(service, image) for each service of a resolved Compose model whose image floats.

    Services named in `skip` and services Compose builds from the checkout
    (a `build:` section) are left out.
    """

    found: List[Tuple[str, str]] = []
    for name, service in sorted((config.get("services") or {}).items()):
        if name in skip or not isinstance(service, Mapping) or "build" in service:
            continue
        image = service.get("image")
        if isinstance(image, str) and image and is_floating(image):
            found.append((name, image))
    return found


def floating_allowed(*sources: Optional[Mapping[str, str]]) -> bool:
    """Whether FI_ALLOW_FLOATING_IMAGES is 1, true or yes in any of `sources`."""

    for source in sources:
        value = (source or {}).get(ALLOW_VARIABLE)
        if isinstance(value, str) and value.strip().lower() in _TRUE:
            return True
    return False
