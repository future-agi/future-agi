from django.conf import settings


def is_admin_path(path_info: str) -> bool:
    """Match paths beneath the enabled Django admin mount."""
    return settings.DJANGO_ADMIN_ENABLED and path_info.startswith(
        f"/{settings.DJANGO_ADMIN_PATH}"
    )
