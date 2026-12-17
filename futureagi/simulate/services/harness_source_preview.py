"""Bounded source details that an authorized reviewer can inspect."""

from __future__ import annotations

import re
from pathlib import PurePath
from typing import Any

from simulate.constants.harness_environment import (
    STAGE_APPLYING_SOURCES,
    STAGE_READING_SOURCES,
    STAGE_SOURCE_NEEDS_REPAIR,
    STAGE_SOURCE_READ_FAILED,
    STATUS_APPLYING_SOURCES,
    STATUS_NEEDS_REVIEW,
    STATUS_READING_SOURCES,
    STATUS_SOURCE_FAILED,
)

STATEMENT_PREVIEW_LIMIT = 2000

# Blocking diagnostic codes that represent actionable in-review choices rather than a
# failed source read. Everything else with severity="blocking" indicates the file
# could not be read or processed.
REPAIRABLE_DIAGNOSTIC_CODES = frozenset(
    {
        "source_privacy_unresolved",
        "source_schema_ambiguous",
        "source_schema_needs_repair",
    }
)

_DEFAULT_DIAGNOSTIC_MESSAGES: dict[str, str] = {
    "source_parse_failed": (
        "This file couldn't be read. Check that it isn't corrupted or in an unsupported format."
    ),
    "source_no_extractable_text": (
        "No readable text was found in this file. Upload a copy with selectable text."
    ),
    "source_too_large": (
        "This file exceeds the supported size limit. Trim or split it and upload again."
    ),
    "source_unsupported_type": "This file format isn't supported for the selected role.",
    "source_format_unsupported": (
        "This file format isn't supported for the selected role."
    ),
    "source_parser_dependency_missing": (
        "PDF reading isn't available on the server right now. Try again later or remove this file."
    ),
    "source_content_flagged": (
        "Content safety checks flagged this file. Review its contents before uploading again."
    ),
    "source_privacy_unresolved": (
        "Personal data needs review before this file can be used."
    ),
    "source_schema_ambiguous": "Choose the table to use for these records.",
    "source_schema_needs_repair": "Review the column types and row identifier.",
    "source_processor_unavailable": (
        "The source reader is temporarily unavailable. Try again in a moment, or remove this file."
    ),
    "source_prepare_dispatch_failed": (
        "Reading the sources couldn't be scheduled. Try again in a moment."
    ),
    "source_read_timed_out": (
        "Reading this file took too long. Split it into smaller files, or try again."
    ),
    "source_text_unstorable": (
        "Some text in this file couldn't be saved. Re-export or save a fresh copy and upload it again."
    ),
    "source_processor_invalid": (
        "The source reader returned an unexpected response. Try again, or remove this file."
    ),
    "source_processor_failed": (
        "The source reader encountered an error while processing this file. Try again, or remove this file."
    ),
    "source_processor_empty_response": (
        "The source reader returned no response for this file. Try again, or remove this file."
    ),
    "source_request_invalid": (
        "This file couldn't be processed as uploaded. Check the file and upload it again."
    ),
    "source_snapshot_invalid": (
        "The source reader returned an incomplete result. Try again, or remove this file."
    ),
    "source_content_unavailable": (
        "The uploaded file couldn't be read. Upload it again or remove it."
    ),
    "source_limit_exceeded": (
        "The selected files exceed the limit (up to 100 files, 25 MB each, 200 MB total)."
    ),
    "source_workbook_invalid": (
        "This spreadsheet couldn't be read. Upload a valid .xlsx or CSV file."
    ),
    "source_workbook_multiple_sheets": (
        "This workbook has multiple worksheets. Export each worksheet as a separate CSV and upload them."
    ),
    "source_workbook_needs_repair": (
        "This workbook needs changes before it can be read. Save each worksheet as a separate CSV."
    ),
    "source_selection_empty": "No readable files were selected.",
    "source_duplicate": (
        "The same source was included more than once. Remove the duplicate and try again."
    ),
}

