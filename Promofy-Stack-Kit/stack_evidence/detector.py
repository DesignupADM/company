"""Public display evidence only. No network, script execution, active testing or CRM writes."""

import base64
import hashlib
import json
import re
import unicodedata
from collections import defaultdict
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

from .har import harvest

DATA = Path(__file__).with_name("rules.json").read_bytes()
VERSION = hashlib.sha256(DATA).hexdigest()[:16]
RULES = json.loads(DATA)
HOSTS, INDEX = defaultdict(list), defaultdict(dict)
PATHS = []
JSON_RULES = []
JS, TAGS = [], []
BUDGET = 16 * 1024 * 1024
SCOPES = {"home", "casino", "sports", "promotions", "loyalty", "terms", "payments", "other"}
MIMES = {
    "text/javascript",
    "application/javascript",
    "application/x-javascript",
    "application/ecmascript",
    "text/ecmascript",
}


def norm(s):
    if not isinstance(s, str) or len(s) > 240:
        return ""
    s = unicodedata.normalize("NFKC", re.sub("[™®©]", "", s)).casefold()
    return " ".join(re.findall(r"[^\W_]+", s))


def asset_path(p):
    # Template literals are escaped. One placeholder can consume ONE path component.
    return re.compile(
        "/".join(
            {
                "{segment}": r"[^/\s?#]{1,512}",
                "{version}": r"[0-9]{1,3}(?:\.[0-9]{1,4}){1,3}",
            }.get(t, re.escape(t))
            for t in p.split("/")
        )
    )


for r in RULES:
    v, k = r["pattern"], r["kind"]
    if k == "asset":
        h, path = v.split("/", 1)
        HOSTS[h].append((asset_path("/" + path), r))
    elif k == "path":
        PATHS.append((re.compile(v), r))
    elif k == "json":
        JSON_RULES.append((re.compile(v), r))
    elif k in ("title", "studio", "credit"):
        for a in v.split(","):
            label = norm(a)
            if label in INDEX[k] and INDEX[k][label]["id"] != r["id"]:
                raise ValueError("Conflicting registry aliases")
            INDEX[k][label] = r
    elif k in ("call", "command", "pair", "package"):
        JS.append(r)
    elif k in ("element", "attribute"):
        TAGS.append(r)
    else:
        raise ValueError("Unknown rule family")


def _safe_url(raw):
    if (
        not isinstance(raw, str)
        or len(raw) > 16384
        or "\\" in raw
        or any(ord(c) < 32 for c in raw)
    ):
        return None
    try:
        p = urlsplit("https:" + raw if raw.startswith("//") else raw)
        if p.scheme not in ("http", "https", "ws", "wss") or p.username is not None:
            return None
        default_port = 443 if p.scheme in ("https", "wss") else 80
        if p.port not in (None, default_port):
            return None
        host = (p.hostname or "").lower().removesuffix(".")
    except ValueError:
        return None
    if not host.isascii() or any(t in (".", "..") for t in p.path.split("/")):
        return None
    return p, host


def match_asset(raw):
    parsed = _safe_url(raw)
    if not parsed:
        return
    p, host = parsed
    for pat, rule in HOSTS.get(host, ()):
        if pat.fullmatch(p.path):
            yield rule


def match_html_path(raw):
    """Match path rules against a script/stylesheet URL found in HTML.

    This allows first-party hosted vendor endpoints (for example Comm100's
    /miscellaneous/Comm100SharedJs) to be classified from static markup even
    when the crawler has no full browser HAR for that request.
    """
    if not isinstance(raw, str) or not raw.strip() or len(raw) > 16384:
        return
    raw = raw.strip()
    host = ""
    if raw.startswith("//") or "://" in raw:
        parsed = _safe_url("https:" + raw if raw.startswith("//") else raw)
        if not parsed:
            return
        p, host = parsed
        path = p.path or "/"
    else:
        path = urlsplit(raw).path or "/"
    for pat, rule in PATHS:
        if not pat.fullmatch(path):
            continue
        if not host and any(rule.get(key) for key in ("host", "host_suffix", "host_prefix")):
            continue
        if host and not _host_constraints_match(rule, host):
            continue
        if not host and rule.get("host"):
            continue
        yield rule


