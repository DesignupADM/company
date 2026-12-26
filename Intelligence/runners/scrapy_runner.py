"""Scrapy runner wrapper — triggers Scrapy crawl from the Intelligence pipeline.

This module decouples the analysis pipeline from Scrapy project internals.
It runs `scrapy crawl` as a subprocess with customized settings passed via
`-s` (override HAR_CAPTURE_DIR, NETWORK_HAR_DIR, DNS_CAPTURE_DIR), so all
raw artifacts land directly inside `data/<domain>/raw/`.

Usage from run_pipeline.py:
    from runners.scrapy_runner import run_scrapy
    run_scrapy(company_name, domain, raw_dir)
"""
import json
import logging
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Helper: write per-company Scrapy settings override
# ---------------------------------------------------------------------------

def _write_scrapy_settings_override(raw_dir: Path, settings_overrides: Dict[str, Any]) -> Path:
    """Write a temporary settings.py that overrides HAR/DNS dirs for this run.

    Returns the path to the temp settings file.
    """
    # Base settings from the existing company_scrapers/settings.py
    settings_content = f"""# Auto-generated Scrapy settings for {raw_dir.name}
# This file overrides HAR/DNS capture directories per-run.
# DO NOT edit manually — changes will be lost on next run.

import os

# Override capture directories to point at this run's raw/ folder
HAR_CAPTURE_DIR = "{raw_dir}"
NETWORK_HAR_DIR = "{raw_dir}"
DNS_CAPTURE_DIR = "{raw_dir}"

# Keep other settings from the base project; only what's explicitly overridden
# matters here.  The core Scrapy project (company_scrapers) will be run via
# `scrapy crawl` from its own directory, so its base settings apply automatically.

# HAR Capture Extension Configuration
HAR_CAPTURE_ENABLED = True
HAR_CAPTURE_ALL = False
HAR_CAPTURE_STATUS_CODES = ["200", "403", "429", "503"]

# Network HAR Extension Configuration
NETWORK_HAR_ENABLED = True
NETWORK_HAR_MAX_PAGES_PER_DOMAIN = 15

# Session health check interval (minutes)
SESSION_HEALTH_CHECK_INTERVAL = 30

# Sitemap discovery
SITEMAP_DISCOVERY_ENABLED = True
SITEMAP_MAX_FILES = 8
SITEMAP_MAX_DEPTH = 2
SITEMAP_AUTO_SCHEDULE_PAGES = False

# Politeness
CONCURRENT_REQUESTS_PER_DOMAIN = 2
DOWNLOAD_DELAY = 1.5

# Retry policy
RETRY_TIMES = 2
RETRY_HTTP_CODES = [429, 500, 502, 503, 504]
"""

    settings_path = raw_dir / "scrapy_override_settings.py"
    with open(settings_path, "w", encoding="utf-8") as f:
        f.write(settings_content)
    return settings_path


# ---------------------------------------------------------------------------
# Core: run scrapy crawl
# ---------------------------------------------------------------------------

