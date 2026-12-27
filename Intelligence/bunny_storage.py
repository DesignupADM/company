"""Upload generated Company Intelligence artifacts to Bunny Storage over S3.

Bunny Storage S3 compatibility is used with ``boto3`` (path-style requests,
AWS Signature V4). Configuration is read from the process environment or the
git-ignored project ``.env`` / ``company_scrapers/.env`` files:

    BUNNY_STORAGE_ZONE=<storage zone name / S3 bucket / access key id>
    BUNNY_STORAGE_PASSWORD=<storage zone password / secret access key>
    BUNNY_STORAGE_REGION=de            # de|ny|sg|uk|se|la|jh|syd
    # optional:
    # BUNNY_STORAGE_ENDPOINT=https://de-s3.storage.bunnycdn.com
    # BUNNY_STORAGE_PREFIX=company-intelligence

Uploaded object keys preserve the local project-relative path, e.g.
``data/example.com/raw/network_example.com.har``. Secrets such as ``.env``,
``.webshare_proxies.json`` and ``session_store_data`` are excluded.

CLI examples::

    # Preview all files under data/ without uploading
    PYTHONPATH=. python -m Intelligence.bunny_storage --sync data --dry-run

    # Upload all existing generated data (idempotent via local manifest)
    PYTHONPATH=. python -m Intelligence.bunny_storage --sync data

    # Upload one file or directory with an explicit key prefix
    PYTHONPATH=. python -m Intelligence.bunny_storage \
        --file data/example.com/analysis/final_report.json

    # Force re-uploading files even if the local manifest says unchanged
    PYTHONPATH=. python -m Intelligence.bunny_storage --sync data --force
"""
from __future__ import annotations

import argparse
import json
import logging
import mimetypes
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

SCHEMA = "bunny_storage/1"
PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MANIFEST_PATH = PROJECT_ROOT / ".bunny_upload_manifest.json"
DEFAULT_REGION = "de"
EXCLUDED_NAMES = {
    ".git",
    ".venv",
    "__pycache__",
    ".env",
    ".webshare_proxies.json",
    ".bunny_upload_manifest.json",
    ".DS_Store",
    "session_store_data",
}
EXCLUDED_SUFFIXES = {".pyc", ".pyo", ".log"}
SAFE_METADATA_KEY_CHARS = set("abcdefghijklmnopqrstuvwxyz0123456789-")


# ---------------------------------------------------------------------------
# Environment / client
# ---------------------------------------------------------------------------


def _load_env_file(env_path: Path) -> None:
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            os.environ.setdefault(key, value)


def load_project_env() -> None:
    """Load Bunny env values from git-ignored project .env files."""
    if os.environ.get("COMPANY_SCRAPERS_DISABLE_DOTENV"):
        return
    for env_path in (PROJECT_ROOT / ".env", PROJECT_ROOT / "company_scrapers" / ".env"):
        _load_env_file(env_path)


def _first_env(*names: str) -> str:
    for name in names:
        value = (os.environ.get(name) or "").strip()
        if value:
            return value
    return ""


def get_bunny_credentials() -> Dict[str, str]:
    """Return resolved Bunny S3 configuration values."""
    load_project_env()
    bucket = _first_env(
        "BUNNY_STORAGE_ZONE",
        "BUNNY_STORAGE_ZONE_NAME",
        "BUNNY_S3_BUCKET",
        "BUNNY_BUCKET",
    )
    password = _first_env(
        "BUNNY_STORAGE_PASSWORD",
        "BUNNY_STORAGE_ZONE_PASSWORD",
        "BUNNY_STORAGE_SECRET_ACCESS_KEY",
        "BUNNY_S3_SECRET_ACCESS_KEY",
        "BUNNY_STORAGE_SECRET",
    )
    region = _first_env("BUNNY_STORAGE_REGION", "BUNNY_S3_REGION") or DEFAULT_REGION
    endpoint = _first_env(
        "BUNNY_STORAGE_ENDPOINT",
        "BUNNY_S3_ENDPOINT",
    ) or f"https://{region}-s3.storage.bunnycdn.com"
    prefix = _first_env("BUNNY_STORAGE_PREFIX", "BUNNY_S3_PREFIX").strip("/")
    return {
        "bucket": bucket,
        "password": password,
        "region": region,
        "endpoint": endpoint.rstrip("/"),
        "prefix": prefix,
    }


def is_bunny_configured() -> bool:
    creds = get_bunny_credentials()
    return bool(creds["bucket"] and creds["password"])


