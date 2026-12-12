"""Normalize one public Hub catalog page without extra requests or stored state."""


def catalog_page(datasets, *, curated_first=False):
    """Promote Hub-tagged benchmarks stably within the fetched results page.

    Curation means the explicit ``benchmark`` tag, not a guessed repository
    name or an untrusted truthy ``curated`` value. Missing license metadata is
    unknown (null), never a claim that a dataset is freely licensed.
    """
    items = []
    for dataset in datasets:
        tags = dataset.get("tags")
        tags = (
            [tag for tag in tags if isinstance(tag, str)]
            if isinstance(tags, list)
            else []
        )
        card = dataset.get("cardData")
        card = card if isinstance(card, dict) else {}
        candidates = [dataset.get("license"), card.get("license")]
        candidates.extend(
            tag.removeprefix("license:") for tag in tags if tag.startswith("license:")
        )
        license_name = next(
            (
                value.strip()
                for value in candidates
                if isinstance(value, str) and value.strip()
            ),
            None,
        )
        items.append(
            {
                "id": dataset["id"],
                "name": dataset.get("name", dataset["id"]),
                "downloads": dataset.get("downloads", 0),
                "likes": dataset.get("likes", 0),
                "author": dataset.get("author"),
                "curated": "benchmark" in tags,
                "license": license_name,
            }
        )
    # The Hub owns filtering, pagination and the selected primary sort. Keep
    # its relative order inside each group, and never inject unfiltered repos.
    if curated_first:
        items.sort(key=lambda item: not item["curated"])
    return items