def _host_constraints_match(rule, host):
    rule_host = str(rule.get("host") or "").lower().strip(".")
    if rule_host and host != rule_host:
        return False
    suffix = rule.get("host_suffix")
    if suffix:
        suffixes = suffix if isinstance(suffix, list) else [suffix]
        if not any(host.endswith(str(item).lower()) for item in suffixes):
            return False
    prefix = rule.get("host_prefix")
    if prefix:
        prefixes = prefix if isinstance(prefix, list) else [prefix]
        if not any(host.startswith(str(item).lower()) for item in prefixes):
            return False
    return True


def _json_url_matches(raw):
    """Return True when a HAR URL could match any JSON catalogue rule."""
    if not JSON_RULES:
        return False
    parsed = _safe_url(raw)
    if not parsed:
        return False
    p, host = parsed
    path = p.path or "/"
    for pat, rule in JSON_RULES:
        if pat.fullmatch(path) and _host_constraints_match(rule, host):
            return True
    return False


def _parse_json_path(value):
    """Parse a bounded JSON path: $, .key, [index], [*], ['key']."""
    if value in (None, ""):
        return []
    if not isinstance(value, str) or len(value) > 240:
        return None
    if value == "$":
        return []
    tokens = []
    i = 1 if value.startswith("$") else 0
    while i < len(value):
        char = value[i]
        if char == ".":
            i += 1
            start = i
            while i < len(value) and value[i] not in ".[":
                i += 1
            key = value[start:i]
            if not key:
                return None
            tokens.append(("key", key))
        elif char == "[":
            end = value.find("]", i)
            if end < 0:
                return None
            inside = value[i + 1:end].strip()
            if inside == "*":
                tokens.append(("wild", None))
            elif inside.isdigit():
                tokens.append(("index", int(inside)))
            elif len(inside) >= 2 and inside[0] in ("'", '"') and inside[-1] == inside[0]:
                tokens.append(("key", inside[1:-1]))
            else:
                return None
            i = end + 1
        else:
            start = i
            while i < len(value) and value[i] not in ".[":
                i += 1
            key = value[start:i]
            if not key:
                return None
            tokens.append(("key", key))
    return tokens


def _json_select(node, tokens):
    if not tokens:
        yield node
        return
    kind, value = tokens[0]
    rest = tokens[1:]
    if kind == "key":
        if isinstance(node, dict) and value in node:
            yield from _json_select(node[value], rest)
    elif kind == "wild":
        if isinstance(node, list):
            for item in node:
                yield from _json_select(item, rest)
    elif kind == "index":
        if isinstance(node, list) and 0 <= value < len(node):
            yield from _json_select(node[value], rest)


def _json_rule_paths(rule, stem):
    raw = rule.get(stem + "_paths")
    if raw is None:
        raw = rule.get(stem + "_path") or rule.get(stem + "_key") or []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, str) and item][:10]


def _json_field_value(row, paths):
    for path in paths:
        tokens = _parse_json_path(path)
        if tokens is None:
            continue
        for value in _json_select(row, tokens):
            if isinstance(value, str) and value.strip():
                return value.strip()[:240]
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return str(value)[:240]
    return ""


def _json_rows(data, rule):
    tokens = _parse_json_path(rule.get("list_path", "$"))
    if tokens is None:
        return []
    rows = []
    for value in _json_select(data, tokens):
        if isinstance(value, dict):
            rows.append(value)
        elif isinstance(value, list):
            rows.extend(item for item in value if isinstance(item, dict))
        if len(rows) > 50000:
            break
    return rows[:50000]