def run_scrapy(
    company_name: str,
    domain: str,
    raw_dir: Path,
    spider_name: str = "company",
    extra_settings: Optional[Dict[str, Any]] = None,
    target_urls: Optional[List[Dict[str, str]]] = None,
    targeted_only: bool = False,
) -> Dict[str, Any]:
    """Run Scrapy crawl for a single company/domain and capture raw artifacts.

    Args:
        company_name: Human-readable company name (for logging/metadata).
        domain: The domain to crawl (e.g. "example.com").
        raw_dir: Path to data/<domain>/raw/ where artifacts will be written.
        spider_name: Name of the Scrapy spider to use (default: "company").
        extra_settings: Additional -s overrides dict (merged with HAR/DNS dir overrides).

    Returns:
        A dict with keys: success, message, captured_files (list of relative paths).
    """
    # Ensure raw_dir exists
    raw_dir.mkdir(parents=True, exist_ok=True)

    # Write the override settings file
    settings_path = _write_scrapy_settings_override(raw_dir, {})

    # Base extra settings (always include domain and raw_dir overrides)
    settings_map = {
        "HAR_CAPTURE_DIR": str(raw_dir),
        "NETWORK_HAR_DIR": str(raw_dir),
        "DNS_CAPTURE_DIR": str(raw_dir),
        "COMPANY_NAME": company_name,
        "DOMAIN": domain,
    }
    if target_urls:
        settings_map["COMPANY_TARGET_URLS"] = json.dumps(target_urls[:15], ensure_ascii=False)
        if targeted_only:
            settings_map["COMPANY_TARGETED_ONLY"] = True
    if extra_settings:
        settings_map.update(extra_settings)

    # Build the scrapy command
    # We run from the company_scrapers project directory
    repo_root = Path(__file__).resolve().parents[2]
    scrapy_project = repo_root / "company_scrapers"
    scrapy_cfg = scrapy_project / "scrapy.cfg"

    # Use the project's virtualenv python if available (Scrapy is installed there)
    venv_python = scrapy_project / ".venv" / "bin" / "python"
    python_to_use = str(venv_python) if venv_python.exists() else sys.executable

    spider_to_use = spider_name

    cmd = [
        python_to_use, "-m", "scrapy",
        "crawl",
        spider_to_use,
        "-O",
        str(raw_dir / f"items_{domain}.json"),
    ]
    for key, value in settings_map.items():
        cmd.extend(["-s", f"{key}={value}"])

    logger.info("Running Scrapy crawl: %s", " ".join(cmd))
    logger.info("  CWD: %s", scrapy_project)
    logger.info("  Raw dir: %s", raw_dir)

    try:
        env = os.environ.copy()
        # Ensure the project package is on path
        sys.path.insert(0, str(scrapy_project))

        # Run the subprocess
        process = subprocess.run(
            cmd,
            cwd=str(scrapy_project),
            env=env,
            capture_output=True,
            text=True,
            timeout=300,  # 5 min timeout per domain
        )

        captured: List[str] = []
        if process.returncode == 0:
            # Enumerate files written into raw_dir
            for p in sorted(raw_dir.rglob("*")):
                if p.is_file():
                    rel = p.relative_to(raw_dir)
                    captured.append(str(rel))
        else:
            logger.warning(
                "Scrapy crawl failed (rc=%s): stdout=%s stderr=%s",
                process.returncode,
                process.stdout[-500:] if process.stdout else "",
                process.stderr[-500:] if process.stderr else "",
            )

        return {
            "success": process.returncode == 0,
            "message": "Scrapy crawl completed" if process.returncode == 0 else "Scrapy crawl failed",
            "captured_files": captured,
            "returncode": process.returncode,
            "stdout": process.stdout[-2000:] if process.stdout else "",
            "stderr": process.stderr[-2000:] if process.stderr else "",
        }

    except subprocess.TimeoutExpired as e:
        logger.error("Scrapy crawl timed out: %s", e)
        return {
            "success": False,
            "message": "Scrapy crawl timed out",
            "captured_files": [],
            "returncode": -1,
            "stdout": e.stdout[-2000:] if e.stdout else "",
            "stderr": e.stderr[-2000:] if e.stderr else "",
        }
    except Exception as e:
        logger.exception("Unexpected error running Scrapy crawl")
        return {
            "success": False,
            "message": f"Unexpected error: {e}",
            "captured_files": [],
            "returncode": -1,
            "stdout": "",
            "stderr": str(e),
        }


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    """Allow running as: python -m Intelligence.runners.scrapy_runner <company> <domain>"""
    import sys
    if len(sys.argv) < 3:
        print("Usage: python -m Intelligence.runners.scrapy_runner <company_name> <domain>")
        sys.exit(1)
    company = sys.argv[1]
    domain = sys.argv[2]
    from pathlib import Path
    raw = Path(f"data/{domain}/raw")
    result = run_scrapy(company, domain, raw)
    print(json.dumps(result, indent=2))