_PARSE_FAILED_EXACT: dict[str, str] = {
    "Password-protected PDF files are not supported": (
        "Password-protected PDFs can't be read. Remove the password and upload it again."
    ),
    "The PDF could not be read": (
        "This PDF couldn't be read. Export or save it as a standard PDF and upload it again."
    ),
    "The CSV file is empty": "This CSV file is empty.",
    "The CSV header is malformed": (
        "The CSV header row is malformed. Check quotes and commas and upload it again."
    ),
    "CSV headers must be nonempty": "Every CSV column needs a header name.",
    "CSV headers must be unique": (
        "CSV column headers must be unique. Rename duplicate columns and upload it again."
    ),
    "The JSON file is invalid": (
        "This file isn't valid JSON. Fix the JSON syntax and upload it again."
    ),
    "The JSON top level must be an array of objects": (
        "The JSON file must be a top-level array of objects."
    ),
    "No record fields could be read": (
        "No usable record columns could be read from this file."
    ),
}
_PARSE_FAILED_MAPPED = frozenset(_PARSE_FAILED_EXACT.values())

_NO_TEXT_PDF_MESSAGE = (
    "No readable text was found in this PDF (it may be scanned or image-only). "
    "Upload a text-based PDF."
)
_NO_TEXT_REFERENCE_MESSAGE = "This file contains no text."
_TOO_LARGE_25MB_MESSAGE = (
    "This file exceeds the 25 MB per-file limit. Trim or split it and upload again."
)
_TOO_LARGE_10MB_TEXT_MESSAGE = (
    "The extracted text exceeds the 10 MB limit. Split the document into smaller files."
)
_TOO_LARGE_DECOMPRESSION_MESSAGE = "This PDF expanded past the safe reading limit. Save a simpler copy and upload again."
_TOO_LARGE_200MB_MESSAGE = (
    "The selected files exceed the 200 MB total limit. Remove some files and try again."
)
_UNSUPPORTED_POLICY_MESSAGE = (
    "Policy sources must be PDF files; reference sources must be PDF or plain text."
)
_UNSUPPORTED_RECORDS_MESSAGE = "Record sources must be CSV or JSON files."
_CONTENT_MISSING_MESSAGE = (
    "The uploaded file couldn't be found in storage. Upload it again or remove it."
)
_CONTENT_EXTRACT_FAILED_MESSAGE = (
    "This document couldn't be extracted for reading. "
    "Export it as a standard PDF or plain text and upload it again."
)