def _process_json_entry(out, entry):
    if not JSON_RULES:
        return
    parsed = _safe_url(entry.get("url"))
    if not parsed:
        return
    p, host = parsed
    path = p.path or "/"
    method = str(entry.get("method") or "").upper()
    if method not in ("GET", "POST"):
        return
    status = entry.get("status")
    if not isinstance(status, int) or not (200 <= status < 300):
        return
    mime = str(entry.get("mime") or "").split(";")[0].strip().lower()
    if mime not in ("application/json", "text/json") and not mime.endswith("+json"):
        return
    payload = entry.get("payload")
    if not isinstance(payload, str):
        return
    if len(payload) > 4 * 1024 * 1024:
        out.warnings.add("json_catalogue_over_budget")
        return
    encoding = entry.get("encoding")
    if encoding == "base64":
        try:
            payload = base64.b64decode(payload, validate=True).decode("utf-8")
        except Exception:
            out.warnings.add("json_catalogue_invalid")
            return
    elif encoding:
        out.warnings.add("json_catalogue_invalid")
        return
    try:
        data = json.loads(payload)
    except Exception:
        out.warnings.add("json_catalogue_invalid")
        return
    matched_any = False
    for pat, rule in JSON_RULES:
        if not pat.fullmatch(path):
            continue
        methods = rule.get("methods") or ["GET"]
        if method not in methods:
            continue
        if not _host_constraints_match(rule, host):
            continue
        matched_any = True
        supplier_paths = _json_rule_paths(rule, "supplier")
        title_paths = _json_rule_paths(rule, "title")
        rows = _json_rows(data, rule)
        if len(rows) >= 50000:
            out.warnings.add("json_catalogue_truncated")
        for row in rows:
            supplier = _json_field_value(row, supplier_paths)
            title = _json_field_value(row, title_paths)
            out.add_json_row(rule, supplier, title)
    if not matched_any:
        return


# Lightweight lexer. Preserve string literals only for exact command and
# package operands. No response bodies or external JS bundles are inspected.
_LEX = re.compile(
    r"""//[^\r\n]*|/\*[\s\S]*?(?:\*/|$)|"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|`(?:[^`\\]|\\.)*`|[\w$]+|[^\s]"""
)


def inline_matches(s):
    if not s or len(s) > 262144:
        return
    tokens = []
    for m in _LEX.finditer(s):
        t = m[0]
        if not t.startswith(("//", "/*")):
            tokens.append(t)
    # Represent candidates as token tuples. Do not treat a quoted example as code.
    hits = set()
    for n, t in enumerate(tokens):
        if not t.isidentifier() or (n and tokens[n - 1] == "function"):
            continue
        if t in ("import", "from", "require"):
            v = tokens[n + 1 : n + 3]
            if v and v[0] == "(":
                v = v[1:]
            if v and v[0][:1] in ("'", '"'):
                hits.add(("package", v[0][1:-1].removesuffix("/hooks")))
        if n and tokens[n - 1] == "." and not (n >= 2 and tokens[n - 2] == "window"):
            continue
        for name_size in (1, 3):
            if name_size == 3 and tokens[n + 1 : n + 2] != ["."]:
                continue
            p = n + name_size
            if p >= len(tokens) or tokens[p] not in ("(", "="):
                continue
            name = "".join(tokens[n:p])
            if tokens[p] == "=":
                if tokens[p + 1 : p + 2] not in (["="], [">"]):
                    hits.add(("assign", name + "="))
            else:
                hits.add(("call", name))
                if p + 1 < len(tokens) and tokens[p + 1][:1] in ("'", '"'):
                    hits.add(("command", name + " " + tokens[p + 1][1:-1]))
    for rule in JS:
        kind, value = rule["kind"], rule["pattern"]
        if (kind, value) in hits or (
            kind == "pair"
            and all(("assign", item) in hits for item in value.split(" & "))
        ):
            yield rule


