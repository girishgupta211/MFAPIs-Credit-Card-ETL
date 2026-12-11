"""Collect live product pages and refetch official document fallbacks when primary pages fail."""
import json
from pathlib import Path

from dotenv import load_dotenv

from pipeline.catalog import ROOT, Store, execute, export_snapshot
from pipeline.evidence import Collector


def _build_fallback_entry(product):
    fallback = product.get("fallback_source")
    if isinstance(fallback, dict) and fallback.get("source_url"):
        doc_url = fallback["source_url"]
        expected_hash = fallback.get("archived_hash")
    elif product.get("terms_url"):
        doc_url = product["terms_url"]
        expected_hash = None
    elif product.get("fee_schedule"):
        doc_url = product["fee_schedule"]
        expected_hash = None
    else:
        return None
    entry = {
        "issuer": product["issuer"],
        "card_name": product["card_name"],
        "official_url": product["source_url"],
        "source_url": doc_url,
    }
    if expected_hash:
        entry["expected_hash"] = expected_hash
    if product.get("fee_schedule"):
        entry["fee_schedule"] = product["fee_schedule"]
    if product.get("terms_url") and product["terms_url"] != doc_url:
        entry["terms_url"] = product["terms_url"]
    return entry


def run_coverage(store, products=None, output_dir=Path("live"), collector=None, min_records=50, min_issuers=10):
    output_dir = Path(output_dir)
    if products is None:
        products = json.loads((ROOT / "config/products.json").read_text(encoding="utf-8"))
    collector = collector or Collector(output_dir / "raw")
    live = execute(store, products, output_dir, sample=False, collector=collector)

    unresolved_urls = {e["source_url"] for e in live["events"] if e["result"] == "failed"}
    unresolved_urls.update(
        e["source_url"]
        for e in live["events"]
        if e["result"] == "flagged"
        and "no supported product facts" in e.get("issues", ())
        and all(
            issue
            in {
                "no supported product facts",
                "product identity requires review",
                "cashback PDF layout requires review",
            }
            for issue in e.get("issues", ())
        )
    )
    accepted_official_urls = {row["official_url"] for row in store.export()}
    fallback_targets = []
    for product in products:
        primary_url = product["source_url"]
        if primary_url in unresolved_urls and primary_url not in accepted_official_urls:
            candidate = _build_fallback_entry(product)
            if candidate is not None:
                fallback_targets.append(candidate)

    combined = output_dir / "combined"
    if fallback_targets:
        fallback_report = execute(
            store,
            fallback_targets,
            combined,
            sample=False,
            collector=collector,
            source_kind="official_document_fallback",
        )
        fallback_counts = fallback_report["counts"]
    else:
        export_snapshot(store, combined, live["counts"])
        fallback_counts = {}

    quality = json.loads((combined / "quality.json").read_text(encoding="utf-8"))
    statuses = {}
    pending_reviews = 0
    for row in store.export():
        statuses[row["data_status"]] = statuses.get(row["data_status"], 0) + 1
        if row.get("pending_review"):
            pending_reviews += 1
    quality.update(
        statuses=statuses,
        pending_reviews=pending_reviews,
        live_counts=live["counts"],
        fallback_counts=fallback_counts,
    )
    (combined / "quality.json").write_text(json.dumps(quality, indent=2), encoding="utf-8")
    print("Combined coverage", json.dumps(quality), flush=True)
    return int(quality["record_count"] < min_records or len(quality["issuer_counts"]) < min_issuers)


def main():
    load_dotenv(override=False)
    store = Store()
    try:
        return run_coverage(store)
    finally:
        store.db.close()


if __name__ == "__main__":
    raise SystemExit(main())
