"""Tests for governance.model_specializer_auditor."""

from governance.model_specializer_auditor import (
    audit_dataset,
    audit_metrics,
    route_strategy,
    run_selftest,
)


def test_selftest_passes() -> None:
    assert run_selftest(quiet=True) == 0


def test_rare_class_and_length_outlier() -> None:
    rows = [{"text": "ok " * 5, "label": "a"} for _ in range(10)]
    rows.append({"text": "x" * 2000, "label": "b"})
    rep = audit_dataset(rows, label_col="label", text_col="text", max_chars=500)
    rules = {f.rule for f in rep.findings}
    assert "DH-02 rare-class-starvation" in rules
    assert "DH-06 context-length-outlier" in rules


def test_route_volatile_rules_prefers_retrieval() -> None:
    res = route_strategy(n_train=5000, volatile_rules=True)
    assert res["strategy"] == "retrieval_or_rules"


def test_route_sft_when_clean_and_large() -> None:
    res = route_strategy(n_train=1500, task_type="classification", volatile_rules=False)
    assert res["strategy"] == "sft_finetune"


def test_route_apo_for_summarization() -> None:
    res = route_strategy(n_train=800, task_type="summarization")
    assert res["strategy"] == "apo_prompt_opt"


def test_raw_log_grounding_supports_unstructured_stdout() -> None:
    res = audit_metrics(
        "Achieved F1: 72.6% vs baseline 53.0% (+19.6 pts).",
        receipt={"baseline_macro_f1": 0.530, "n_test": 120},
        raw_log="eval_done macro_f1=0.726 delta_pts=+19.6",
    )
    assert res["approved"] is True
