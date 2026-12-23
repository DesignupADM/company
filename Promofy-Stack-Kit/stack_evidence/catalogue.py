"""Opt-in projection of one pre-reviewed public JSON game listing, never a whole HAR."""

import base64
import json
from dataclasses import dataclass


@dataclass(frozen=True)
class PublicGames:
    entry: int
    list_path: str = "games"
    supplier: str = "provider"
    title: str = "name"

    def __post_init__(self):
        if type(self.entry) is not int or self.entry < 0:
            raise ValueError("Expected a non-negative HAR entry number")
        if self.list_path not in {
            "",
            "games",
            "items",
            "data",
            "data.games",
            "data.items",
            "results",
            "data.results",
        }:
            raise ValueError("Unsupported catalogue list path")
        if self.supplier not in {
            "supplier",
            "studio",
            "product",
            "gameProvider",
            "provider",
            "providerName",
            "vendor",
            "game_provider",
        }:
            raise ValueError("Unsupported supplier field")
        if self.title not in {"gameName", "game_name", "title", "name", "gameTitle"}:
            raise ValueError("Unsupported title field")

    def project(self, item):
        if item.get("method") != "GET" or item.get("status") != 200:
            raise ValueError("Expected a successful public catalogue GET")
        mime = item.get("mime")
        if (
            not isinstance(mime, str)
            or mime.split(";")[0].strip().lower() != "application/json"
        ):
            raise ValueError("Expected a JSON catalogue")
        text = item.get("payload")
        if not isinstance(text, str) or not text or len(text) > 4 * 1024 * 1024:
            raise ValueError("Catalogue body absent or over 4 MiB input budget")
        if item.get("encoding") == "base64":
            text = base64.b64decode(text, validate=True).decode("utf-8")
        elif item.get("encoding"):
            raise ValueError("Unsupported content encoding")
        rows = json.loads(text)
        for key in self.list_path.split(".") if self.list_path else []:
            if not isinstance(rows, dict) or key not in rows:
                raise ValueError("Catalogue shape mismatch")
            rows = rows[key]
        if not isinstance(rows, list) or len(rows) > 30000:
            raise ValueError("Expected a public array up to 30000 games")
        for row in rows:
            if not isinstance(row, dict):
                raise TypeError("Expected a catalogue object")

            def label(k, row=row):
                v = row.get(k)
                if isinstance(v, dict):
                    v = v.get("name")
                return v if isinstance(v, str) and len(v) <= 240 else None

            if self.supplier not in row and self.title not in row:
                raise ValueError("No configured catalogue fields")
            yield {"supplier": label(self.supplier), "title": label(self.title)}
