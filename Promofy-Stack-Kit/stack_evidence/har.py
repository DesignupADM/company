"""Stream only the fields required by asset attribution. Never persist raw events."""

from pathlib import Path

import ijson

_FIELDS = {
    ("pageref",): "page",
    ("request", "url"): "url",
    ("request", "method"): "method",
    ("response", "status"): "status",
    ("response", "content", "mimeType"): "mime",
    ("response", "redirectURL"): "redirect",
    ("_resourceType",): "resource",
}


def harvest(
    file,
    observe,
    page_ref=None,
    max_entries=250000,
    max_bytes=536870912,
    *,
    public_games=None,
    game=None,
    json_matcher=None,
    json_processor=None,
    excluded_entries=(),
):
    """One pass. Unknown and cross-page entries cannot promote a provider.

    ijson still has to decode each JSON scalar. Use a worker memory limit and
    metadata-only recordings when possible, especially for large base64 bodies.
    """
    if Path(file).stat().st_size > max_bytes:
        raise ValueError("HAR exceeds input budget")
    ids, used, warnings = set(), set(), set()
    recorded = kept = unscoped = 0
    entries = False
    selected = False
    entry = None
    # Structural paths distinguish real fields from JSON keys containing dots.
    path, keys = [], []

    def page(value):
        if not isinstance(value, str) or not value or len(value) > 512:
            raise ValueError("Invalid page reference")
        return value

    def reduced(item):
        return {
            k: v for k, v in item.items() if k not in ("page", "payload", "encoding")
        }

    with open(file, "rb") as stream:
        for event, value in ijson.basic_parse(stream):
            if event == "map_key":
                keys[-1] = value
                continue
            if event in ("end_map", "end_array"):
                if tuple(path) == ("log", "entries", None) and event == "end_map":
                    recorded += 1
                    if recorded > max_entries:
                        raise ValueError("HAR exceeds entry budget")
                    ref = page(entry["page"]) if "page" in entry else None
                    if ref is None:
                        unscoped += 1
                    else:
                        used.add(ref)
                    if len(ids) > 10000 or len(used) > 10000:
                        raise ValueError("Page count exceeds input budget")
                    if page_ref is None and len(ids | used) > 1:
                        raise ValueError("Multiple pages require a page reference")
                    if recorded - 1 not in excluded_entries and (page_ref is None or ref == page_ref):
                        if not isinstance(entry.get("url"), str):
                            warnings.add("entry_missing_url")
                        else:
                            kept += 1
                            if (
                                public_games is not None
                                and public_games.entry == recorded - 1
                            ):
                                for row in public_games.project(entry):
                                    game(
                                        row["supplier"], row["title"], "public_listing"
                                    )
                                selected = True
                            elif json_processor is not None and "payload" in entry:
                                json_processor(entry)
                            observe(**reduced(entry))
                    entry = None
                if path:
                    path.pop()
                keys.pop()
                continue
            key = keys[-1] if keys else ""
            if event in ("start_map", "start_array"):
                if len(path) > 96:
                    raise ValueError("HAR nesting exceeds input budget")
                if not keys:
                    if event != "start_map":
                        raise ValueError("Expected HAR object")
                else:
                    path.append(key)
                keys.append(None)
                p = tuple(path)
                if p == ("log", "entries") and event == "start_array":
                    if entries:
                        raise ValueError("Duplicate HAR entries")
                    entries = True
                if p == ("log", "entries", None):
                    if event != "start_map":
                        raise ValueError("Expected entry object")
                    entry = {}
                continue
            p = (*path, key)
            if p == ("log", "pages", None, "id"):
                ids.add(page(value))
            if p[:3] == ("log", "entries", None):
                if len(p) == 3:
                    raise ValueError("Expected entry object")
                field = _FIELDS.get(p[3:])
                if public_games is not None and public_games.entry == recorded:
                    if p[3:] == ("response", "content", "text"):
                        field = "payload"
                    elif p[3:] == ("response", "content", "encoding"):
                        field = "encoding"
                elif (
                    json_matcher is not None
                    and p[3:] in (
                        ("response", "content", "text"),
                        ("response", "content", "encoding"),
                    )
                    and entry.get("url")
                    and json_matcher(entry.get("url"))
                ):
                    if p[3:] == ("response", "content", "text"):
                        field = "payload"
                    else:
                        field = "encoding"
                if field:
                    entry[field] = value
        if not entries:
            raise ValueError("Missing log.entries")
    if page_ref is not None and page_ref not in used:
        raise ValueError("Requested HAR page has no matching entries")
    if page_ref is None and len(ids | used) > 1:
        raise ValueError("Multiple pages require a page reference")
    if public_games is not None and not selected:
        raise ValueError("Selected catalogue not present on this HAR page")
    if unscoped:
        warnings.add(
            "unscoped_har_assumes_single_capture"
            if page_ref is None
            else "unscoped_entries_excluded"
        )
    if not kept:
        warnings.add("no_usable_entries")
    return {
        "total_entries": recorded,
        "entries_considered": kept,
        "unscoped_entries": unscoped,
        "warnings": sorted(warnings),
    }
