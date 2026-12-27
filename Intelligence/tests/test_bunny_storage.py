"""Offline tests for Bunny Storage S3 upload support."""
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from Intelligence.bunny_storage import (
    get_bunny_credentials,
    hydrate_domain,
    list_bunny_objects,
    main,
    upload_file,
    upload_paths,
)
from Intelligence.run_pipeline import run_pipeline


class _FakeS3Client:
    def __init__(self, fail_keys=None):
        self.objects = {}
        self.fail_keys = set(fail_keys or [])

    def put_object(self, *, Bucket, Key, Body, **kwargs):
        if Key in self.fail_keys or any(Key.startswith(item) for item in self.fail_keys):
            raise RuntimeError("simulated upload failure")
        data = Body.read() if hasattr(Body, "read") else bytes(Body)
        self.objects[(Bucket, Key)] = {
            "body": data,
            "content_type": kwargs.get("ContentType"),
            "content_length": kwargs.get("ContentLength"),
            "metadata": kwargs.get("Metadata"),
        }
        return {"ETag": '"fake-etag"'}

    def list_objects_v2(self, *, Bucket, Prefix="", MaxKeys=1000, ContinuationToken=None):
        contents = []
        for (bucket, key), payload in sorted(self.objects.items()):
            if bucket != Bucket or not key.startswith(Prefix):
                continue
            contents.append({
                "Key": key,
                "Size": len(payload["body"]),
                "ETag": '"fake-etag"',
                "LastModified": "2026-12-27T00:00:00+00:00",
            })
        return {
            "Contents": contents[:MaxKeys],
            "KeyCount": len(contents),
            "IsTruncated": False,
        }

    def get_object(self, *, Bucket, Key):
        stored = self.objects.get((Bucket, Key))
        if stored is None:
            raise KeyError(Key)
        return {
            "Body": io.BytesIO(stored["body"]),
            "ETag": '"fake-etag"',
            "ContentType": stored.get("content_type"),
        }