def default_manifest_path() -> Path:
    load_project_env()
    configured = (os.environ.get("BUNNY_UPLOAD_MANIFEST") or "").strip()
    return Path(configured) if configured else DEFAULT_MANIFEST_PATH


def create_bunny_client(credentials: Optional[Dict[str, str]] = None):
    """Create a boto3 S3 client configured for Bunny Storage."""
    creds = credentials or get_bunny_credentials()
    if not creds["bucket"] or not creds["password"]:
        raise RuntimeError(
            "Bunny Storage is not configured: set BUNNY_STORAGE_ZONE and "
            "BUNNY_STORAGE_PASSWORD (and optionally BUNNY_STORAGE_REGION)."
        )
    try:
        import boto3
        from botocore.config import Config
    except ImportError as exc:  # pragma: no cover - dependency guard
        raise RuntimeError("boto3 is required for Bunny S3 uploads") from exc

    config = Config(
        signature_version="s3v4",
        s3={"addressing_style": "path"},
        retries={"max_attempts": 5, "mode": "standard"},
        request_checksum_calculation="when_required",
        response_checksum_validation="when_required",
        connect_timeout=30,
        read_timeout=120,
    )
    return boto3.client(
        "s3",
        endpoint_url=creds["endpoint"],
        aws_access_key_id=creds["bucket"],
        aws_secret_access_key=creds["password"],
        region_name=creds["region"],
        config=config,
    )


# ---------------------------------------------------------------------------
# Keys / manifests / paths
# ---------------------------------------------------------------------------


def _guess_content_type(path: Path) -> str:
    suffix = path.suffix.lower()
    special = {
        ".json": "application/json",
        ".jsonl": "application/x-ndjson",
        ".har": "application/json",
        ".html": "text/html; charset=utf-8",
        ".htm": "text/html; charset=utf-8",
        ".txt": "text/plain; charset=utf-8",
        ".md": "text/markdown; charset=utf-8",
        ".csv": "text/csv; charset=utf-8",
        ".py": "text/x-python; charset=utf-8",
        ".pdf": "application/pdf",
        ".zip": "application/zip",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".svg": "image/svg+xml",
        ".xml": "application/xml",
    }
    if suffix in special:
        return special[suffix]
    guessed, _ = mimetypes.guess_type(str(path))
    return guessed or "application/octet-stream"


def _normalize_prefix(prefix: Optional[str]) -> str:
    value = (prefix if prefix is not None else get_bunny_credentials()["prefix"])
    return value.strip("/")


def _path_to_key(
    path: Path,
    *,
    key_root: Optional[Path] = None,
    prefix: Optional[str] = None,
    base_override: Optional[Path] = None,
) -> str:
    root = Path(key_root) if key_root is not None else PROJECT_ROOT
    try:
        relative = path.resolve().relative_to(root.resolve())
    except ValueError:
        if base_override is not None:
            relative = base_override
        else:
            relative = Path(path.name)
    key = relative.as_posix().lstrip("/")
    normalized_prefix = _normalize_prefix(prefix)
    return f"{normalized_prefix}/{key}" if normalized_prefix else key


def _is_excluded(path: Path) -> bool:
    if path.name in EXCLUDED_NAMES or path.name.startswith(".env."):
        return True
    if path.suffix.lower() in EXCLUDED_SUFFIXES:
        return True
    parts = set(path.parts)
    return bool(parts & (EXCLUDED_NAMES - {".env", ".webshare_proxies.json"}))


def _expand_paths(paths: Iterable[Path | str]) -> List[Path]:
    files: Dict[str, Path] = {}
    for raw in paths:
        path = Path(raw)
        if path.is_file():
            resolved = path.resolve()
            if not _is_excluded(resolved):
                files[str(resolved)] = resolved
        elif path.is_dir():
            for candidate in path.rglob("*"):
                if not candidate.is_file() or candidate.is_symlink():
                    continue
                if _is_excluded(candidate):
                    continue
                resolved = candidate.resolve()
                files[str(resolved)] = resolved
        else:
            raise FileNotFoundError(str(path))
    return sorted(files.values(), key=lambda item: item.as_posix())


def _load_manifest(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"schema": SCHEMA, "entries": {}}
    if not isinstance(data, dict):
        return {"schema": SCHEMA, "entries": {}}
    entries = data.get("entries")
    if not isinstance(entries, dict):
        data["entries"] = {}
    data.setdefault("schema", SCHEMA)
    return data