class Result:
    def __init__(self):
        self.by_role = defaultdict(lambda: defaultdict(set))
        self.warnings = set()
        self.conflicts = set()
        self.dismissed = defaultdict(set)
        self.catalogue_count = 0
        self.pending_redirects = defaultdict(set)
        self.json_catalogue = None

    def add_json_row(self, rule, source, title):
        source = source.strip() if isinstance(source, str) else ""
        title = title.strip() if isinstance(title, str) else ""
        if not source and not title:
            return
        if self.json_catalogue is None:
            self.json_catalogue = {
                "rules": set(),
                "records": 0,
                "suppliers": set(),
                "titles": set(),
                "pairs": set(),
            }
        stats = self.json_catalogue
        stats["rules"].add(str(rule.get("id") or ""))
        stats["records"] += 1
        if source:
            stats["suppliers"].add(source)
        if title:
            stats["titles"].add(title)
            if source:
                stats["pairs"].add((source, title))
        self.game(source, title, str(rule.get("origin") or "json_catalogue"))

    def json_catalogue_summary(self):
        if self.json_catalogue is None:
            return None
        stats = self.json_catalogue
        return {
            "rules": sorted(item for item in stats["rules"] if item),
            "records": stats["records"],
            "unique_suppliers": len(stats["suppliers"]),
            "suppliers": sorted(stats["suppliers"])[:500],
            "unique_titles": len(stats["titles"]),
            "titles": sorted(stats["titles"])[:500],
            "unique_pairs": len(stats["pairs"]),
            "pairs": [
                {"supplier": supplier, "title": title}
                for supplier, title in sorted(stats["pairs"])[:500]
            ],
        }

    def finalize(self):
        for rule_id, targets in sorted(self.pending_redirects.items()):
            if targets:
                self.warnings.add("asset_redirected")
                self.dismissed[rule_id].add("redirect_not_followed")

    def add(self, rule, mode):
        self.by_role[rule["provider"], rule["role"]][rule["id"]].add(mode)

    def observe(self, url, method=None, status=None, mime=None, resource=None, redirect=None):
        if method not in ("GET", "POST"):
            return
        if method == "GET":
            for rule in match_asset(url):
                if (
                    not isinstance(status, int)
                    or (status != 304 and not 200 <= status < 300)
                    or status in (204, 205, 206)
                ):
                    self.warnings.add("asset_not_successful")
                    self.dismissed[rule["id"]].add("asset_not_successful")
                    continue
                ct = mime.partition(";")[0].strip().lower() if isinstance(mime, str) else ""
                if resource and resource != "script":
                    self.warnings.add("asset_non_script_resource")
                    self.dismissed[rule["id"]].add("asset_non_script_resource")
                    continue
                if ct and ct not in MIMES:
                    self.warnings.add("asset_wrong_mime")
                    self.dismissed[rule["id"]].add("asset_wrong_mime")
                    continue
                if status == 304:
                    evidence = "cache_revalidation"
                elif not ct:
                    evidence = "response_type_unknown"
                else:
                    evidence = "script_response"
                self.add(rule, evidence)

        parsed = _safe_url(url)
        if not parsed:
            return
        p, host = parsed
        path = p.path or "/"
        for pat, rule in PATHS:
            if not pat.fullmatch(path):
                continue
            rule_host = (rule.get("host") or "").lower()
            if rule_host and host != rule_host:
                continue
            suffix = rule.get("host_suffix")
            if suffix:
                suffixes = suffix if isinstance(suffix, list) else [suffix]
                if not any(host.endswith(str(item).lower()) for item in suffixes):
                    continue
            prefix = rule.get("host_prefix")
            if prefix:
                prefixes = prefix if isinstance(prefix, list) else [prefix]
                if not any(host.startswith(str(item).lower()) for item in prefixes):
                    continue
            methods = rule.get("methods") or ["GET"]
            if method not in methods:
                continue
            if isinstance(status, int) and 300 <= status < 400:
                target = _safe_url(redirect) if redirect else None
                if target:
                    target_host = target[1]
                    target_path = target[0].path or "/"
                else:
                    target_host = host
                    target_path = path
                self.pending_redirects[rule["id"]].add((target_host, target_path))
                continue
            if not isinstance(status, int) or not (
                status in (101, 304) or (200 <= status < 300)
            ):
                self.warnings.add("asset_not_successful")
                self.dismissed[rule["id"]].add("asset_not_successful")
                continue
            ct = mime.partition(";")[0].strip().lower() if isinstance(mime, str) else ""
            is_script = (
                ct in MIMES
                or resource == "script"
                or path.lower().endswith((".js", ".mjs", ".cjs"))
            )
            pending = self.pending_redirects.get(rule["id"])
            followed = bool(pending and (host, path) in pending)
            if followed:
                pending.discard((host, path))
            if status == 101:
                evidence = "endpoint_response"
            elif status == 304:
                evidence = "endpoint_revalidation"
            elif followed:
                evidence = "redirect_followed"
            elif is_script:
                evidence = "script_response"
            else:
                evidence = "endpoint_response"
            self.add(rule, evidence)

    def game(self, source, title, origin):
        self.catalogue_count += 1
        if self.catalogue_count > 100000:
            raise ValueError("Public catalogue exceeds record budget")
        provider = INDEX["studio"].get(norm(source))
        game = INDEX["title"].get(norm(title))
        if provider and game and provider["provider"] != game["provider"]:
            self.conflicts.add((provider["id"], game["id"]))
            return
        if provider:
            self.add(provider, origin + "_supplier")
        if game and (provider or not norm(source)):
            self.add(game, origin + ("_paired_title" if provider else "_title"))
        if game and not provider and norm(source):
            self.warnings.add("unmapped_supplier_for_known_title")

    def rows(self):
        for (vendor, role), rules in sorted(self.by_role.items()):
            types = set().union(*rules.values())
            if role == "game_content":
                if any(x.endswith("_paired_title") for x in types):
                    state = "catalogue_pair"
                elif any(x.endswith("_supplier") for x in types):
                    state = "supplier_label"
                elif types == {"provider_filter"}:
                    state = "filter_label"
                elif "script_response" in types:
                    state = "asset_delivered"
                elif "cache_revalidation" in types:
                    state = "asset_revalidated"
                elif "endpoint_response" in types or "endpoint_revalidation" in types:
                    state = "endpoint_observed"
                elif "redirect_followed" in types:
                    state = "redirect_followed"
                elif types <= {"script_tag"}:
                    state = "reference_only"
                else:
                    state = "title_hint"
            elif "credit" in types:
                state = "attribution_text"
            elif "script_response" in types:
                state = "asset_delivered"
            elif "cache_revalidation" in types:
                state = "asset_revalidated"
            elif "endpoint_response" in types or "endpoint_revalidation" in types:
                state = "endpoint_observed"
            elif "redirect_followed" in types:
                state = "redirect_followed"
            elif types == {"response_type_unknown"}:
                state = "untyped_response"
            else:
                state = "reference_only"
            yield {
                "provider": vendor,
                "component": role,
                "state": state,
                "signals": [
                    {"rule": key, "observations": sorted(modes)}
                    for key, modes in sorted(rules.items())
                ],
                "review_required": True,
            }


