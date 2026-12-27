"""Recognize loyalty programmes nested under product and promotion paths."""


def is_loyalty_path(tokens):
    return "loyalty" in tokens and not (
        tokens & {"terms", "conditions", "privacy", "cookies", "cookie", "legal",
                  "game", "deposit", "withdrawal", "payments"}
    )
