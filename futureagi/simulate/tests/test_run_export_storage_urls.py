"""Run exports drop links to private storage objects and keep every other link."""

from simulate.services.run_export import _strip_private_storage_urls
from tfc.settings.settings import UPLOAD_BUCKET_NAME


def test_run_export_keeps_app_routes_and_drops_knowledge_base_objects():
    app_route = "https://app.example.com/model-hub/knowledge-base/files/?kb_id=1"
    docs_url = "https://docs.example.com/wiki/knowledge-base/rest-api-overview/"
    hosted_object = "https://storage.example.com/knowledge-base/kb-1/file-1.pdf"
    bucket_object = (
        f"https://storage.example.com/{UPLOAD_BUCKET_NAME}"
        "/knowledge-base/kb-1/file-1.pdf"
    )

    cleaned = _strip_private_storage_urls(
        {
            "route": app_route,
            "docs": docs_url,
            "file": hosted_object,
            "bucket_file": bucket_object,
            "links": [app_route, hosted_object],
            "note": f"see {app_route} and {hosted_object} now",
        }
    )

    # Links whose path only mentions knowledge-base/ further along are kept.
    assert cleaned["route"] == app_route
    assert cleaned["docs"] == docs_url
    # Storage objects under knowledge-base/ are removed, whether the key starts
    # the path or follows the bucket, and also from inside free text.
    assert "file" not in cleaned
    assert "bucket_file" not in cleaned
    assert cleaned["links"] == [app_route]
    assert cleaned["note"] == f"see {app_route} and  now"


def test_run_export_still_drops_harness_media_and_signed_urls():
    media = "https://storage.example.com/harness-trial-media/org-1/job-1/shot.png"
    bucket_media = (
        f"https://storage.example.com/{UPLOAD_BUCKET_NAME}"
        "/harness-trial-media/org-1/job-1/shot.png"
    )
    signed = "https://storage.example.com/other/key.png?X-Amz-Signature=abc"

    cleaned = _strip_private_storage_urls(
        {"media": media, "bucket_media": bucket_media, "signed": signed, "n": 1}
    )

    assert cleaned == {"n": 1}
