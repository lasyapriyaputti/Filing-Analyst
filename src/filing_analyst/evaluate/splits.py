"""Deterministic hash-based dev/test splits and frozen split manifests.

Implements Section 9.1 of ``Filing_Analyst_Build_Spec.md``:
    ``dev`` if ``int(sha256(external_id), 16) % 10 < 4`` else ``test`` (~40/60).
"""

import argparse
import hashlib
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal, cast

import yaml
from sqlalchemy import select
from sqlalchemy.orm import Session

from filing_analyst.db.models import EvalDataset, EvalQuestion
from filing_analyst.db.session import create_db_engine, create_session_factory, session_scope
from filing_analyst.ingest.financebench import (
    FINANCEBENCH_DATASET_NAME,
    FINANCEBENCH_DATASET_VERSION,
)
from filing_analyst.settings import get_settings

SplitName = Literal["dev", "test"]
SPLIT_RULE = "sha256(external_id) mod 10 < 4 -> dev else test"
DEFAULT_SPLIT_MANIFEST_PATH = Path("eval/splits/financebench_open_v1.json")


def assign_split(external_id: str) -> SplitName:
    """Assign a deterministic ~40/60 dev/test split from ``external_id``."""
    if not external_id:
        raise ValueError("external_id must be a non-empty string")
    digest = hashlib.sha256(external_id.encode("utf-8")).hexdigest()
    return "dev" if int(digest, 16) % 10 < 4 else "test"


