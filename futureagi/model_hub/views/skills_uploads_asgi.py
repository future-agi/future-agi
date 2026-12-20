"""Limit Skills imports before Django ASGI's own whole-request body spool."""

from model_hub.services.skills_hub import limits
from tfc.utils.asgi_uploads import http_path, serve_bounded_upload

_IMPORT_PATHS = {
    "/model-hub/skills/import",
    "/model-hub/skills/import/preview",
    "/model-hub/skills/import/plans",
    "/model-hub/skills/intake/preview",
}


class SkillsImportBodyLimit:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if http_path(scope).rstrip("/") not in _IMPORT_PATHS:
            return await self.app(scope, receive, send)
        await serve_bounded_upload(
            self.app,
            scope,
            receive,
            send,
            limit=limits.MAX_MULTIPART_BYTES,
            message="The upload exceeds the file or import size limit.",
        )
