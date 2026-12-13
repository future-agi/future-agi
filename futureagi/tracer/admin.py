from django.contrib import admin

from tracer.models.topics import (
    Topic,
    TopicConfig,
    TopicEdit,
    TopicReviewItem,
    TopicTaxonomyVersion,
)


class _TopicsAdmin(admin.ModelAdmin):
    """No deletes from a Topics admin's own pages: the bulk action would
    remove rows outright, and a soft-deleted config would keep its project
    from being configured again. Turn Topics off instead. Deleting a parent
    asks this admin too, and must still cascade. For the same reason the
    soft-delete fields are never edited here, and a stored row keeps its
    project."""

    def get_readonly_fields(self, request, obj=None):
        fixed: tuple[str, ...] = ("deleted", "deleted_at")
        if obj is not None:
            fixed = ("project", *fixed)
        return (*super().get_readonly_fields(request, obj), *fixed)

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        return actions

    def has_delete_permission(self, request, obj=None):
        match = getattr(request, "resolver_match", None)
        own_pages = f"{self.opts.app_label}_{self.opts.model_name}_"
        if match is not None and (match.url_name or "").startswith(own_pages):
            return False
        return super().has_delete_permission(request, obj)


class _ReadOnlyTopicsAdmin(_TopicsAdmin):
    # Topics, their edits and review items change only through the Topics
    # services, which set the human lock and record each edit, so the admin
    # only shows them.
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(TopicConfig)
class TopicConfigAdmin(_TopicsAdmin):
    list_display = ("project", "enabled", "status", "redact_pii", "updated_at")
    list_filter = ("enabled", "status", "redact_pii")
    readonly_fields = ("created_at", "updated_at")


@admin.register(TopicTaxonomyVersion)
class TopicTaxonomyVersionAdmin(_TopicsAdmin):
    list_display = ("project", "lens", "version", "source", "frozen_at")
    list_filter = ("source",)
    readonly_fields = ("created_at", "updated_at")


@admin.register(Topic)
class TopicAdmin(_ReadOnlyTopicsAdmin):
    list_display = ("name", "project", "lens", "status", "origin", "human_locked")
    list_filter = ("status", "origin", "human_locked")
    search_fields = ("name",)


@admin.register(TopicEdit)
class TopicEditAdmin(_ReadOnlyTopicsAdmin):
    """Topic edits are only ever added, so the admin shows them read-only."""

    list_display = ("op", "project", "lens", "actor", "at")
    list_filter = ("op",)


@admin.register(TopicReviewItem)
class TopicReviewItemAdmin(_ReadOnlyTopicsAdmin):
    list_display = ("proposed_name", "project", "lens", "state", "sessions")
    list_filter = ("state",)
    search_fields = ("proposed_name",)
