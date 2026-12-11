import hashlib
from pathlib import Path
import tempfile
import unittest

from pipeline.coverage import run_coverage
from pipeline.evidence import ArchiveStore, document
from tests.test_catalog import open_store


class FakeS3Client:
    def __init__(self):
        self.objects = {}
        self.put_calls = 0

    def head_object(self, Bucket, Key):
        if (Bucket, Key) not in self.objects:
            raise KeyError("NotFound")
        return {"ContentLength": len(self.objects[(Bucket, Key)]["Body"])}

    def put_object(self, Bucket, Key, Body, ContentType):
        self.put_calls += 1
        self.objects[(Bucket, Key)] = {"Body": Body, "ContentType": ContentType}


class StubCollector:
    def __init__(self, responses, archive_store):
        self.responses = responses
        self.store = archive_store
        self.links = {}
        self.archive_paths = {}

    def archive_path(self, digest):
        return self.archive_paths.get(digest)

    def fetch(self, url, redirects=0):
        if url not in self.responses:
            raise ValueError("source HTTP 503")
        body, pdf = self.responses[url]
        digest = hashlib.sha256(body).hexdigest()
        ext = ".pdf" if pdf else ".html"
        ctype = "application/pdf" if pdf else "text/html; charset=utf-8"
        self.archive_paths[digest] = self.store.put(digest, ext, body, ctype)
        self.links = {}
        return document(body, pdf, url, self.links), digest, "pdf" if pdf else "html"


class CoverageAndArchiveTests(unittest.TestCase):
    def test_durable_archive_store_writes_s3_and_deduplicates_by_hash(self):
        s3 = FakeS3Client()
        with tempfile.TemporaryDirectory() as tmp:
            archive = ArchiveStore(Path(tmp) / "raw", bucket="mfapis-archive", prefix="raw", s3_client=s3)
            body = b"<html><main><p>Joining fee: INR 500</p></main></html>"
            digest = hashlib.sha256(body).hexdigest()
            uri1 = archive.put(digest, ".html", body, "text/html")
            uri2 = archive.put(digest, ".html", body, "text/html")
            self.assertEqual(uri1, f"s3://mfapis-archive/raw/{digest[:2]}/{digest}.html")
            self.assertEqual(uri1, uri2)
            self.assertEqual(s3.put_calls, 1)
            self.assertTrue((Path(tmp) / "raw" / f"{digest}.html").exists())

    def test_coverage_refetches_official_fallback_live_without_sample_fixtures(self):
        s3 = FakeS3Client()
        with tempfile.TemporaryDirectory() as tmp:
            store = open_store()
            try:
                archive = ArchiveStore(Path(tmp) / "raw", bucket="mfapis-archive", prefix="raw", s3_client=s3)
                live_html = (
                    b"<html><title>Coral Credit Card</title><main>"
                    b"<p>Coral Credit Card</p><p>Joining fee: INR 500</p>"
                    b'<a href="https://www.icici.bank.in/apply">Apply Now</a>'
                    b"</main></html>"
                )
                schedule_html = (
                    b"<html><title>SBI Schedule</title><main>"
                    b"<p>SimplyCLICK SBI Card 499 499</p>"
                    b"</main></html>"
                )
                collector = StubCollector(
                    {
                        "https://www.icici.bank.in/cards/coral": (live_html, False),
                        # Note: primary SBI URL is missing -> simulates 503 failure
                        "https://www.sbicard.com/schedule": (schedule_html, False),
                    },
                    archive,
                )
                products = [
                    {
                        "issuer": "ICICI Bank",
                        "card_name": "Coral Credit Card",
                        "source_url": "https://www.icici.bank.in/cards/coral",
                    },
                    {
                        "issuer": "SBI Card",
                        "card_name": "SimplyCLICK SBI Card",
                        "source_url": "https://www.sbicard.com/cards/simplyclick",
                        "fee_schedule": "https://www.sbicard.com/schedule",
                        "fallback_source": {
                            "source_url": "https://www.sbicard.com/schedule",
                            "source_type": "html",
                        },
                    },
                ]

                rc = run_coverage(
                    store,
                    products=products,
                    output_dir=Path(tmp) / "live",
                    collector=collector,
                    min_records=2,
                    min_issuers=2,
                )
                self.assertEqual(rc, 0)

                exported = {row["card_name"]: row for row in store.export()}
                self.assertEqual(set(exported), {"Coral Credit Card", "SimplyCLICK SBI Card"})

                sbi = exported["SimplyCLICK SBI Card"]
                self.assertEqual(sbi["data_status"], "official_document_fallback")
                self.assertEqual(sbi["official_url"], "https://www.sbicard.com/cards/simplyclick")
                self.assertEqual(sbi["source_url"], "https://www.sbicard.com/schedule")
                self.assertEqual((sbi["joining_fee"], sbi["annual_fee"]), (499, 499))

                history_paths = store.sql(
                    "SELECT archive_path FROM mf_history WHERE archive_path IS NOT NULL"
                ).fetchall()
                self.assertEqual(len(history_paths), 2)
                for (uri,) in history_paths:
                    self.assertTrue(uri.startswith("s3://mfapis-archive/raw/"))
            finally:
                store.db.close()
