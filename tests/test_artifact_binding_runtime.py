from __future__ import annotations

import ast
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

import pytest

from ops.scripts.core.artifact_binding_runtime import (
    CONTENT_BINDING_MODE,
    MARKDOWN_CONTENT_BINDING_MODE,
    REVISION_BINDING_MODE,
    binding_file_digest,
    is_sha256_digest,
    sha256_file,
    sha256_file_or,
)
from tests.minimal_vault_runtime import REPO_ROOT

pytestmark = pytest.mark.public


def _content_binding(path: Path) -> tuple[str, str]:
    return binding_file_digest(path, binding_mode=CONTENT_BINDING_MODE)


def test_sha256_digest_validation_requires_lowercase_hex() -> None:
    assert is_sha256_digest("a" * 64)
    assert not is_sha256_digest("A" * 64)
    assert not is_sha256_digest("a" * 63)
    assert not is_sha256_digest("missing")
    assert not is_sha256_digest(True)


def test_file_digest_states_what_an_unreadable_file_gives(tmp_path: Path) -> None:
    readable = tmp_path / "readable.bin"
    readable.write_bytes(b"\x00payload\r\n" * 200_000)
    digest = hashlib.sha256(readable.read_bytes()).hexdigest()

    assert sha256_file(readable) == digest
    assert sha256_file_or(readable, "") == digest
    for unreadable in (tmp_path / "missing.bin", tmp_path):
        with pytest.raises(OSError):
            sha256_file(unreadable)
        assert sha256_file_or(unreadable, "") == ""
        assert sha256_file_or(unreadable, "missing") == "missing"


def _own_file_digests(source: str) -> set[str]:
    """Return the functions that read a file their arguments name and return its hash."""
    found: set[str] = set()
    for function in ast.walk(ast.parse(source)):
        if not isinstance(function, ast.FunctionDef):
            continue
        parameters = {node.arg for node in ast.walk(function.args) if isinstance(node, ast.arg)}
        read: set[str] = set()
        returns_hash = False
        for node in ast.walk(function):
            if isinstance(node, ast.Return):
                returns_hash = returns_hash or ".hexdigest()" in ast.unparse(node)
            elif isinstance(node, ast.Call):
                called = ast.unparse(node.func)
                if called == "open" or called.endswith((".open", ".read_bytes")):
                    opened = node.args[0] if called == "open" else node.func
                    read.update(name.id for name in ast.walk(opened) if isinstance(name, ast.Name))
        if returns_hash and read & parameters:
            found.add(function.name)
    return found


@pytest.mark.parametrize(
    "body",
    [
        "return hashlib.sha256(path.read_bytes()).hexdigest()",
        "return hashlib.sha256((root / path).read_bytes()).hexdigest()",
        "with path.open('rb') as handle:\n        return hashlib.file_digest(handle, 'sha256').hexdigest()",
        "digest = hashlib.sha256()\n    with open(path, 'rb') as handle:\n        digest.update(handle.read())\n"
        "    return digest.hexdigest()",
    ],
)
def test_a_file_digest_is_found_by_what_it_does_and_not_by_its_name(body: str) -> None:
    assert _own_file_digests(f"def _sha256(path):\n    {body}\n") == {"_sha256"}


def test_modules_do_not_define_their_own_file_digest() -> None:
    owners = {
        f"{path.relative_to(REPO_ROOT).as_posix()}: {name}"
        for path in (REPO_ROOT / "ops" / "scripts").rglob("*.py")
        for name in _own_file_digests(path.read_text(encoding="utf-8"))
    }

    assert owners == {
        "ops/scripts/core/artifact_binding_runtime.py: sha256_file",
        # Raises the registry's own error, which names the raw file.
        "ops/scripts/registry/raw_registry_runtime.py: file_sha256",
    }