def diagnostic_message(code: str, raw_message: str = "") -> str | None:
    """Map a diagnostic code and known parser message to a safe, user-actionable reason.

    Idempotent on its own mapped outputs; never echoes arbitrary exception strings,
    file paths, or private file contents.
    """
    raw = str(raw_message or "").strip()
    if code == "source_parse_failed":
        if raw in _PARSE_FAILED_MAPPED:
            return raw
        if exact := _PARSE_FAILED_EXACT.get(raw):
            return exact
        return _DEFAULT_DIAGNOSTIC_MESSAGES[code]
    if code == "source_no_extractable_text":
        if raw == _NO_TEXT_PDF_MESSAGE or "PDF contains no extractable text" in raw:
            return _NO_TEXT_PDF_MESSAGE
        if raw in {_NO_TEXT_REFERENCE_MESSAGE, "The reference contains no text"}:
            return _NO_TEXT_REFERENCE_MESSAGE
        return _DEFAULT_DIAGNOSTIC_MESSAGES[code]
    if code == "source_too_large":
        if raw == _TOO_LARGE_25MB_MESSAGE or "exceeds the 25 MiB source limit" in raw:
            return _TOO_LARGE_25MB_MESSAGE
        if match := (
            re.search(r"at most ([0-9,]+) pages", raw)
            or re.fullmatch(
                r"This PDF exceeds the ([0-9,]+)-page limit\. "
                r"Split it into smaller files and upload again\.",
                raw,
            )
        ):
            return (
                f"This PDF exceeds the {match[1]}-page limit. "
                "Split it into smaller files and upload again."
            )
        if raw == _TOO_LARGE_10MB_TEXT_MESSAGE or "10 MiB character limit" in raw:
            return _TOO_LARGE_10MB_TEXT_MESSAGE
        if raw == _TOO_LARGE_DECOMPRESSION_MESSAGE or "decompression exceeded" in raw:
            return _TOO_LARGE_DECOMPRESSION_MESSAGE
        if match := (
            re.search(r"at most ([0-9,]+) fields", raw)
            or re.fullmatch(
                r"This file has more than ([0-9,]+) columns\. "
                r"Remove extra columns and upload again\.",
                raw,
            )
        ):
            return (
                f"This file has more than {match[1]} columns. "
                "Remove extra columns and upload again."
            )
        if match := (
            re.search(r"at most ([0-9,]+) rows", raw)
            or re.fullmatch(
                r"This file has more than ([0-9,]+) rows\. "
                r"Trim it and upload again\.",
                raw,
            )
        ):
            return f"This file has more than {match[1]} rows. Trim it and upload again."
        if match := (
            re.search(r"at most ([0-9,]+) statements", raw)
            or re.fullmatch(
                r"This policy exceeds the ([0-9,]+)-statement limit\. "
                r"Split it into smaller files\.",
                raw,
            )
        ):
            return (
                f"This policy exceeds the {match[1]}-statement limit. "
                "Split it into smaller files."
            )
        if match := (
            re.search(r"at most ([0-9,]+) files", raw)
            or re.fullmatch(
                r"At most ([0-9,]+) files can be included at once\.",
                raw,
            )
        ):
            return f"At most {match[1]} files can be included at once."
        if (
            raw == _TOO_LARGE_200MB_MESSAGE
            or "200 MiB" in raw
            or "Request exceeds the size limit" in raw
        ):
            return _TOO_LARGE_200MB_MESSAGE
        if "exceeds the source limit" in raw:
            return _TOO_LARGE_25MB_MESSAGE
        return _DEFAULT_DIAGNOSTIC_MESSAGES[code]
    if code in {"source_unsupported_type", "source_format_unsupported"}:
        if raw == _UNSUPPORTED_POLICY_MESSAGE or "Policy sources require PDF" in raw:
            return _UNSUPPORTED_POLICY_MESSAGE
        if raw == _UNSUPPORTED_RECORDS_MESSAGE or "CSV or JSON" in raw:
            return _UNSUPPORTED_RECORDS_MESSAGE
        return _DEFAULT_DIAGNOSTIC_MESSAGES[code]
    if code == "source_content_unavailable":
        if raw in {_CONTENT_MISSING_MESSAGE, "The uploaded file is unavailable."}:
            return _CONTENT_MISSING_MESSAGE
        if raw in {
            _CONTENT_EXTRACT_FAILED_MESSAGE,
            "An uploaded document could not be prepared.",
        }:
            return _CONTENT_EXTRACT_FAILED_MESSAGE
        return _DEFAULT_DIAGNOSTIC_MESSAGES[code]
    return _DEFAULT_DIAGNOSTIC_MESSAGES.get(code)


def blocking_diagnostic_codes(preview: dict[str, Any] | None) -> list[str]:
    if not isinstance(preview, dict):
        return []
    seen: list[str] = []
    for item in preview.get("diagnostics") or []:
        if (
            isinstance(item, dict)
            and item.get("severity") == "blocking"
            and isinstance(code := item.get("code"), str)
            and code
            and code not in seen
        ):
            seen.append(code)
    return seen


def is_failed_source_review(
    state: str | None, preview: dict[str, Any] | None, draft_digest: str | None
) -> bool:
    """Whether a source review failed to read rather than waiting on repair choices."""
    if state != "needs_repair":
        return False
    codes = blocking_diagnostic_codes(preview)
    if any(code not in REPAIRABLE_DIAGNOSTIC_CODES for code in codes):
        return True
    if codes:
        return False
    return not draft_digest


def is_applying_source_review(
    state: str | None, preview: dict[str, Any] | None, draft_digest: str | None
) -> bool:
    """Whether a reading source review is applying user changes (reprepare) rather than initial read."""
    if state != "reading":
        return False
    if draft_digest:
        return True
    return isinstance(preview, dict) and bool(preview.get("sources"))


def source_review_status(
    state: str | None, preview: dict[str, Any] | None, draft_digest: str | None
) -> str | None:
    """The first-class environment status when an open source review blocks approval."""
    if state == "reading":
        return (
            STATUS_APPLYING_SOURCES
            if is_applying_source_review(state, preview, draft_digest)
            else STATUS_READING_SOURCES
        )
    if state == "needs_repair":
        return (
            STATUS_SOURCE_FAILED
            if is_failed_source_review(state, preview, draft_digest)
            else STATUS_NEEDS_REVIEW
        )
    return None


