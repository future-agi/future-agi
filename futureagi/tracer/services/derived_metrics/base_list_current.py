"""The pin-bound list lane, which stays closed: every list reads current spans.

The ``list_current_*`` tables were a second copy of the newest span rows. They
spared ClickHouse a deduplication on every list read. TrajectDB keeps one state
per span, so ``spans`` itself is that current state and nothing writes a copy.

The class remains because the list builders accept one and ask it first. Neither
a publication, a live pin nor a caller's flag can qualify a read here.
"""

from uuid import UUID


class CurrentFactsRead:
    """A request's handle on the retired lane. It never permits a read."""

    def __init__(self, manifest, org_id):
        self.manifest = manifest
        self.org_id = org_id
        self.active = True

    def permits(self, project_id: str | UUID) -> bool:
        return False

    def permits_user_activity(self, project_id: str | UUID) -> bool:
        return False

    def rows(self, *, members=False):
        raise ValueError("lists read the current spans, not a published copy")

    def session_ctes(self, builder, params, *, candidate_session_ids=()):
        self.rows()
