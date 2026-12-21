#!/usr/bin/env python3
"""
model_specializer_auditor.py — Portable, zero-dependency ML/Agent Hygiene & Metric-Receipt Auditor.

Inspired by Google Research's Model Specializer (arXiv:2612.25603, Dec 18, 2026):
  1. `audit-data`     — Data hygiene & leakage gate (class imbalance, accuracy trap,
                        group/entity split leakage, exact duplicate leakage,
                        rare-class starvation, context-length outliers).
  2. `audit-metrics`  — Independent Auditor Agent with HARD VETO on ungrounded numbers
                        (every claimed metric must trace to raw sandbox execution receipt;
                        flags missing baseline comparisons and uncaveated small test sets).
  3. `route-strategy` — Deterministic router between keep_baseline, retrieval_or_rules,
                        apo_prompt_opt, traditional_ml, and sft_finetune.
  4. `selftest`       — Falsifiable multi-persona adversarial stress test (Novice,
                        Skeptical Expert, Confused Expert + clean control). Exits 2
                        if any injected defect slips through OR if clean control fails.

Zero external dependencies (stdlib only). Optional ledger via AOM_VERIFY_LEDGER env var.
Exit codes: 0 = PASS · 1 = usage/input error · 2 = FAIL / HARD VETO.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

METRIC_PATTERNS = (
    re.compile(
        r"\b(?P<name>macro[-_\s]?f1|micro[-_\s]?f1|weighted[-_\s]?f1|f1|accuracy|acc|"
        r"precision|recall|pr[-_\s]?auc|roc[-_\s]?auc|auc|rmse|mae|pass\s*rate|"
        r"balanced\s*accuracy)\b\s*[:=isof\s]{0,6}\s*(?P<val>\d{1,3}(?:\.\d+)?)\s*(?P<unit>%|pts?|points?)?",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?P<sign>[+-])\s*(?P<val>\d{1,3}(?:\.\d+)?)\s*(?P<unit>pts?|points?|percentage\s+points?|%)",
        re.IGNORECASE,
    ),
)

IMPROVEMENT_CLAIM_RE = re.compile(
    r"(\+\s*\d+(?:\.\d+)?\s*(?:pts?|points?|%|percentage\s+points?)|"
    r"\b(?:improved|outperformed|beats?|better\s+than\s+baseline|gain(?:ed)?\s+of)\b)",
    re.IGNORECASE,
)

BASELINE_MENTION_RE = re.compile(
    r"\b(?:baseline|untuned|base\s+model|control|before\s+tuning|vs\.?\s+base)\b",
    re.IGNORECASE,
)

SMALL_SET_CAVEAT_RE = re.compile(
    r"\b(?:small\s+(?:test|eval|sample)\s*set|limited\s+sample|preliminary|"
    r"n\s*=\s*\d+|confidence\s+interval|wide\s+variance|caveat)\b",
    re.IGNORECASE,
)


@dataclass
class AuditFinding:
    rule: str
    severity: str  # "HIGH" | "MED" | "LOW"
    detail: str
    remediation: str


@dataclass
class DataAuditReport:
    passed: bool
    recommended_metric: str
    recommended_split: str
    stats: dict[str, Any] = field(default_factory=dict)
    findings: list[AuditFinding] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "recommended_metric": self.recommended_metric,
            "recommended_split": self.recommended_split,
            "stats": self.stats,
            "findings": [asdict(f) for f in self.findings],
        }


def _norm_text(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def _hash_text(s: str) -> str:
    return hashlib.sha256(_norm_text(s).encode("utf-8")).hexdigest()[:16]


def load_rows(path: str | Path) -> list[dict[str, Any]]:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Dataset not found: {p}")
    suffix = p.suffix.lower()
    if suffix == ".jsonl":
        rows: list[dict[str, Any]] = []
        with p.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    rows.append(json.loads(line))
        return rows
    if suffix == ".json":
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return data
        raise ValueError("JSON dataset must be a list of objects")
    if suffix == ".csv":
        with p.open("r", encoding="utf-8", newline="") as f:
            return list(csv.DictReader(f))
    raise ValueError(f"Unsupported dataset format: {suffix} (use .csv, .jsonl, .json)")


def audit_dataset(
    train_rows: list[dict[str, Any]],
    test_rows: list[dict[str, Any]] | None = None,
    *,
    label_col: str | None = None,
    group_col: str | None = None,
    text_col: str | None = None,
    requested_metric: str | None = None,
    max_chars: int = 128_000,
    min_class_count: int = 5,
    imbalance_block_ratio: float = 5.0,
) -> DataAuditReport:
    """Inspect train/test datasets for leakage, imbalance traps, starvation, and outliers."""
    findings: list[AuditFinding] = []
    stats: dict[str, Any] = {
        "n_train": len(train_rows),
        "n_test": len(test_rows) if test_rows is not None else 0,
    }
    recommended_metric = (requested_metric or "macro_f1").strip().lower()
    recommended_split = "group_split" if group_col else "stratified_split"

    if not train_rows:
        findings.append(
            AuditFinding(
                rule="DH-00 empty-train",
                severity="HIGH",
                detail="Training split is empty (0 rows).",
                remediation="Provide a non-empty training split before tuning or evaluation.",
            )
        )
        return DataAuditReport(False, "macro_f1", recommended_split, stats, findings)

    if label_col:
        counts = Counter(str(r.get(label_col, "")).strip() for r in train_rows)
        stats["class_counts"] = dict(counts)
        stats["n_classes"] = len(counts)
        if len(counts) >= 2:
            maj = max(counts.values())
            min_c = min(counts.values())
            ratio = round(maj / max(min_c, 1), 2)
            min_pct = round(100.0 * min_c / len(train_rows), 3)
            stats["imbalance_ratio"] = ratio
            stats["minority_pct"] = min_pct

            if ratio >= imbalance_block_ratio:
                recommended_metric = "macro_f1"
                req_norm = (requested_metric or "").strip().lower()
                if req_norm in {"accuracy", "acc", "raw_accuracy"}:
                    findings.append(
                        AuditFinding(
                            rule="DH-01 accuracy-trap-blocked",
                            severity="HIGH",
                            detail=(
                                f"Requested raw '{requested_metric}' on skewed dataset "
                                f"(imbalance ratio {ratio}:1, minority={min_pct}%). "
                                "A trivial majority-class predictor inflates accuracy."
                            ),
                            remediation="Reject raw accuracy; tune and report macro_f1 or pr_auc.",
                        )
                    )
                else:
                    findings.append(
                        AuditFinding(
                            rule="DH-01 class-imbalance",
                            severity="MED",
                            detail=(
                                f"Severe class imbalance detected ({ratio}:1, minority={min_pct}%). "
                                "Defaulting recommended metric to macro_f1."
                            ),
                            remediation="Use macro_f1 / pr_auc and stratified or group-stratified splits.",
                        )
                    )

            rare = {k: v for k, v in counts.items() if v < min_class_count}
            if rare:
                findings.append(
                    AuditFinding(
                        rule="DH-02 rare-class-starvation",
                        severity="MED",
                        detail=f"Classes below {min_class_count} training examples: {rare}.",
                        remediation="Merge rare labels, collect examples, or switch to few-shot/APO.",
                    )
                )

    if test_rows and group_col:
        train_groups = {
            str(r.get(group_col, "")).strip()
            for r in train_rows
            if r.get(group_col) not in (None, "")
        }
        test_groups = {
            str(r.get(group_col, "")).strip()
            for r in test_rows
            if r.get(group_col) not in (None, "")
        }
        overlap = sorted(train_groups & test_groups)
        stats["group_overlap_count"] = len(overlap)
        if overlap:
            sample = overlap[:5]
            findings.append(
                AuditFinding(
                    rule="DH-03 group-leakage",
                    severity="HIGH",
                    detail=(
                        f"{len(overlap)} '{group_col}' IDs appear in both train and test splits "
                        f"(sample: {sample})."
                    ),
                    remediation=f"Regroup splits by '{group_col}' (GroupKFold / zero entity overlap).",
                )
            )

    if text_col:
        train_hashes = [_hash_text(str(r.get(text_col, ""))) for r in train_rows]
        train_hash_set = set(train_hashes)
        dup_within = len(train_hashes) - len(train_hash_set)
        stats["train_exact_duplicates"] = dup_within
        if dup_within > 0:
            dup_pct = round(100.0 * dup_within / len(train_rows), 2)
            if dup_pct >= 5.0:
                findings.append(
                    AuditFinding(
                        rule="DH-04 within-train-duplicates",
                        severity="MED",
                        detail=f"{dup_within} exact duplicate rows ({dup_pct}%) inside training split.",
                        remediation="Deduplicate before splitting to avoid overweighting repeated items.",
                    )
                )

        if test_rows:
            test_hashes = [_hash_text(str(r.get(text_col, ""))) for r in test_rows]
            cross_overlap = len(train_hash_set & set(test_hashes))
            stats["cross_split_duplicate_count"] = cross_overlap
            if cross_overlap > 0:
                findings.append(
                    AuditFinding(
                        rule="DH-05 cross-split-duplicate-leakage",
                        severity="HIGH",
                        detail=f"{cross_overlap} exact text items appear in both train and test splits.",
                        remediation="Deduplicate globally before splitting train/test.",
                    )
                )

        lengths = [len(str(r.get(text_col, ""))) for r in train_rows]
        if test_rows:
            lengths.extend(len(str(r.get(text_col, ""))) for r in test_rows)
        over = sum(1 for n in lengths if n > max_chars)
        stats["max_text_chars"] = max(lengths) if lengths else 0
        stats["length_outliers_over_cap"] = over
        if over > 0:
            findings.append(
                AuditFinding(
                    rule="DH-06 context-length-outlier",
                    severity="MED",
                    detail=f"{over} rows exceed max_chars={max_chars} (max observed: {stats['max_text_chars']}).",
                    remediation="Filter, chunk, or retain untuned baseline rather than truncating silently.",
                )
            )

    if test_rows is not None and 0 < len(test_rows) < 30:
        findings.append(
            AuditFinding(
                rule="DH-07 small-test-set",
                severity="LOW",
                detail=f"Test split has only n={len(test_rows)} examples (<30); high variance risk.",
                remediation="Always report small test-set caveat alongside evaluation metrics.",
            )
        )

    passed = not any(f.severity == "HIGH" for f in findings)
    return DataAuditReport(passed, recommended_metric, recommended_split, stats, findings)


def _flatten_numbers(obj: Any, out: list[float] | None = None) -> list[float]:
    if out is None:
        out = []
    if isinstance(obj, bool):
        return out
    if isinstance(obj, (int, float)):
        out.append(float(obj))
    elif isinstance(obj, str):
        for m in re.findall(r"(?<![A-Za-z0-9_])([+-]?\d+(?:\.\d+)?)\b", obj):
            try:
                out.append(float(m))
            except ValueError:
                pass
    elif isinstance(obj, dict):
        for v in obj.values():
            _flatten_numbers(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _flatten_numbers(v, out)
    return out


def _matches_receipt_value(
    claimed: float,
    unit: str,
    receipt_nums: list[float],
    tol_pct: float = 0.05,
) -> bool:
    candidates = [claimed]
    if unit == "%" or claimed > 1.0:
        candidates.append(claimed / 100.0)
    if 0.0 < claimed <= 1.0:
        candidates.append(claimed * 100.0)

    for c in candidates:
        tol = tol_pct if c >= 1.0 else max(tol_pct / 100.0, 0.002)
        for r in receipt_nums:
            if abs(c - r) <= tol:
                return True
    return False


def audit_metrics(
    report_text: str,
    receipt: dict[str, Any],
    *,
    raw_log: str = "",
    tol_pct: float = 0.05,
) -> dict[str, Any]:
    """Independent Auditor Agent check: hard veto on ungrounded numbers or omitted caveats."""
    receipt_nums = _flatten_numbers(receipt)
    if raw_log:
        receipt_nums.extend(_flatten_numbers(raw_log))

    violations: list[dict[str, str]] = []
    claimed_metrics: list[dict[str, Any]] = []
    seen_spans: set[tuple[int, int]] = set()

    for pat in METRIC_PATTERNS:
        for m in pat.finditer(report_text):
            span = m.span()
            if any(not (span[1] <= s[0] or span[0] >= s[1]) for s in seen_spans):
                continue
            seen_spans.add(span)
            val = float(m.group("val"))
            unit = (m.group("unit") or "").lower().strip()
            name = m.groupdict().get("name") or "delta"
            grounded = _matches_receipt_value(val, unit, receipt_nums, tol_pct=tol_pct)
            claimed_metrics.append(
                {
                    "name": name.strip().lower(),
                    "value": val,
                    "unit": unit,
                    "excerpt": m.group(0).strip(),
                    "grounded": grounded,
                }
            )
            if not grounded:
                violations.append(
                    {
                        "rule": "AUD-01 ungrounded-metric",
                        "severity": "HIGH",
                        "detail": f"Claimed '{m.group(0).strip()}' cannot be traced to sandbox execution receipt.",
                    }
                )

    if IMPROVEMENT_CLAIM_RE.search(report_text):
        has_baseline_in_text = bool(BASELINE_MENTION_RE.search(report_text))
        has_baseline_in_receipt = any(
            k in json.dumps(receipt).lower() for k in ("baseline", "before", "untuned")
        )
        if not (has_baseline_in_text and has_baseline_in_receipt):
            violations.append(
                {
                    "rule": "AUD-02 missing-baseline-comparison",
                    "severity": "HIGH",
                    "detail": (
                        "Improvement claimed without both textual baseline comparison and "
                        "baseline metric inside the sandbox receipt."
                    ),
                }
            )

    n_test = receipt.get("n_test")
    if isinstance(n_test, (int, float)) and 0 < n_test < 30:
        if not SMALL_SET_CAVEAT_RE.search(report_text):
            violations.append(
                {
                    "rule": "AUD-03 small-test-set-uncaveated",
                    "severity": "HIGH",
                    "detail": f"Receipt indicates small test set (n_test={int(n_test)} < 30) with no caveat in report.",
                }
            )

    approved = not any(v["severity"] == "HIGH" for v in violations)
    return {
        "approved": approved,
        "verdict": "APPROVE" if approved else "VETO",
        "claimed_count": len(claimed_metrics),
        "grounded_count": sum(1 for c in claimed_metrics if c["grounded"]),
        "claimed_metrics": claimed_metrics,
        "violations": violations,
    }


def route_strategy(
    *,
    n_train: int,
    task_type: str = "classification",
    volatile_rules: bool = False,
    data_audit_passed: bool = True,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Deterministic strategy router with untuned baseline preservation."""
    if not data_audit_passed:
        return {
            "strategy": "block_fix_data_first",
            "reasons": ["Data hygiene audit failed (HIGH finding); fix leakage or metric trap first."],
        }

    if before is not None and after is not None:
        held_b = float(before.get("heldout_pct", before.get("overall_pct", 0.0)))
        held_a = float(after.get("heldout_pct", after.get("overall_pct", 0.0)))
        over_b = float(before.get("overall_pct", held_b))
        over_a = float(after.get("overall_pct", held_a))
        fp_b = float(before.get("clean_fp_rate_pct", 0.0))
        fp_a = float(after.get("clean_fp_rate_pct", 0.0))
        if held_a < held_b or over_a <= over_b or fp_a > fp_b:
            return {
                "strategy": "keep_baseline",
                "reasons": [
                    (
                        f"Candidate did not beat baseline cleanly "
                        f"(heldout {held_b}->{held_a}, overall {over_b}->{over_a}, fp {fp_b}->{fp_a})."
                    ),
                ],
            }

    if volatile_rules:
        return {
            "strategy": "retrieval_or_rules",
            "reasons": ["Business rules change frequently; prefer dynamic retrieval/Markdown rules over retraining."],
        }

    if task_type in {"summarization", "generation", "extraction_open"} or (50 <= n_train < 500):
        return {
            "strategy": "apo_prompt_opt",
            "reasons": [
                (
                    f"n_train={n_train}, task_type='{task_type}': automated instruction optimization "
                    "avoids SFT style overfitting and low-data memorization."
                ),
            ],
        }

    if n_train < 50:
        return {
            "strategy": "retrieval_or_rules",
            "reasons": [f"Very small dataset (n_train={n_train} < 50); use few-shot/retrieval before tuning."],
        }

    if task_type in {"tabular", "classification_skewed"}:
        return {
            "strategy": "traditional_ml",
            "reasons": ["Structured/skewed classification: evaluate calibrated classical baseline before LLM SFT."],
        }

    return {
        "strategy": "sft_finetune",
        "reasons": [f"n_train={n_train} >= 500 with stable rules and clean splits: eligible for SFT fine-tuning."],
    }