_IGNORED = {
    "template",
    "noscript",
    "style",
    "textarea",
    "pre",
    "code",
    "svg",
    "samp",
    "title",
}
_VOID = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
}
_CREDIT = re.compile(
    r"^(?:(?:sportsbook|casino|platform|technology|games)\s+)?(?:powered by|provided by|technology by|technology partner|sportsbook provider|platform provider|pam provider|gamification by|desarrollado por|fornecido por|bereitgestellt von|propulsé par|tecnologia de)\s*[:–-]?\s+(.{1,112})$",
    re.IGNORECASE,
)


class Page(HTMLParser):
    def __init__(self, out, scope):
        super().__init__(convert_charrefs=True)
        self.out = out
        self.casino = scope == "casino"
        self.stack = []
        self.ignore = 0
        self.script = None
        self.fragments = []

    def flush(self):
        t = " ".join("".join(self.fragments).split())
        self.fragments = []
        if 5 < len(t) <= 158:
            m = _CREDIT.fullmatch(t)
            if m:
                rule = INDEX["credit"].get(norm(m[1]))
                if rule:
                    self.out.add(rule, "credit")

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag not in _VOID:
            if len(self.stack) >= 384:
                raise ValueError("DOM nesting exceeds input budget")
            hidden = tag in _IGNORED or "hidden" in a
            self.stack.append((tag, hidden))
            self.ignore += hidden
        if self.ignore:
            return
        if tag in {
            "div",
            "p",
            "section",
            "footer",
            "br",
            "li",
            "main",
            "article",
            "script",
        }:
            self.flush()
        if tag == "script":
            self.script = None
            typ = (a.get("type") or "").split(";")[0].strip().lower()
            if typ not in MIMES | {"", "module"}:
                return
            if "src" in a:
                for rule in match_asset(a.get("src")):
                    self.out.add(rule, "script_tag")
                for rule in match_html_path(a.get("src")):
                    self.out.add(rule, "script_tag")
            else:
                self.script = []
            return
        if tag == "link":
            rel = (a.get("rel") or "").lower()
            href = a.get("href")
            if href and ("stylesheet" in rel or "preconnect" in rel or "dns-prefetch" in rel):
                for rule in match_html_path(href):
                    self.out.add(rule, "stylesheet_tag" if "stylesheet" in rel else "resource_hint_tag")
        for rule in TAGS:
            v = rule["pattern"]
            if rule["kind"] == "element" and tag == v:
                self.out.add(rule, "component_element")
            if rule["kind"] == "attribute":
                key, expected = v.split("=", 1)
                if a.get(key) == expected:
                    self.out.add(rule, "component_attribute")
        if a.get("onclick") and "_smartico" in a["onclick"]:
            for rule in inline_matches(a["onclick"]):
                if rule["kind"] == "command":
                    self.out.add(rule, "button_command")
        if self.casino:
            supplier = (
                a.get("data-game-provider")
                or a.get("data-studio")
                or a.get("data-game-studio")
            )
            title = a.get("data-game-title") or a.get("data-game-name")
            if title:
                supplier = supplier or a.get("data-provider")
            elif tag in ("button", "option", "a", "img") and (
                "provider" in (a.get("class") or "").lower()
                or "studio" in (a.get("class") or "").lower()
            ):
                candidate = (
                    a.get("data-provider") or a.get("alt") or a.get("aria-label")
                )
                label = INDEX["studio"].get(norm(candidate))
                if label:
                    self.out.add(label, "provider_filter")
            if supplier or title:
                self.out.game(supplier, title, "dom")

    def handle_endtag(self, tag):
        if tag == "script" and self.script is not None:
            code = "".join(self.script)
            if len(code) > 262144:
                self.out.warnings.add("large_inline_omitted")
            else:
                for rule in inline_matches(code):
                    self.out.add(rule, "inline_reference")
            self.script = None
        if tag in {"div", "p", "section", "footer", "li", "article", "main"}:
            self.flush()
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                self.ignore -= sum(x[1] for x in self.stack[i:])
                del self.stack[i:]
                break

    def handle_data(self, data):
        if self.ignore:
            return
        if self.script is not None:
            self.script.append(data)
        elif not self.stack or self.stack[-1][0] != "script":
            self.fragments.append(data)