def source_review_stage(
    state: str | None, preview: dict[str, Any] | None, draft_digest: str | None
) -> str | None:
    """The fine-grained environment stage when an open source review blocks approval."""
    if state == "reading":
        return (
            STAGE_APPLYING_SOURCES
            if is_applying_source_review(state, preview, draft_digest)
            else STAGE_READING_SOURCES
        )
    if state == "needs_repair":
        return (
            STAGE_SOURCE_READ_FAILED
            if is_failed_source_review(state, preview, draft_digest)
            else STAGE_SOURCE_NEEDS_REPAIR
        )
    return None


def safe_diagnostics(items: list[dict]) -> list[dict]:
    result = []
    for item in items:
        if not (
            isinstance(item, dict)
            and re.fullmatch(r"[a-z_]{1,100}", str(item.get("code") or ""))
            and item.get("severity") in {"warning", "blocking"}
            and isinstance(span := item.get("span") or {}, dict)
        ):
            continue
        code = item["code"]
        entry: dict[str, Any] = {
            "code": code,
            "severity": item["severity"],
            "span": {
                key: span[key] for key in ("source_id", "page", "row") if key in span
            },
        }
        message = diagnostic_message(code, str(item.get("message") or ""))
        if message:
            entry["message"] = message
        result.append(entry)
    return result


def _rejected_row_reason(message):
    """Describe parser findings without copying field names or record values."""
    width = re.fullmatch(r"Row [0-9]+ has ([0-9]+) cells; expected ([0-9]+)", message)
    if width:
        return f"Found {width[1]} cells, expected {width[2]}."
    if message == "The CSV body contains a malformed row":
        return "Malformed CSV row."
    if re.fullmatch(r"JSON item [0-9]+ is not an object", message):
        return "Expected a JSON object."
    if message.startswith("JSON item ") and message.endswith(
        " is nested; flatten it before upload"
    ):
        return "The row contains a nested object or array. Flatten it before uploading."
    return "The row could not be read."


_RULE_TITLES = {
    "contains": "Responses must include “{}”",
    "not_contains": "Responses must not include “{}”",
    "equals": "Responses must be exactly “{}”",
}


def _rule_title(rule: dict) -> str | None:
    """A short, plain title for a checkable rule, built from its check."""
    value = (rule.get("check_arguments") or {}).get("value")
    template = _RULE_TITLES.get(str(rule.get("check_type")))
    if rule.get("status") != "supported" or not template or not isinstance(value, str):
        return None
    return template.format(value[:160])


def _statement_preview(statement, pages, withheld):
    span = statement.get("span") or {}
    result = {"statement_id": statement["statement_id"], "page": span.get("page")}
    if withheld:
        return result
    text = statement.get("text")
    page = pages.get(span.get("page"))
    if not text or not page:
        return result
    start, end = span.get("start"), span.get("end")
    if start is None and end is None:
        matches = page == text
    else:
        matches = (
            isinstance(start, int)
            and isinstance(end, int)
            and 0 <= start <= end <= len(page)
            and end - start == len(text)
            and page.startswith(text, start, end)
        )
    if matches:
        result.update(
            text=text[:STATEMENT_PREVIEW_LIMIT],
            text_truncated=len(text) > STATEMENT_PREVIEW_LIMIT,
        )
    return result