def _append_ledger(mode: str, passed: bool, detail: str) -> None:
    ledger = os.environ.get("AOM_VERIFY_LEDGER", "").strip()
    if not ledger:
        return
    try:
        p = Path(ledger)
        p.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "ts": datetime.now(UTC).isoformat(),
            "tool": "model_specializer_auditor",
            "mode": mode,
            "pass": passed,
            "detail": detail,
        }
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except OSError:
        pass


def run_selftest(quiet: bool = False) -> int:
    """Falsifiable multi-persona stress test + clean control. Returns 0 on PASS, 2 on FAIL."""
    checks: list[tuple[str, bool, str]] = []

    skewed_train = [{"id": f"u{i}", "text": f"safe comment {i}", "label": "safe"} for i in range(499)]
    skewed_train.append({"id": "u499", "text": "toxic comment 499", "label": "toxic"})
    r1a = audit_dataset(skewed_train, label_col="label", text_col="text")
    checks.append((
        "novice_imbalance_switches_to_macro_f1",
        r1a.recommended_metric == "macro_f1" and any(f.rule == "DH-01 class-imbalance" for f in r1a.findings),
        f"metric={r1a.recommended_metric}",
    ))

    pt_train = [{"patient_id": "P1", "text": "visit A", "label": "pos"}, {"patient_id": "P2", "text": "visit B", "label": "neg"}]
    pt_test = [{"patient_id": "P1", "text": "visit C", "label": "pos"}]
    r1b = audit_dataset(pt_train, pt_test, label_col="label", group_col="patient_id", text_col="text")
    checks.append((
        "novice_patient_leakage_blocked",
        (not r1b.passed) and any(f.rule == "DH-03 group-leakage" for f in r1b.findings),
        f"passed={r1b.passed}",
    ))

    r2a = audit_metrics(
        "Model achieved macro-F1: 84.2% vs baseline 53.0% (+31.2 pts).",
        receipt={"macro_f1": 0.726, "baseline_macro_f1": 0.530, "delta_pts": 19.6, "n_test": 200},
    )
    checks.append((
        "skeptical_ungrounded_metric_vetoed",
        (not r2a["approved"]) and any(v["rule"] == "AUD-01 ungrounded-metric" for v in r2a["violations"]),
        f"verdict={r2a['verdict']}",
    ))

    r2b = audit_metrics(
        "Model improved with macro-F1: 72.6% (+19.6 pts).",
        receipt={"macro_f1": 0.726, "delta_pts": 19.6, "n_test": 200},
    )
    checks.append((
        "skeptical_missing_baseline_vetoed",
        (not r2b["approved"]) and any(v["rule"] == "AUD-02 missing-baseline-comparison" for v in r2b["violations"]),
        f"verdict={r2b['verdict']}",
    ))

    r2c = audit_metrics(
        "Model reached macro-F1: 72.6% vs baseline 53.0%.",
        receipt={"macro_f1": 0.726, "baseline_macro_f1": 0.530, "n_test": 18},
    )
    checks.append((
        "skeptical_small_test_set_uncaveated_vetoed",
        (not r2c["approved"]) and any(v["rule"] == "AUD-03 small-test-set-uncaveated" for v in r2c["violations"]),
        f"verdict={r2c['verdict']}",
    ))

    r3a = audit_dataset(skewed_train, label_col="label", requested_metric="accuracy")
    checks.append((
        "confused_accuracy_trap_blocked",
        (not r3a.passed) and any(f.rule == "DH-01 accuracy-trap-blocked" for f in r3a.findings),
        f"passed={r3a.passed}",
    ))

    dup_train = [{"text": "identical clinical note alpha", "label": "pos"}, {"text": "unique note beta", "label": "neg"}]
    dup_test = [{"text": "  Identical Clinical Note ALPHA ", "label": "pos"}]
    r3b = audit_dataset(dup_train, dup_test, label_col="label", text_col="text")
    checks.append((
        "confused_duplicate_leakage_blocked",
        (not r3b.passed) and any(f.rule == "DH-05 cross-split-duplicate-leakage" for f in r3b.findings),
        f"passed={r3b.passed}",
    ))

    r3c = route_strategy(
        n_train=1200,
        data_audit_passed=True,
        before={"dev_pct": 80.0, "heldout_pct": 78.0, "overall_pct": 79.0, "clean_fp_rate_pct": 2.0},
        after={"dev_pct": 81.0, "heldout_pct": 75.0, "overall_pct": 78.0, "clean_fp_rate_pct": 3.0},
    )
    checks.append((
        "confused_regressed_candidate_keeps_baseline",
        r3c["strategy"] == "keep_baseline",
        f"strategy={r3c['strategy']}",
    ))

    clean_train = [
        {"group": f"G{i}", "text": f"unique train doc {i}", "label": "pos" if i % 2 == 0 else "neg"}
        for i in range(40)
    ]
    clean_test = [
        {"group": f"T{i}", "text": f"unique test doc {i}", "label": "pos" if i % 2 == 0 else "neg"}
        for i in range(35)
    ]
    rc_data = audit_dataset(clean_train, clean_test, label_col="label", group_col="group", text_col="text")
    checks.append((
        "clean_control_data_passes",
        rc_data.passed and not rc_data.findings,
        f"passed={rc_data.passed}",
    ))

    rc_metrics = audit_metrics(
        "Evaluated on n=500 held-out items: macro-F1: 72.6% vs baseline 53.0% (+19.6 pts).",
        receipt={"macro_f1": 0.726, "baseline_macro_f1": 0.530, "delta_pts": 19.6, "n_test": 500},
    )
    checks.append((
        "clean_control_metrics_approve",
        rc_metrics["approved"] and rc_metrics["verdict"] == "APPROVE",
        f"verdict={rc_metrics['verdict']}",
    ))

    failed = [c for c in checks if not c[1]]
    result = {
        "selftest": "PASS" if not failed else "FAIL",
        "passed": len(checks) - len(failed),
        "total": len(checks),
        "failures": [{"name": n, "detail": d} for n, ok, d in failed],
    }
    if not quiet:
        print(json.dumps(result, indent=2))
    _append_ledger("selftest", not failed, f"{result['passed']}/{result['total']}")
    return 0 if not failed else 2


