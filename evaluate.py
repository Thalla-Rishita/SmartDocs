"""Benchmark field extraction against the labelled samples.

Run from the repository root:  python evaluate.py            (add --save to refresh
samples/evaluation.json, which the app's overview page displays)

For every field of every sample the extracted value is compared with the
ground truth in samples/ground_truth.json:

  precision = correct values / values the system produced
  recall    = correct values / values that exist in the ground truth

It also reports how the confidence gate routed the documents: how many were
auto-accepted, and whether any auto-accepted document contained a wrong field
(the costly kind of mistake, because nobody would look at it).
"""
from __future__ import annotations

import json
import re
import sys
from collections import defaultdict
from pathlib import Path

import extraction

SAMPLES = Path(__file__).resolve().parent / "samples"


def normalise(field: str, value: str) -> str:
    value = value.strip()
    if field in extraction.AMOUNT_FIELDS and value:
        amount = extraction.parse_amount(value)  # 2.450,00 and 2,450.00 both mean 2450.00
        return f"{amount:.2f}" if amount is not None else value.lower()
    if field in extraction.DATE_FIELDS and value:
        parsed = extraction.parse_date(value)
        return parsed.isoformat() if parsed else value.lower()
    return re.sub(r"\s+", " ", value).lower().strip(" .,;:")


def evaluate() -> dict:
    truth = json.loads((SAMPLES / "ground_truth.json").read_text(encoding="utf-8"))
    per_field = defaultdict(lambda: {"correct": 0, "predicted": 0, "actual": 0})
    documents = []
    items = {"correct": 0, "predicted": 0, "actual": 0}
    for name, expected in truth.items():
        data = (SAMPLES / name).read_bytes()
        result = extraction.process(data, name, extraction.AUTO_DETECT)
        doc_type = expected["document_type"]
        if result["document_type"] != doc_type:
            # Score the fields under the true type, but record the classifier miss.
            values, _ = extraction.parse_fields(result["source_text"], doc_type, result["ocr_confidence"])
        else:
            values = result["values"]
        wrong = []
        for field, want in expected["fields"].items():
            got = values.get(field, "")
            stats = per_field[(doc_type, field)]
            stats["actual"] += bool(want.strip())
            stats["predicted"] += bool(got.strip())
            if got.strip() and want.strip() and normalise(field, got) == normalise(field, want):
                stats["correct"] += 1
            elif normalise(field, got) != normalise(field, want):
                wrong.append(f"{field}: got {got!r}, expected {want!r}")
        # Line items: an item is correct when its description and amount both match.
        want_items = {(normalise("", row["description"]), row["amount"]) for row in expected.get("line_items", [])}
        got_items = {(normalise("", row["description"]), row["amount"]) for row in result["line_items"]}
        items["correct"] += len(want_items & got_items); items["predicted"] += len(got_items); items["actual"] += len(want_items)
        documents.append({"name": name, "type_ok": result["document_type"] == doc_type, "detected": result["document_type"],
                          "status": result["status"], "overall": result["overall_confidence"],
                          "ocr": result["ocr_confidence"], "wrong": wrong})
    return {"per_field": per_field, "documents": documents, "line_items": items}


def ratio(a: int, b: int) -> str:
    return f"{a / b:6.1%}" if b else "   n/a"


def main() -> int:
    report = evaluate()
    totals = {"correct": 0, "predicted": 0, "actual": 0}
    by_type = defaultdict(lambda: {"correct": 0, "predicted": 0, "actual": 0})
    print(f"{'Document type':<18}{'Field':<18}{'Precision':>10}{'Recall':>9}{'Correct':>9}{'Found':>7}{'Truth':>7}")
    for (doc_type, field), s in report["per_field"].items():
        print(f"{doc_type:<18}{field:<18}{ratio(s['correct'], s['predicted']):>10}{ratio(s['correct'], s['actual']):>9}"
              f"{s['correct']:>9}{s['predicted']:>7}{s['actual']:>7}")
        for key in totals:
            totals[key] += s[key]; by_type[doc_type][key] += s[key]
    print()
    for doc_type, s in by_type.items():
        print(f"{doc_type:<36}{ratio(s['correct'], s['predicted']):>10}{ratio(s['correct'], s['actual']):>9}")
    print(f"{'ALL FIELDS':<36}{ratio(totals['correct'], totals['predicted']):>10}{ratio(totals['correct'], totals['actual']):>9}")

    docs = report["documents"]
    li = report["line_items"]
    print(f"{'LINE ITEMS':<36}{ratio(li['correct'], li['predicted']):>10}{ratio(li['correct'], li['actual']):>9}")

    print(f"\n{'Sample':<18}{'Type':<8}{'Gate decision':<16}{'Conf':>5}{'OCR':>5}  Wrong fields")
    for d in docs:
        ocr = "-" if d["ocr"] is None else str(d["ocr"])
        print(f"{d['name']:<18}{'ok' if d['type_ok'] else 'MISS':<8}{d['status']:<16}{d['overall']:>5}{ocr:>5}  "
              f"{'; '.join(d['wrong']) or '-'}")
    accepted = [d for d in docs if d["status"] == "Auto-accepted"]
    bad_accepts = [d for d in accepted if d["wrong"]]
    clean_reviews = [d for d in docs if d["status"] == "Needs review" and not d["wrong"]]
    print(f"\nDocument type detected correctly: {sum(d['type_ok'] for d in docs)}/{len(docs)}")
    print(f"Auto-accepted: {len(accepted)}/{len(docs)}; of those, with a wrong field: {len(bad_accepts)}")
    print(f"Sent to review: {len(docs) - len(accepted)}/{len(docs)}; of those, actually all correct: {len(clean_reviews)}")

    if "--save" in sys.argv:
        percent = lambda a, b: round(100 * a / b, 1) if b else 0.0
        summary = {
            "samples": len(docs),
            "precision": percent(totals["correct"], totals["predicted"]), "recall": percent(totals["correct"], totals["actual"]),
            "by_type": [{"type": doc_type, "precision": percent(s["correct"], s["predicted"]), "recall": percent(s["correct"], s["actual"])}
                        for doc_type, s in by_type.items()],
            "line_items": {"precision": percent(li["correct"], li["predicted"]), "recall": percent(li["correct"], li["actual"])},
            "auto_accepted": len(accepted), "wrongly_accepted": len(bad_accepts),
            "types_detected": sum(d["type_ok"] for d in docs),
        }
        (SAMPLES / "evaluation.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8", newline="\n")
        print(f"\nSaved the summary to {SAMPLES / 'evaluation.json'} (shown on the app's overview page).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