def _save_manifest(path: Path, manifest: Dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:  # noqa: BLE001
        logger.warning("Could not write Bunny upload manifest (%s)", type(exc).__name__)


def _manifest_matches(manifest: Dict[str, Any], cache_key: str, stat: os.stat_result) -> bool:
    entry = manifest.get("entries", {}).get(cache_key)
    if not isinstance(entry, dict):
        return False
    return entry.get("size") == stat.st_size and entry.get("mtime_ns") == stat.st_mtime_ns


def _sanitize_metadata(metadata: Optional[Dict[str, Any]]) -> Optional[Dict[str, str]]:
    if not metadata:
        return None
    sanitized: Dict[str, str] = {}
    for key, value in metadata.items():
        clean_key = str(key).strip().lower().replace("_", "-")
        if not clean_key or any(char not in SAFE_METADATA_KEY_CHARS for char in clean_key):
            continue
        sanitized[clean_key] = str(value)
    return sanitized or None


# ---------------------------------------------------------------------------
# Upload operations
# ---------------------------------------------------------------------------


def _upload_one(
    path: Path,
    *,
    key: str,
    bucket: str,
    client: Any,
    manifest: Dict[str, Any],
    force: bool = False,
    dry_run: bool = False,
    metadata: Optional[Dict[str, Any]] = None,
    content_type: Optional[str] = None,
) -> Dict[str, Any]:
    stat = path.stat()
    cache_key = f"{bucket}/{key}" if bucket else key
    if not force and not dry_run and _manifest_matches(manifest, cache_key, stat):
        return {
            "status": "unchanged",
            "key": key,
            "size": stat.st_size,
        }
    if dry_run:
        return {
            "status": "dry_run",
            "key": key,
            "size": stat.st_size,
            "content_type": content_type or _guess_content_type(path),
        }

    extra: Dict[str, Any] = {
        "ContentType": content_type or _guess_content_type(path),
        "ContentLength": stat.st_size,
    }
    clean_metadata = _sanitize_metadata(metadata)
    if clean_metadata:
        extra["Metadata"] = clean_metadata
    with path.open("rb") as handle:
        response = client.put_object(
            Bucket=bucket,
            Key=key,
            Body=handle,
            **extra,
        )
    etag = response.get("ETag") if isinstance(response, dict) else None
    manifest.setdefault("entries", {})[cache_key] = {
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "etag": etag,
        "uploaded_at": datetime.now(timezone.utc).isoformat(),
    }
    return {
        "status": "uploaded",
        "key": key,
        "size": stat.st_size,
        "etag": etag,
    }


def upload_file(
    path: Path | str,
    *,
    key: Optional[str] = None,
    key_root: Optional[Path] = None,
    prefix: Optional[str] = None,
    bucket: Optional[str] = None,
    client: Any = None,
    dry_run: bool = False,
    force: bool = False,
    manifest_path: Optional[Path] = None,
    metadata: Optional[Dict[str, Any]] = None,
    content_type: Optional[str] = None,
) -> Dict[str, Any]:
    """Upload one local file. Missing config returns ``status: skipped``."""
    file_path = Path(path)
    if not file_path.is_file():
        return {
            "status": "error",
            "reason": "file_not_found",
            "path": str(file_path),
        }
    if dry_run:
        resolved_bucket = bucket or get_bunny_credentials()["bucket"]
        resolved_key = key or _path_to_key(file_path, key_root=key_root, prefix=prefix)
        return _upload_one(
            file_path,
            key=resolved_key,
            bucket=resolved_bucket,
            client=None,
            manifest={"entries": {}},
            dry_run=True,
            content_type=content_type,
        )

    creds = get_bunny_credentials()
    resolved_bucket = bucket or creds["bucket"]
    if client is None:
        if not resolved_bucket or not creds["password"]:
            return {
                "status": "skipped",
                "reason": "missing_config",
                "message": "BUNNY_STORAGE_ZONE and BUNNY_STORAGE_PASSWORD are not set",
            }
        try:
            client = create_bunny_client(creds)
        except Exception as exc:  # noqa: BLE001
            return {
                "status": "error",
                "reason": "client_init_failed",
                "error": f"{type(exc).__name__}: {exc}",
            }
    if not resolved_bucket:
        return {
            "status": "error",
            "reason": "missing_bucket",
            "error": "bucket is required when a client is supplied",
        }

    manifest_path = Path(manifest_path) if manifest_path else default_manifest_path()
    manifest = _load_manifest(manifest_path)
    resolved_key = key or _path_to_key(file_path, key_root=key_root, prefix=prefix)
    try:
        result = _upload_one(
            file_path,
            key=resolved_key,
            bucket=resolved_bucket,
            client=client,
            manifest=manifest,
            force=force,
            metadata=metadata,
            content_type=content_type,
        )
        if result.get("status") == "uploaded":
            _save_manifest(manifest_path, manifest)
            result.update({"bucket": resolved_bucket})
        return result
    except Exception as exc:  # noqa: BLE001
        logger.warning("Bunny upload failed for %s (%s)", file_path, type(exc).__name__)
        return {
            "status": "error",
            "reason": "upload_failed",
            "path": str(file_path),
            "key": resolved_key,
            "error": f"{type(exc).__name__}: {exc}",
        }


def upload_paths(
    paths: Iterable[Path | str],
    *,
    key_root: Optional[Path] = None,
    prefix: Optional[str] = None,
    bucket: Optional[str] = None,
    client: Any = None,
    dry_run: bool = False,
    force: bool = False,
    manifest_path: Optional[Path] = None,
    metadata: Optional[Dict[str, Any]] = None,
    content_type: Optional[str] = None,
    collect_results: bool = False,
) -> Dict[str, Any]:
    """Upload files/directories recursively. Failures are per-file and non-fatal."""
    input_roots = [Path(item) for item in paths]
    try:
        files = _expand_paths(input_roots)
    except FileNotFoundError as exc:
        return {
            "schema": SCHEMA,
            "status": "error",
            "reason": "path_not_found",
            "error": str(exc),
            "total_files": 0,
            "uploaded": 0,
            "unchanged": 0,
            "skipped": 0,
            "error": 0,
        }

    creds = get_bunny_credentials()
    resolved_bucket = bucket or creds["bucket"]
    resolved_prefix = prefix if prefix is not None else creds["prefix"]
    resolved_prefix = (resolved_prefix or "").strip("/")
    base_root = Path(key_root) if key_root is not None else PROJECT_ROOT

    def build_key(file_path: Path, input_roots: List[Path]) -> str:
        for root in input_roots:
            if root.is_dir():
                try:
                    rel = file_path.resolve().relative_to(root.resolve())
                except ValueError:
                    continue
                try:
                    root_rel = root.resolve().relative_to(base_root.resolve())
                except ValueError:
                    root_rel = Path(root.name)
                return _path_to_key(
                    base_root / root_rel / rel,
                    key_root=base_root,
                    prefix=resolved_prefix,
                )
        return _path_to_key(file_path, key_root=base_root, prefix=resolved_prefix)

    summary: Dict[str, Any] = {
        "schema": SCHEMA,
        "dry_run": dry_run,
        "total_files": len(files),
        "uploaded": 0,
        "unchanged": 0,
        "skipped": 0,
        "error": 0,
        "bytes_uploaded": 0,
        "failed": [],
    }

    if not files:
        summary["status"] = "dry_run" if dry_run else "completed"
        return summary

    if dry_run:
        summary["status"] = "dry_run"
        keys = [build_key(file_path, input_roots) for file_path in files]
        summary["bucket"] = resolved_bucket or None
        summary["keys"] = keys[:20]
        summary["bytes_total"] = sum(file_path.stat().st_size for file_path in files)
        summary["uploaded"] = len(files)
        if collect_results:
            summary["results"] = [
                {
                    "status": "dry_run",
                    "path": str(file_path),
                    "key": key,
                    "size": file_path.stat().st_size,
                }
                for file_path, key in zip(files, keys)
            ]
        return summary

    if client is None:
        if not resolved_bucket or not creds["password"]:
            summary.update({
                "status": "skipped",
                "reason": "missing_config",
                "message": "BUNNY_STORAGE_ZONE and BUNNY_STORAGE_PASSWORD are not set",
                "skipped": len(files),
            })
            return summary
        try:
            client = create_bunny_client(creds)
        except Exception as exc:  # noqa: BLE001
            summary.update({
                "status": "error",
                "reason": "client_init_failed",
                "error": f"{type(exc).__name__}: {exc}",
                "error": len(files),
            })
            return summary
        summary["bucket"] = resolved_bucket

    if not resolved_bucket:
        summary.update({
            "status": "error",
            "reason": "missing_bucket",
            "error": "bucket is required when a client is supplied",
            "error": len(files),
        })
        return summary

    manifest_path = Path(manifest_path) if manifest_path else default_manifest_path()
    manifest = _load_manifest(manifest_path)
    results: List[Dict[str, Any]] = []
    dirty = False
    success_since_save = 0

    for file_path in files:
        key = build_key(file_path, input_roots)
        try:
            result = _upload_one(
                file_path,
                key=key,
                bucket=resolved_bucket,
                client=client,
                manifest=manifest,
                force=force,
                metadata=metadata,
                content_type=content_type,
            )
        except Exception as exc:  # noqa: BLE001 - one file must not stop a sync
            logger.warning("Bunny upload failed for %s (%s)", file_path, type(exc).__name__)
            result = {
                "status": "error",
                "reason": "upload_failed",
                "path": str(file_path),
                "key": key,
                "error": f"{type(exc).__name__}: {exc}",
            }
        status = result.get("status")
        if status == "uploaded":
            summary["uploaded"] += 1
            summary["bytes_uploaded"] += int(result.get("size") or 0)
            dirty = True
            success_since_save += 1
            if success_since_save >= 50:
                _save_manifest(manifest_path, manifest)
                success_since_save = 0
        elif status == "unchanged":
            summary["unchanged"] += 1
        else:
            summary["error"] += 1
            summary["failed"].append({
                "path": str(file_path),
                "key": key,
                "error": result.get("error") or result.get("reason"),
            })
        if collect_results:
            result = {**result, "path": str(file_path)}
            results.append(result)

    if dirty:
        _save_manifest(manifest_path, manifest)

    summary["status"] = "partial" if summary["error"] and (summary["uploaded"] or summary["unchanged"]) else (
        "error" if summary["error"] else "completed"
    )
    summary["bucket"] = resolved_bucket
    if collect_results:
        summary["results"] = results
    return summary


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Upload generated Company Intelligence files to Bunny Storage (S3)"
    )
    parser.add_argument(
        "paths",
        nargs="*",
        help="Files or directories to sync (default with --sync: data)",
    )
    parser.add_argument(
        "--sync",
        action="store_true",
        help="Sync positional paths (defaults to 'data')",
    )
    parser.add_argument(
        "--file",
        action="append",
        default=[],
        help="Upload a single file (repeatable)",
    )
    parser.add_argument(
        "--key",
        default=None,
        help="Explicit object key for a single --file",
    )
    parser.add_argument(
        "--prefix",
        default=None,
        help="Object key prefix override (default: BUNNY_STORAGE_PREFIX)",
    )
    parser.add_argument(
        "--key-root",
        default=None,
        help="Local root used to derive object keys (default: project root)",
    )
    parser.add_argument(
        "--manifest",
        default=None,
        help=f"Local upload manifest path (default: {DEFAULT_MANIFEST_PATH.name})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="List keys/sizes without contacting Bunny Storage",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-upload files even when the local manifest says unchanged",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Include per-file results in the JSON output",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    parser = _build_parser()
    args = parser.parse_args(argv)

    manifest_path = Path(args.manifest) if args.manifest else None
    key_root = Path(args.key_root) if args.key_root else None

    if args.file:
        if len(args.file) > 1 and args.key:
            parser.error("--key can only be used with a single --file")
        results = []
        for item in args.file:
            result = upload_file(
                item,
                key=args.key if len(args.file) == 1 else None,
                key_root=key_root,
                prefix=args.prefix,
                dry_run=args.dry_run,
                force=args.force,
                manifest_path=manifest_path,
            )
            results.append(result)
        payload = {
            "schema": SCHEMA,
            "total_files": len(results),
            "uploaded": sum(1 for row in results if row.get("status") in {"uploaded", "dry_run"}),
            "error": sum(1 for row in results if row.get("status") == "error"),
            "results": results,
        }
        print(json.dumps(payload, indent=2, default=str))
        return 0 if payload["error"] == 0 else 1

    if args.sync:
        paths = args.paths or ["data"]
    elif args.paths:
        paths = args.paths
    else:
        parser.error("provide paths, --sync or --file")
        return 2

    result = upload_paths(
        paths,
        key_root=key_root,
        prefix=args.prefix,
        dry_run=args.dry_run,
        force=args.force,
        manifest_path=manifest_path,
        collect_results=args.verbose,
    )
    print(json.dumps(result, indent=2, default=str))
    return 0 if result.get("error", 0) == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