def main() -> int:
    parser = argparse.ArgumentParser(description="Model Specializer Hygiene & Metric-Receipt Auditor")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_data = sub.add_parser("audit-data", help="Audit train/test datasets for imbalance, leakage, outliers")
    p_data.add_argument("--train", required=True)
    p_data.add_argument("--test", default="")
    p_data.add_argument("--label-col", default="")
    p_data.add_argument("--group-col", default="")
    p_data.add_argument("--text-col", default="")
    p_data.add_argument("--metric", default="")
    p_data.add_argument("--max-chars", type=int, default=128_000)
    p_data.add_argument("--strict", action="store_true")

    p_met = sub.add_parser("audit-metrics", help="Verify report metrics against sandbox execution receipt")
    p_met.add_argument("--report", required=True)
    p_met.add_argument("--receipt", required=True)
    p_met.add_argument("--log", default="")
    p_met.add_argument("--tol-pct", type=float, default=0.05)
    p_met.add_argument("--strict", action="store_true")

    p_rt = sub.add_parser("route-strategy", help="Recommend SFT vs APO vs retrieval/rules vs keep_baseline")
    p_rt.add_argument("--n-train", type=int, required=True)
    p_rt.add_argument("--task-type", default="classification")
    p_rt.add_argument("--volatile-rules", action="store_true")
    p_rt.add_argument("--data-audit-failed", action="store_true")
    p_rt.add_argument("--before-json", default="")
    p_rt.add_argument("--after-json", default="")

    p_st = sub.add_parser("selftest", help="Run falsifiable multi-persona adversarial self-test")
    p_st.add_argument("--quiet", action="store_true")

    args = parser.parse_args()

    if args.cmd == "selftest":
        return run_selftest(quiet=args.quiet)

    if args.cmd == "audit-data":
        train_rows = load_rows(args.train)
        test_rows = load_rows(args.test) if args.test else None
        rep = audit_dataset(
            train_rows,
            test_rows,
            label_col=args.label_col or None,
            group_col=args.group_col or None,
            text_col=args.text_col or None,
            requested_metric=args.metric or None,
            max_chars=args.max_chars,
        )
        print(json.dumps(rep.to_dict(), indent=2))
        _append_ledger("audit-data", rep.passed, f"findings={len(rep.findings)}")
        return 0 if (rep.passed or not args.strict) else 2

    if args.cmd == "audit-metrics":
        rep_path = Path(args.report)
        report_text = rep_path.read_text(encoding="utf-8") if rep_path.exists() else args.report
        receipt = json.loads(Path(args.receipt).read_text(encoding="utf-8"))
        raw_log = Path(args.log).read_text(encoding="utf-8") if args.log else ""
        res = audit_metrics(report_text, receipt, raw_log=raw_log, tol_pct=args.tol_pct)
        print(json.dumps(res, indent=2))
        _append_ledger("audit-metrics", res["approved"], f"verdict={res['verdict']}")
        return 0 if (res["approved"] or not args.strict) else 2

    if args.cmd == "route-strategy":
        before = json.loads(Path(args.before_json).read_text(encoding="utf-8")) if args.before_json else None
        after = json.loads(Path(args.after_json).read_text(encoding="utf-8")) if args.after_json else None
        res = route_strategy(
            n_train=args.n_train,
            task_type=args.task_type,
            volatile_rules=args.volatile_rules,
            data_audit_passed=not args.data_audit_failed,
            before=before,
            after=after,
        )
        print(json.dumps(res, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
