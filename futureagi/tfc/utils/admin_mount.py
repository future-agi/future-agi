from django.conf import settings


def is_admin_path(path_info: str) -> bool:
    """Match the admin mount, including its slash redirect and descendants."""
    if not settings.DJANGO_ADMIN_ENABLED:
        return False
    mount = f"/{settings.DJANGO_ADMIN_PATH}"
    return path_info == mount[:-1] or path_info.startswith(mount)
