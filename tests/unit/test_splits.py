"""Unit tests for deterministic hash-based splits and frozen manifest integrity."""

import hashlib
from pathlib import Path

import pytest

from filing_analyst.evaluate.splits import (
    assign_split,
    build_split_manifest,
    compute_manifest_checksum,
    load_split_manifest,
    render_split_manifest,
    verify_split_manifest,
)

FROZEN_FINANCEBENCH_OPEN_V1_SHA256 = (
    "c444ba334128208d301e1afdaf856a6e6670dcfd2f0f08e1807e20b503faabe1"
)


@pytest.mark.unit
def test_assign_split_matches_sha256_mod_10_rule() -> None:
    for idx in range(100):
        ext_id = f"q_{idx:03d}"
        digest = hashlib.sha256(ext_id.encode("utf-8")).hexdigest()
        expected = "dev" if int(digest, 16) % 10 < 4 else "test"
        assert assign_split(ext_id) == expected

    with pytest.raises(ValueError, match="non-empty"):
        assign_split("")


@pytest.mark.unit
def test_build_split_manifest_is_deterministic_and_order_independent() -> None:
    ids = [f"item_{i:03d}" for i in range(50)]
    shuffled = sorted(ids, key=lambda x: hashlib.sha256(x.encode("utf-8")).hexdigest())

    m1 = build_split_manifest("demo", "v1", ids, usable_ids=ids[:20])
    m2 = build_split_manifest(
        "demo", "v1", list(reversed(ids)), usable_ids=list(reversed(ids[:20]))
    )
    m3 = build_split_manifest("demo", "v1", shuffled, usable_ids=ids[:20])

    assert render_split_manifest(m1) == render_split_manifest(m2) == render_split_manifest(m3)
    assert m1["manifest_sha256"] == m2["manifest_sha256"] == m3["manifest_sha256"]
    assert m1["total_questions"] == 50
    assert m1["dev_count"] + m1["test_count"] == 50
    verify_split_manifest(m1)


@pytest.mark.unit
def test_build_split_manifest_rejects_empty_or_duplicate_ids() -> None:
    with pytest.raises(ValueError, match="empty"):
        build_split_manifest("demo", "v1", [])

    with pytest.raises(ValueError, match="Duplicate"):
        build_split_manifest("demo", "v1", ["a", "b", "a"])


@pytest.mark.unit
def test_verify_split_manifest_detects_tampering() -> None:
    manifest = build_split_manifest("demo", "v1", ["q1", "q2", "q3"])
    verify_split_manifest(manifest, expected_checksum=manifest["manifest_sha256"])

    tampered = dict(manifest)
    tampered_assignments = dict(manifest["assignments"])
    tampered_assignments["q1"] = "dev" if tampered_assignments["q1"] == "test" else "test"
    tampered["assignments"] = tampered_assignments
    with pytest.raises(ValueError, match="checksum"):
        verify_split_manifest(tampered)

    rehashed_tampered = dict(tampered)
    rehashed_tampered["manifest_sha256"] = compute_manifest_checksum(rehashed_tampered)
    with pytest.raises(ValueError, match="Split mismatch"):
        verify_split_manifest(rehashed_tampered)


@pytest.mark.unit
def test_frozen_financebench_split_manifest_unchanged() -> None:
    """Fail if the frozen FinanceBench split manifest or its checksum changes."""
    repo_root = Path(__file__).resolve().parents[2]
    manifest_path = repo_root / "eval" / "splits" / "financebench_open_v1.json"
    assert manifest_path.exists(), (
        "Frozen split manifest eval/splits/financebench_open_v1.json missing"
    )

    manifest = load_split_manifest(manifest_path)
    verify_split_manifest(manifest, expected_checksum=FROZEN_FINANCEBENCH_OPEN_V1_SHA256)

    assert manifest["dataset"] == "financebench_open"
    assert manifest["version"] == "v1"
    assert manifest["frozen"] is True
    assert manifest["total_questions"] == 150
    assert manifest["dev_count"] == 62
    assert manifest["test_count"] == 88
    assert manifest["corpus_v1_usable_summary"] == {
        "total": 67,
        "dev_count": 24,
        "test_count": 43,
    }

    fb_jsonl = (
        repo_root / "data" / "external" / "financebench" / "data" / "financebench_open_source.jsonl"
    )
    if fb_jsonl.exists():
        import json

        import yaml

        raw_questions = [
            json.loads(line)
            for line in fb_jsonl.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        raw_ids = [str(q["financebench_id"]) for q in raw_questions]

        usable_ids: list[str] | None = None
        corpus_path = repo_root / "data" / "manifests" / "corpus_v1.yaml"
        if corpus_path.exists():
            corpus = yaml.safe_load(corpus_path.read_text(encoding="utf-8"))
            selected_docs = {str(d["doc_name"]) for d in corpus.get("documents", [])}
            usable_ids = [
                str(q["financebench_id"]) for q in raw_questions if q["doc_name"] in selected_docs
            ]

        regenerated = build_split_manifest(
            "financebench_open",
            "v1",
            raw_ids,
            usable_ids=usable_ids,
        )
        assert regenerated["assignments"] == manifest["assignments"]
        if usable_ids is not None:
            assert render_split_manifest(regenerated) == manifest_path.read_text(encoding="utf-8")
