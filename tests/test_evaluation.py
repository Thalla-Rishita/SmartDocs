"""The labelled samples must keep extracting well, and the gate must never
auto-accept a document that contains a wrong field."""
from __future__ import annotations

import json

import evaluate
from conftest import needs_tesseract


def test_ground_truth_matches_the_sample_files():
    truth = json.loads((evaluate.SAMPLES / "ground_truth.json").read_text(encoding="utf-8"))
    assert len(truth) >= 10
    assert all((evaluate.SAMPLES / name).exists() for name in truth)
    assert {entry["document_type"] for entry in truth.values()} == {"Invoice", "Receipt", "Application form"}


@needs_tesseract
def test_extraction_quality_on_labelled_samples():
    report = evaluate.evaluate()
    correct = sum(s["correct"] for s in report["per_field"].values())
    predicted = sum(s["predicted"] for s in report["per_field"].values())
    actual = sum(s["actual"] for s in report["per_field"].values())
    assert correct / predicted >= 0.9, "precision dropped below 90%"
    assert correct / actual >= 0.9, "recall dropped below 90%"
    wrongly_accepted = [d["name"] for d in report["documents"] if d["status"] == "Auto-accepted" and d["wrong"]]
    assert wrongly_accepted == [], f"auto-accepted with wrong fields: {wrongly_accepted}"
    assert all(d["type_ok"] for d in report["documents"])
    items = report["line_items"]
    assert items["actual"] >= 8 and items["correct"] / items["predicted"] >= 0.6 and items["correct"] / items["actual"] >= 0.6


def test_saved_summary_matches_the_sample_set():
    saved = json.loads((evaluate.SAMPLES / "evaluation.json").read_text(encoding="utf-8"))
    truth = json.loads((evaluate.SAMPLES / "ground_truth.json").read_text(encoding="utf-8"))
    assert saved["samples"] == len(truth) and saved["wrongly_accepted"] == 0 and 0 <= saved["line_items"]["recall"] <= 100