def analyze(
    html="",
    har=None,
    *,
    scope="other",
    page_ref=None,
    catalogue=None,
    public_games=None,
    restricted=False,
    excluded_entries=(),
):
    """HTML is a rendered str. har is a local .har path. catalogue is an iterable
    of approved public display records, each with supplier and title only.
    Inputs must belong to one brand, one market, one capture and one page.
    """
    if scope not in SCOPES:
        raise ValueError("Unknown page scope")
    if not isinstance(html, str) or len(html) > BUDGET:
        raise ValueError("Expected bounded rendered HTML text")
    if public_games is not None and (har is None or catalogue is not None):
        raise ValueError("Choose HAR listing or projected catalogue")
    if (catalogue is not None or public_games is not None) and scope != "casino":
        raise ValueError("Catalogue requires casino scope")
    if page_ref is not None and har is None:
        raise ValueError("page_ref requires a HAR")
    out = Result()
    meta = {
        "scope": scope,
        "registry": VERSION,
        "restricted": bool(restricted),
        "html_processed": False,
        "har": None,
    }
    if restricted:
        out.warnings.add("restricted_capture_skipped")
    else:
        if html:
            page = Page(out, scope)
            page.feed(html)
            page.close()
            page.flush()
            meta["html_processed"] = True
        if har is not None:
            stats = harvest(
                har,
                out.observe,
                page_ref,
                public_games=public_games,
                excluded_entries=excluded_entries,
                game=out.game,
                json_matcher=_json_url_matches if JSON_RULES else None,
                json_processor=(
                    (lambda entry, out=out: _process_json_entry(out, entry))
                    if JSON_RULES else None
                ),
            )
            out.warnings.update(stats.pop("warnings"))
            meta["har"] = stats
        if catalogue is not None:
            for row in catalogue:
                if not isinstance(row, dict) or not set(row) <= {"supplier", "title"}:
                    raise ValueError("Map public rows to supplier and title first")
                out.game(row.get("supplier"), row.get("title"), "catalogue")
    out.finalize()
    meta["catalogue_records"] = out.catalogue_count
    result = {
        "schema": 1,
        "coverage": meta,
        "warnings": sorted(out.warnings),
        "excluded_assets": {k: sorted(v) for k, v in sorted(out.dismissed.items())},
        "conflicting_pairs": [list(x) for x in sorted(out.conflicts)],
        "findings": list(out.rows()),
        "primary_providers": {},
    }
    json_summary = out.json_catalogue_summary()
    if json_summary is not None:
        result["json_catalogue"] = json_summary
    return result