class BunnyStorageTests(unittest.TestCase):
    def test_credentials_and_endpoint_resolution(self):
        with patch.dict(
            os.environ,
            {
                "COMPANY_SCRAPERS_DISABLE_DOTENV": "1",
                "BUNNY_STORAGE_ZONE": "my-zone",
                "BUNNY_STORAGE_PASSWORD": "secret",
                "BUNNY_STORAGE_REGION": "ny",
            },
            clear=False,
        ):
            os.environ.pop("BUNNY_STORAGE_ENDPOINT", None)
            creds = get_bunny_credentials()
        self.assertEqual(creds["bucket"], "my-zone")
        self.assertEqual(creds["password"], "secret")
        self.assertEqual(creds["endpoint"], "https://ny-s3.storage.bunnycdn.com")

    def test_upload_paths_preserves_keys_and_excludes_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "data" / "example.com" / "analysis"
            target.mkdir(parents=True)
            report = target / "final_report.json"
            report.write_text('{"domain":"example.com"}', encoding="utf-8")
            (root / "data" / "example.com" / ".env").write_text("SECRET=1", encoding="utf-8")
            (target / "__pycache__").mkdir()
            (target / "__pycache__" / "x.pyc").write_bytes(b"x")
            (root / "session_store_data").mkdir()
            (root / "session_store_data" / "cookie.json").write_text("{}", encoding="utf-8")

            result = upload_paths(
                [root / "data"],
                key_root=root,
                dry_run=True,
                collect_results=True,
            )
        self.assertEqual(result["status"], "dry_run")
        self.assertEqual(result["total_files"], 1)
        self.assertEqual(result["results"][0]["key"], "data/example.com/analysis/final_report.json")

    def test_upload_is_idempotent_and_force_reuploads(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "data" / "example.com" / "analysis" / "final_report.json"
            path.parent.mkdir(parents=True)
            path.write_text('{"domain":"example.com"}', encoding="utf-8")
            path_size = path.stat().st_size
            manifest = root / "manifest.json"
            client = _FakeS3Client()
            env = {
                "COMPANY_SCRAPERS_DISABLE_DOTENV": "1",
                "BUNNY_STORAGE_ZONE": "my-zone",
                "BUNNY_STORAGE_PASSWORD": "secret",
                "BUNNY_UPLOAD_MANIFEST": str(manifest),
            }
            with patch.dict(os.environ, env, clear=False):
                first = upload_paths(
                    [root / "data"],
                    key_root=root,
                    client=client,
                    manifest_path=manifest,
                    collect_results=True,
                )
                second = upload_paths(
                    [root / "data"],
                    key_root=root,
                    client=client,
                    manifest_path=manifest,
                    collect_results=True,
                )
                forced = upload_paths(
                    [root / "data"],
                    key_root=root,
                    client=client,
                    manifest_path=manifest,
                    force=True,
                    collect_results=True,
                )
                manifest_exists = manifest.is_file()
        self.assertEqual(first["uploaded"], 1)
        self.assertEqual(second["uploaded"], 0)
        self.assertEqual(second["unchanged"], 1)
        self.assertEqual(forced["uploaded"], 1)
        self.assertEqual(forced["unchanged"], 0)
        self.assertIn(
            ("my-zone", "data/example.com/analysis/final_report.json"),
            client.objects,
        )
        stored = client.objects[("my-zone", "data/example.com/analysis/final_report.json")]
        self.assertEqual(stored["content_type"], "application/json")
        self.assertEqual(stored["content_length"], path_size)
        self.assertTrue(manifest_exists)

    def test_upload_failures_are_per_file_and_do_not_abort_sync(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "data" / "example.com" / "analysis"
            folder.mkdir(parents=True)
            (folder / "a.json").write_text("{}", encoding="utf-8")
            (folder / "b.json").write_text("{}", encoding="utf-8")
            manifest = root / "manifest.json"
            client = _FakeS3Client(fail_keys={"data/example.com/analysis/b.json"})
            env = {
                "COMPANY_SCRAPERS_DISABLE_DOTENV": "1",
                "BUNNY_STORAGE_ZONE": "my-zone",
                "BUNNY_STORAGE_PASSWORD": "secret",
            }
            with patch.dict(os.environ, env, clear=False):
                result = upload_paths(
                    [root / "data"],
                    key_root=root,
                    client=client,
                    manifest_path=manifest,
                    collect_results=True,
                )
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["uploaded"], 1)
        self.assertEqual(result["error"], 1)
        self.assertEqual(result["failed"][0]["key"], "data/example.com/analysis/b.json")

    def test_upload_file_explicit_key_and_missing_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "report.txt"
            path.write_text("hello", encoding="utf-8")
            client = _FakeS3Client()
            result = upload_file(
                path,
                key="custom/report.txt",
                bucket="my-zone",
                client=client,
                manifest_path=root / "manifest.json",
            )
            self.assertEqual(result["status"], "uploaded")
            self.assertIn(("my-zone", "custom/report.txt"), client.objects)

        with patch.dict(
            os.environ,
            {
                "COMPANY_SCRAPERS_DISABLE_DOTENV": "1",
                "BUNNY_STORAGE_ZONE": "",
                "BUNNY_STORAGE_PASSWORD": "",
            },
            clear=False,
        ):
            missing = upload_file("/tmp/does-not-matter")
        self.assertEqual(missing["status"], "error")
        self.assertEqual(missing["reason"], "file_not_found")

    def test_cli_dry_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "data" / "example.com" / "analysis"
            folder.mkdir(parents=True)
            (folder / "final_report.json").write_text("{}", encoding="utf-8")
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                code = main([
                    "--sync", str(folder), "--key-root", str(root), "--dry-run"
                ])
        self.assertEqual(code, 0)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["status"], "dry_run")
        self.assertEqual(payload["total_files"], 1)

    def test_hydrate_domain_lists_and_downloads_remote_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            client = _FakeS3Client()
            client.objects[("my-zone", "data/example.com/raw/network_example.com.txt")] = {
                "body": b"capture-data",
                "content_type": "text/plain",
            }
            client.objects[("my-zone", "data/example.com/analysis/final_report.json")] = {
                "body": b'{"domain":"example.com"}',
                "content_type": "application/json",
            }
            client.objects[("my-zone", "data/other.com/raw/nope.txt")] = {
                "body": b"nope",
                "content_type": "text/plain",
            }
            dest = root / "hydrated"
            with patch.dict(
                os.environ,
                {
                    "COMPANY_SCRAPERS_DISABLE_DOTENV": "1",
                    "BUNNY_STORAGE_ZONE": "my-zone",
                    "BUNNY_STORAGE_PASSWORD": "secret",
                },
                clear=False,
            ):
                objects = list_bunny_objects("data/example.com/", client=client)
                result = hydrate_domain(
                    "example.com",
                    dest,
                    client=client,
                    collect_results=True,
                )
            self.assertEqual(len(objects), 2)
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["downloaded"], 2)
            self.assertEqual(
                (dest / "data" / "example.com" / "raw" / "network_example.com.txt").read_bytes(),
                b"capture-data",
            )
            self.assertTrue(
                (dest / "data" / "example.com" / "analysis" / "final_report.json").is_file()
            )
            self.assertFalse((dest / "data" / "other.com").exists())

    def test_pipeline_ephemeral_workspace_hydrates_uploads_and_cleans_local(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work_root = root / "work"
            manifest = root / "manifest.json"
            client = _FakeS3Client()
            client.objects[("my-zone", "data/example.com/raw/network_example.com.txt")] = {
                "body": b"remote-capture",
                "content_type": "text/plain",
            }
            with patch.dict(
                os.environ,
                {
                    "COMPANY_SCRAPERS_DISABLE_DOTENV": "1",
                    "BUNNY_STORAGE_ZONE": "my-zone",
                    "BUNNY_STORAGE_PASSWORD": "secret",
                    "BUNNY_UPLOAD_MANIFEST": str(manifest),
                },
                clear=False,
            ):
                report = run_pipeline(
                    company_name="Example",
                    domain="example.com",
                    analyzers=[],
                    run_scrapy_first=False,
                    collect_infra=False,
                    run_ai_analysis=False,
                    collect_exa=False,
                    collect_regulatory_data=False,
                    upload_to_bunny=True,
                    bunny_client=client,
                    ephemeral_workspace=True,
                    hydrate_from_bunny=True,
                    cleanup_local=True,
                    work_root=work_root,
                )
            self.assertEqual(report["storage"]["hydrate"]["downloaded"], 1)
            self.assertEqual(report["storage"]["bunny"]["status"], "completed")
            self.assertEqual(
                report["storage"]["bunny"]["s3_prefix"],
                "data/example.com/",
            )
            self.assertTrue(
                any(key == "data/example.com/raw/network_example.com.txt" for _, key in client.objects)
            )
            self.assertTrue(
                any(key == "data/example.com/analysis/final_report.json" for _, key in client.objects)
            )
            self.assertEqual(list(work_root.iterdir()), [])

    def test_pipeline_uploads_raw_and_analysis_files_when_enabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw = root / "data" / "example.com" / "raw"
            analysis = root / "data" / "example.com" / "analysis"
            raw.mkdir(parents=True)
            (raw / "network_example.com.txt").write_text("capture", encoding="utf-8")
            client = _FakeS3Client()
            manifest = root / "manifest.json"
            with patch.dict(
                os.environ,
                {
                    "COMPANY_SCRAPERS_DISABLE_DOTENV": "1",
                    "BUNNY_STORAGE_ZONE": "my-zone",
                    "BUNNY_STORAGE_PASSWORD": "secret",
                    "BUNNY_UPLOAD_MANIFEST": str(manifest),
                },
                clear=False,
            ):
                report = run_pipeline(
                    company_name="Example",
                    domain="example.com",
                    raw_dir=raw,
                    analysis_dir=analysis,
                    analyzers=[],
                    run_scrapy_first=False,
                    collect_infra=False,
                    run_ai_analysis=False,
                    collect_exa=False,
                    collect_regulatory_data=False,
                    upload_to_bunny=True,
                    bunny_client=client,
                )
        bunny = report["storage"]["bunny"]
        self.assertIn(bunny["status"], {"completed", "partial"})
        self.assertGreaterEqual(bunny["uploaded"], 2)
        self.assertTrue(any(key.endswith("network_example.com.txt") for _, key in client.objects))
        self.assertTrue(any(key.endswith("final_report.json") for _, key in client.objects))
        stored = {
            key: value
            for (_, key), value in client.objects.items()
            if key.endswith("final_report.json")
        }
        uploaded_report = json.loads(next(iter(stored.values()))["body"].decode("utf-8"))
        self.assertEqual(uploaded_report["domain"], "example.com")
        self.assertIn("storage", uploaded_report)


if __name__ == "__main__":
    unittest.main()