class ArtifactBindingRuntimeTests(unittest.TestCase):
    def test_top_level_envelope_churn_does_not_change_json_digest(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "report.json"
            path.write_text(
                json.dumps(
                    {
                        "artifact_kind": "sample",
                        "generated_at": "2026-05-01T00:00:00Z",
                        "source_revision": "before-revision",
                        "source_tree_fingerprint": "same-tree",
                        "input_fingerprints": {"source": "same"},
                        "payload": {"source_tree_fingerprint": "stable"},
                    }
                ),
                encoding="utf-8",
            )
            mode, before_digest = _content_binding(path)
            path.write_text(
                json.dumps(
                    {
                        "artifact_kind": "sample",
                        "generated_at": "2026-05-02T00:00:00Z",
                        "source_revision": "after-revision",
                        "source_tree_fingerprint": "same-tree",
                        "input_fingerprints": {"source": "same"},
                        "payload": {"source_tree_fingerprint": "stable"},
                    }
                ),
                encoding="utf-8",
            )

            after_mode, after_digest = _content_binding(path)

            self.assertEqual(mode, "json_content_binding")
            self.assertEqual(after_mode, "json_content_binding")
            self.assertEqual(before_digest, after_digest)

    def test_content_binding_changes_with_source_tree_or_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "report.json"
            path.write_text(
                json.dumps(
                    {
                        "artifact_kind": "sample",
                        "source_revision": "same-revision",
                        "source_tree_fingerprint": "before-tree",
                        "input_fingerprints": {"source": "before"},
                        "payload": {"status": "pass"},
                    }
                ),
                encoding="utf-8",
            )
            _mode, before_digest = binding_file_digest(
                path, binding_mode=CONTENT_BINDING_MODE
            )
            path.write_text(
                json.dumps(
                    {
                        "artifact_kind": "sample",
                        "source_revision": "same-revision",
                        "source_tree_fingerprint": "after-tree",
                        "input_fingerprints": {"source": "after"},
                        "payload": {"status": "pass"},
                    }
                ),
                encoding="utf-8",
            )
            _mode, after_digest = binding_file_digest(
                path, binding_mode=CONTENT_BINDING_MODE
            )

            self.assertNotEqual(before_digest, after_digest)

    def test_revision_binding_changes_when_only_revision_changes(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "report.json"
            path.write_text(
                json.dumps({"source_revision": "before", "payload": "same"}),
                encoding="utf-8",
            )
            _mode, before_digest = binding_file_digest(
                path, binding_mode=REVISION_BINDING_MODE
            )
            path.write_text(
                json.dumps({"source_revision": "after", "payload": "same"}),
                encoding="utf-8",
            )
            _mode, after_digest = binding_file_digest(
                path, binding_mode=REVISION_BINDING_MODE
            )

            self.assertNotEqual(before_digest, after_digest)

    def test_nested_provenance_named_like_envelope_still_changes_json_digest(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "report.json"
            path.write_text(
                json.dumps(
                    {
                        "artifact_kind": "sample",
                        "payload": {"source_tree_fingerprint": "before"},
                    }
                ),
                encoding="utf-8",
            )
            _mode, before_digest = _content_binding(path)
            path.write_text(
                json.dumps(
                    {
                        "artifact_kind": "sample",
                        "payload": {"source_tree_fingerprint": "after"},
                    }
                ),
                encoding="utf-8",
            )

            _after_mode, after_digest = _content_binding(path)

            self.assertNotEqual(before_digest, after_digest)

    def test_list_contained_provenance_named_like_envelope_changes_json_digest(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "report.json"
            path.write_text(
                json.dumps({"items": [{"generated_at": "2026-05-01T00:00:00Z"}]}),
                encoding="utf-8",
            )
            _mode, before_digest = _content_binding(path)
            path.write_text(
                json.dumps({"items": [{"generated_at": "2026-05-02T00:00:00Z"}]}),
                encoding="utf-8",
            )

            _after_mode, after_digest = _content_binding(path)

            self.assertNotEqual(before_digest, after_digest)

    def test_artifact_kind_declared_clock_pointer_does_not_change_digest(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "report.json"
            path.write_text(
                json.dumps(
                    {
                        "artifact_kind": "artifact_freshness_report",
                        "artifact_records": [
                            {
                                "path": "ops/reports/example.json",
                                "generated_at": "2026-05-01T00:00:00Z",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            mode, before_digest = _content_binding(path)
            path.write_text(
                json.dumps(
                    {
                        "artifact_kind": "artifact_freshness_report",
                        "artifact_records": [
                            {
                                "path": "ops/reports/example.json",
                                "generated_at": "2026-05-02T00:00:00Z",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            after_mode, after_digest = _content_binding(path)

            self.assertEqual(mode, "json_content_binding_and_artifact_kind_declared_clock_fields")
            self.assertEqual(after_mode, "json_content_binding_and_artifact_kind_declared_clock_fields")
            self.assertEqual(before_digest, after_digest)

    def test_artifact_kind_declared_pointer_keeps_other_nested_drift_bound(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "report.json"
            path.write_text(
                json.dumps(
                    {
                        "artifact_kind": "artifact_freshness_report",
                        "artifact_records": [
                            {
                                "path": "ops/reports/example.json",
                                "currentness": {"checked_at": "before"},
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            _mode, before_digest = _content_binding(path)
            path.write_text(
                json.dumps(
                    {
                        "artifact_kind": "artifact_freshness_report",
                        "artifact_records": [
                            {
                                "path": "ops/reports/example.json",
                                "currentness": {"checked_at": "after"},
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            _after_mode, after_digest = _content_binding(path)

            self.assertNotEqual(before_digest, after_digest)

    def test_artifact_freshness_record_drift_changes_digest_without_self_reference_exception(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "report.json"
            path.write_text(
                json.dumps(
                    {
                        "artifact_kind": "artifact_freshness_report",
                        "summary": {"stale_artifact_count": 1},
                        "artifact_records": [
                            {
                                "path": "ops/reports/release-closeout-finality-attestation.json",
                                "currentness_status": "stale",
                                "source_tree_fingerprint_status": "stale",
                            },
                            {
                                "path": "ops/reports/non-self.json",
                                "currentness_status": "current",
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )
            _mode, before_digest = _content_binding(path)
            path.write_text(
                json.dumps(
                    {
                        "artifact_kind": "artifact_freshness_report",
                        "summary": {"stale_artifact_count": 0},
                        "artifact_records": [
                            {
                                "path": "ops/reports/release-closeout-finality-attestation.json",
                                "currentness_status": "current",
                                "source_tree_fingerprint_status": "current",
                            },
                            {
                                "path": "ops/reports/non-self.json",
                                "currentness_status": "current",
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )

            _after_mode, after_digest = _content_binding(path)

            self.assertNotEqual(before_digest, after_digest)

    def test_markdown_generated_at_line_churn_does_not_change_digest(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "report.md"
            path.write_text("# Report\n\n- Generated at: 2026-05-01T00:00:00Z\n- Status: pass\n", encoding="utf-8")
            mode, before_digest = _content_binding(path)
            path.write_text("# Report\n\n- Generated at: 2026-05-02T00:00:00Z\n- Status: pass\n", encoding="utf-8")

            after_mode, after_digest = _content_binding(path)

            self.assertEqual(mode, MARKDOWN_CONTENT_BINDING_MODE)
            self.assertEqual(after_mode, MARKDOWN_CONTENT_BINDING_MODE)
            self.assertEqual(before_digest, after_digest)


if __name__ == "__main__":
    unittest.main()
