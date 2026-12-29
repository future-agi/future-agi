"""Bounded content search over distributable, immutable library heads only."""

import re
from collections import Counter
from itertools import groupby
from operator import itemgetter

from django.db.models import Exists, F, Func, IntegerField, OuterRef

from model_hub.models.skills_hub import HubSkillFile
from model_hub.services.skills_hub import limits
from model_hub.services.skills_hub.checks import WITHHELD_CREDENTIAL, safe_search_text
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.v12.resolution_leases import distribution_status


def _overflow():
    raise SkillsHubError(
        "content_search_too_large",
        "Narrow the search before searching file text.",
        status=503,
    )


def _bounded_file_ids(files):
    # The stored manifest sizes aren't a bound on the text we're about to read.
    sizes = list(
        files.annotate(
            actual_bytes=Func(
                F("blob__content"), function="OCTET_LENGTH", output_field=IntegerField()
            )
        )
        .order_by("id")
        .values_list("id", "version_id", "actual_bytes")[: limits.MAX_CONTENT_FILES + 1]
    )
    if (
        len(sizes) > limits.MAX_CONTENT_FILES
        or sum(size for _, _, size in sizes) > limits.MAX_CONTENT_BYTES
    ):
        _overflow()
    version_sizes: Counter[object] = Counter()
    file_counts: Counter[object] = Counter()
    for _, version_id, size in sizes:
        version_sizes[version_id] += size
        file_counts[version_id] += 1
        if (
            size > limits.STORED_MAX_FILE_BYTES
            or version_sizes[version_id] > limits.STORED_MAX_VERSION_BYTES
            or file_counts[version_id] > limits.STORED_MAX_FILES
        ):
            _overflow()
    return [pk for pk, _, _ in sizes]


def _first_hit(needle, bundle, version, on_withheld=None):
    for path, span, whole_file in safe_search_text(bundle, on_withheld=on_withheld):
        match = needle.search(span)
        if not match:
            continue
        width = limits.MAX_CONTENT_SNIPPET - 2  # Reserve both ellipses.
        start = max(0, match.start() - (width - len(match[0])) // 2)
        end = min(len(span), start + width)
        if whole_file and start == 0 and end == len(span):
            snippet = "Match in file"
        else:
            snippet = (
                ("…" if start else "")
                + span[start:end]
                + ("…" if end < len(span) else "")
            )
        return {"path": path, "version": version, "snippet": snippet}
    return None


def find_latest_content_hits(candidates, scope, phrase, hits):
    """Filter candidates to heads whose safe text contains the phrase.

    Returns the filtered candidates, the number of skills whose head was left
    out of file-text search because it holds credential-like content, and the
    number left out for any reason, including a header or .json file that
    does not parse, so the caller can say the search was incomplete.
    """
    withheld: Counter[str] = Counter()

    def withhold(reason):
        # safe_search_text reports a release at most once, then stops.
        withheld[reason] += 1

    foreign_files = HubSkillFile.objects.filter(version_id=OuterRef("pk")).exclude(
        blob__organization_id=scope.organization_id
    )
    eligible = distribution_status(scope).filter(
        ~Exists(foreign_files),
        unavailable=False,
        quarantined=False,
        child_quarantined=False,
        skill__deleted=False,
        skill__kind="skill",
        number=F("skill__latest_version_number"),
        number__gt=0,
        skill_id__in=candidates.values("pk"),
    )
    head_ids = list(
        eligible.order_by("pk").values_list("id", flat=True)[
            : limits.MAX_CONTENT_HEADS + 1
        ]
    )
    if len(head_ids) > limits.MAX_CONTENT_HEADS:
        _overflow()
    files = HubSkillFile.objects.filter(
        version_id__in=head_ids,
        version__in=eligible.values("pk"),
        blob__organization_id=scope.organization_id,
    )
    rows = (
        files.filter(pk__in=_bounded_file_ids(files))
        .order_by("version_id", "path", "id")
        .values_list(
            "version_id",
            "version__skill_id",
            "version__number",
            "path",
            "blob__content",
        )
    )
    needle = re.compile(re.escape(phrase), re.IGNORECASE)
    matched = []
    for key, group in groupby(rows.iterator(chunk_size=32), itemgetter(0, 1, 2)):
        version_id, skill_id, number = key
        bundle = [{"path": path, "content": text} for _, _, _, path, text in group]
        hit = _first_hit(needle, bundle, number, withhold)
        if hit is not None:
            hits[skill_id, version_id] = hit
            matched.append(version_id)
    # Re-evaluated for count and slice; never attach a previously matched file
    # to a newly published head or serve a row after archive/quarantine.
    found = candidates.filter(pk__in=eligible.filter(pk__in=matched).values("skill_id"))
    return found, withheld[WITHHELD_CREDENTIAL], withheld.total()