def safe_source_preview(draft: dict, origins: list[dict]) -> dict:
    identity = {
        item["source_id"]: {
            key: item[key]
            for key in ("kind", "document_id", "kb_id", "file_id")
            if key in item
        }
        for item in origins
    }
    names = {item["source_id"]: item.get("original_name") for item in origins}
    withheld = {
        (issue.get("span") or {}).get("source_id")
        for issue in draft.get("diagnostics", [])
        if issue.get("code") in {"source_privacy_unresolved", "source_content_flagged"}
    }
    withheld.update(
        sid
        for sid, origin in identity.items()
        if origin.get("kind") == "knowledge_base"
    )
    display = []
    for item in draft.get("sources", []):
        pin = item["pin"]
        sid = pin["source_id"]
        name = str(names.get(sid) or item.get("filename") or "").replace("\\", "/")
        filename = "".join(c for c in PurePath(name).name if c.isprintable())[:255]
        pages = {page["page"]: page["text"] for page in item.get("pages", [])}
        safe_fields = {
            field["source_field"]
            for field in item.get("fields", [])
            if field.get("personal_data_suspected") is False
        }
        samples = []
        if sid not in withheld:
            for row in item.get("rows", [])[:5]:
                values = row.get("values") or []
                pairs = values.items() if isinstance(values, dict) else values
                samples.append(
                    {
                        pair[0]: str(pair[1])[:160] if pair[1] is not None else None
                        for pair in pairs
                        if isinstance(pair, (list, tuple))
                        and len(pair) == 2
                        and pair[0] in safe_fields
                    }
                )
        display.append(
            {
                "pin": {
                    key: pin[key]
                    for key in ("source_id", "source_sha256", "parser_revision", "role")
                    if key in pin
                },
                "filename": filename,
                "sample_rows": samples,
                "rejected_count": len(item.get("rejected_records", [])),
                "rejected_rows": [
                    r["source_row"] for r in item.get("rejected_records", [])[:100]
                ],
                "rejected_row_details": [
                    {
                        "row": record["source_row"],
                        "reasons": list(
                            dict.fromkeys(
                                _rejected_row_reason(reason)
                                for reason in record.get("reasons", [])
                                if isinstance(reason, str)
                            )
                        ),
                    }
                    for record in item.get("rejected_records", [])[:100]
                ],
                "origin": identity.get(pin["source_id"]),
                "parse_state": item.get("parse_state"),
                "row_count": len(item.get("rows", [])),
                "fields": [
                    {
                        key: field[key]
                        for key in (
                            "source_field",
                            "inferred_type",
                            "null_count",
                            "unique_count",
                            "suggested_target_field",
                            "suggested_stable_id",
                            "personal_data_suspected",
                        )
                        if key in field
                    }
                    for field in item.get("fields", [])
                ],
                "statements": [
                    _statement_preview(statement, pages, sid in withheld)
                    for statement in item.get("statements", [])
                ],
            }
        )
    proposals = draft.get("proposals") or {}
    hidden_statements = {
        statement["statement_id"]
        for item in draft.get("sources", [])
        if item["pin"]["source_id"] in withheld
        for statement in item.get("statements", [])
    }
    return {
        "draft_digest": draft["draft_digest"],
        "sources": display,
        "destination_schema": draft.get("destination_schema"),
        "diagnostics": safe_diagnostics(draft.get("diagnostics", [])),
        "proposals": {
            "field_mappings": proposals.get("field_mappings", []),
            "relationships": [
                {"relationship": item["relationship"], "confidence": item["confidence"]}
                for item in proposals.get("relationships", [])
            ],
            "policy_rules": [
                {
                    **{
                        key: item[key]
                        for key in (
                            "rule_id",
                            "statement_id",
                            "kind",
                            "check_type",
                            "conflict_group",
                            "status",
                        )
                        if key in item
                    },
                    # The literal comes from the file, so withheld files get no title.
                    **(
                        {"title": title}
                        if item.get("statement_id") not in hidden_statements
                        and (title := _rule_title(item))
                        else {}
                    ),
                }
                for item in proposals.get("policy_rules", [])
            ],
        },
    }


def _with_diagnostic_messages(diagnostics: list[dict]) -> list[dict]:
    """Backfill safe messages on older stored diagnostics that only saved codes."""
    updated = []
    for item in diagnostics:
        if isinstance(item, dict) and not item.get("message") and item.get("code"):
            message = diagnostic_message(str(item["code"]))
            if message:
                updated.append({**item, "message": message})
                continue
        updated.append(item)
    return updated


def public_source_preview(preview: dict) -> dict:
    """Older stored previews may include excerpts from a knowledge base or lack diagnostic messages."""
    if not preview:
        return preview
    result = preview
    raw_diagnostics = preview.get("diagnostics")
    if isinstance(raw_diagnostics, list) and any(
        isinstance(item, dict) and not item.get("message") and item.get("code")
        for item in raw_diagnostics
    ):
        result = {**result, "diagnostics": _with_diagnostic_messages(raw_diagnostics)}
    if not any(
        (source.get("origin") or {}).get("kind") == "knowledge_base"
        for source in result.get("sources", [])
    ):
        return result
    sources = []
    for source in result["sources"]:
        if (source.get("origin") or {}).get("kind") == "knowledge_base":
            source = {
                **source,
                "sample_rows": [],
                "statements": [
                    {
                        key: statement[key]
                        for key in ("statement_id", "page")
                        if key in statement
                    }
                    for statement in source.get("statements", [])
                ],
            }
        sources.append(source)
    return {**result, "sources": sources}
