"""Example worker boundary. Call after the recording is closed, not on the reactor."""

from stack_evidence import PublicGames, analyze


def process_capture(capture):
    """
    capture is internal metadata for one approved archived page. Supply a local
    file path, not a URL. Do not pass raw captures through orchestration logs.
    """
    identity = {
        k: capture[k] for k in ("capture_id", "brand_market_id", "observed_at", "scope")
    }
    if capture["access"] != "public_ok":
        return {**identity, "outcome": "incomplete", "reason": "access_restricted"}
    try:
        selection = capture.get("approved_public_listing")
        listing = PublicGames(**selection) if selection is not None else None
        result = analyze(
            html=capture["rendered_text"],
            har=capture.get("har_path"),
            scope=capture["scope"],
            page_ref=capture.get("page_ref"),
            public_games=listing,
        )
    except Exception:  # noqa: BLE001 - raw parse exceptions can contain HAR or page content
        return {**identity, "outcome": "incomplete", "reason": "invalid_capture"}
    if not result["coverage"]["html_processed"] and not result["coverage"]["har"]:
        return {**identity, "outcome": "incomplete", "reason": "empty_capture"}
    if result["conflicting_pairs"]:
        outcome = "review_conflict"
    elif result["findings"]:
        outcome = "review_observations"
    else:
        outcome = "no_match_in_capture"
    return {**identity, "outcome": outcome, "evidence": result}