def compute_manifest_checksum(manifest: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 hex checksum of a split manifest excluding ``manifest_sha256``."""
    payload = {k: v for k, v in manifest.items() if k != "manifest_sha256"}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_split_manifest(
    dataset_name: str,
    dataset_version: str,
    external_ids: Sequence[str],
    *,
    usable_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Build an order-independent frozen split manifest for a dataset."""
    if not external_ids:
        raise ValueError("external_ids must not be empty")

    seen: set[str] = set()
    duplicates: list[str] = []
    for ext_id in external_ids:
        if ext_id in seen:
            duplicates.append(ext_id)
        seen.add(ext_id)
    if duplicates:
        raise ValueError(f"Duplicate external_id values found: {sorted(set(duplicates))}")

    sorted_ids = sorted(seen)
    assignments: dict[str, SplitName] = {ext_id: assign_split(ext_id) for ext_id in sorted_ids}

    dev_count = sum(1 for s in assignments.values() if s == "dev")
    test_count = len(assignments) - dev_count
    total = len(assignments)

    manifest: dict[str, Any] = {
        "dataset": dataset_name,
        "version": dataset_version,
        "rule": SPLIT_RULE,
        "frozen": True,
        "total_questions": total,
        "dev_count": dev_count,
        "test_count": test_count,
        "dev_ratio": round(dev_count / total, 4),
        "test_ratio": round(test_count / total, 4),
    }

    if usable_ids is not None:
        usable_set = set(usable_ids)
        unknown_usable = usable_set - seen
        if unknown_usable:
            raise ValueError(f"usable_ids not in dataset: {sorted(unknown_usable)}")
        usable_dev = sum(1 for eid in usable_set if assignments[eid] == "dev")
        usable_test = len(usable_set) - usable_dev
        manifest["corpus_v1_usable_summary"] = {
            "total": len(usable_set),
            "dev_count": usable_dev,
            "test_count": usable_test,
        }

    manifest["assignments"] = assignments
    manifest["manifest_sha256"] = compute_manifest_checksum(manifest)
    return manifest


def render_split_manifest(manifest: Mapping[str, Any]) -> str:
    """Serialize split manifest deterministically as formatted JSON."""
    return json.dumps(manifest, indent=2, ensure_ascii=False) + "\n"


def load_split_manifest(path: Path) -> dict[str, Any]:
    """Load a frozen split manifest JSON file from disk."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return cast(dict[str, Any], data)


def verify_split_manifest(
    manifest: Mapping[str, Any],
    *,
    expected_checksum: str | None = None,
) -> None:
    """Verify manifest checksum, counts, and deterministic hash assignments."""
    recorded_sha = str(manifest.get("manifest_sha256") or "")
    computed_sha = compute_manifest_checksum(manifest)
    if recorded_sha != computed_sha:
        raise ValueError(
            f"Split manifest checksum mismatch: recorded={recorded_sha}, computed={computed_sha}"
        )
    if expected_checksum is not None and recorded_sha != expected_checksum:
        raise ValueError(
            f"Split manifest checksum changed: expected={expected_checksum}, got={recorded_sha}"
        )

    assignments = manifest.get("assignments")
    if not isinstance(assignments, Mapping) or not assignments:
        raise ValueError("Split manifest missing non-empty assignments mapping")

    keys = list(assignments.keys())
    if keys != sorted(keys):
        raise ValueError("Split manifest assignments must be sorted by external_id")

    dev_count = 0
    test_count = 0
    for ext_id, split in assignments.items():
        expected_split = assign_split(str(ext_id))
        if split != expected_split:
            raise ValueError(
                f"Split mismatch for {ext_id!r}: recorded={split!r}, expected={expected_split!r}"
            )
        if split == "dev":
            dev_count += 1
        else:
            test_count += 1

    if manifest.get("total_questions") != len(assignments):
        raise ValueError("total_questions does not match assignments count")
    if manifest.get("dev_count") != dev_count or manifest.get("test_count") != test_count:
        raise ValueError("dev_count/test_count do not match assignments")


def sync_splits_to_db(
    session: Session,
    dataset_name: str,
    dataset_version: str,
    manifest: Mapping[str, Any],
) -> int:
    """Update ``eval_questions.split`` in MySQL to match the verified frozen manifest."""
    verify_split_manifest(manifest)
    assignments: Mapping[str, str] = manifest["assignments"]

    ds = session.scalar(
        select(EvalDataset).where(
            EvalDataset.name == dataset_name,
            EvalDataset.version == dataset_version,
        )
    )
    if ds is None:
        raise ValueError(f"Dataset {dataset_name}@{dataset_version} not found in MySQL")

    rows = list(session.scalars(select(EvalQuestion).where(EvalQuestion.dataset_id == ds.id)).all())
    db_ids = {row.external_id for row in rows}
    manifest_ids = set(assignments.keys())
    if db_ids != manifest_ids:
        missing_in_db = sorted(manifest_ids - db_ids)
        extra_in_db = sorted(db_ids - manifest_ids)
        raise ValueError(
            f"Question ID mismatch between DB and split manifest: "
            f"missing_in_db={missing_in_db[:5]}, extra_in_db={extra_in_db[:5]}"
        )

    for row in rows:
        row.split = str(assignments[row.external_id])
    session.flush()
    return len(rows)


def _load_financebench_ids(repo_root: Path) -> tuple[list[str], list[str]]:
    settings = get_settings()
    data_dir = (
        settings.data_dir if settings.data_dir.is_absolute() else repo_root / settings.data_dir
    )
    q_path = data_dir / "external" / "financebench" / "data" / "financebench_open_source.jsonl"
    questions = [
        json.loads(line) for line in q_path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    all_ids = [str(q["financebench_id"]) for q in questions]

    corpus_path = repo_root / "data" / "manifests" / "corpus_v1.yaml"
    usable_ids: list[str] = []
    if corpus_path.exists():
        corpus_data = yaml.safe_load(corpus_path.read_text(encoding="utf-8"))
        selected_docs = {str(d["doc_name"]) for d in corpus_data.get("documents", [])}
        usable_ids = [
            str(q["financebench_id"]) for q in questions if q["doc_name"] in selected_docs
        ]

    return all_ids, usable_ids


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="Verify existing eval/splits/financebench_open_v1.json against regenerated split.",
    )
    parser.add_argument(
        "--no-db",
        action="store_true",
        help="Skip updating eval_questions.split in MySQL.",
    )
    args = parser.parse_args()

    repo_root = Path(__file__).resolve().parents[3]
    out_path = repo_root / DEFAULT_SPLIT_MANIFEST_PATH

    all_ids, usable_ids = _load_financebench_ids(repo_root)
    manifest = build_split_manifest(
        FINANCEBENCH_DATASET_NAME,
        FINANCEBENCH_DATASET_VERSION,
        all_ids,
        usable_ids=usable_ids or None,
    )
    rendered = render_split_manifest(manifest)

    if args.verify_only:
        existing_raw = out_path.read_text(encoding="utf-8")
        if existing_raw != rendered:
            raise ValueError(f"{DEFAULT_SPLIT_MANIFEST_PATH} differs from regenerated split.")
        existing_manifest = load_split_manifest(out_path)
        verify_split_manifest(existing_manifest)
        print(
            f"Verified {DEFAULT_SPLIT_MANIFEST_PATH}: total={manifest['total_questions']}, "
            f"dev={manifest['dev_count']}, test={manifest['test_count']}, "
            f"sha256={manifest['manifest_sha256']}"
        )
    else:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
        print(
            f"Wrote {DEFAULT_SPLIT_MANIFEST_PATH}: total={manifest['total_questions']}, "
            f"dev={manifest['dev_count']}, test={manifest['test_count']}, "
            f"sha256={manifest['manifest_sha256']}"
        )

    if not args.no_db and not args.verify_only:
        engine = create_db_engine()
        try:
            factory = create_session_factory(engine)
            with session_scope(factory) as session:
                updated = sync_splits_to_db(
                    session, FINANCEBENCH_DATASET_NAME, FINANCEBENCH_DATASET_VERSION, manifest
                )
            print(f"Synced eval_questions.split in MySQL for {updated} questions.")
        finally:
            engine.dispose()


if __name__ == "__main__":
    main()
