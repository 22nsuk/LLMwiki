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


def _hashes_only_a_file(function: ast.FunctionDef) -> bool:
    """Tell whether a function hashes the bytes of a file, and nothing else, for its result.

    ``sha256_file`` does that for it. A function that hashes what it made of a
    file, such as its JSON without some keys, or data that is no file, does work
    of its own.
    """
    nodes = list(ast.walk(function))
    parameters = {node.arg for node in nodes if isinstance(node, ast.arg)}
    handles: set[str] = set()

    def names_a_parameter(node: ast.expr) -> bool:
        return any(isinstance(name, ast.Name) and name.id in parameters for name in ast.walk(node))

    def opens_the_file(node: ast.expr) -> bool:
        if not isinstance(node, ast.Call):
            return False
        if isinstance(node.func, ast.Name) and node.func.id == "open":
            return bool(node.args) and names_a_parameter(node.args[0])
        return isinstance(node.func, ast.Attribute) and node.func.attr == "open" and names_a_parameter(node.func.value)

    def is_file_content(node: ast.expr, bytes_of_file: set[str]) -> bool:
        if isinstance(node, ast.Name):
            return node.id in handles | bytes_of_file
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            return False
        source = node.func.value
        return (node.func.attr == "read_bytes" and names_a_parameter(source)) or (
            node.func.attr == "read" and (is_file_content(source, set()) or opens_the_file(source))
        )

    # What each name is given: "with ... as x", "x = ...", "x := ..." and "for x in iter(lambda: ..., b'')".
    given: dict[str, list[ast.expr]] = {}
    for node in nodes:
        if isinstance(node, ast.withitem) and isinstance(node.optional_vars, ast.Name):
            given.setdefault(node.optional_vars.id, []).append(node.context_expr)
        elif isinstance(node, (ast.Assign, ast.NamedExpr)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    given.setdefault(target.id, []).append(node.value)
        elif isinstance(node, ast.For) and isinstance(node.target, ast.Name):
            chunks = node.iter.args[0] if isinstance(node.iter, ast.Call) and node.iter.args else node.iter
            given.setdefault(node.target.id, []).append(chunks.body if isinstance(chunks, ast.Lambda) else chunks)
    handles.update(name for name, values in given.items() if all(opens_the_file(value) for value in values))
    bytes_of_file = {
        name for name, values in given.items() if all(is_file_content(value, set()) for value in values)
    }

    hashed = [
        node.args[0]
        for node in nodes
        if isinstance(node, ast.Call)
        and node.args
        and isinstance(node.func, ast.Attribute)
        and (node.func.attr == "update" or ast.unparse(node.func.value) == "hashlib")
        and not isinstance(node.args[0], ast.Constant)
    ]

    def holds_hash(node: ast.AST, hashes: set[str]) -> bool:
        return any(
            (isinstance(part, ast.Attribute) and part.attr == "hexdigest")
            or (isinstance(part, ast.Name) and part.id in hashes)
            for part in ast.walk(node)
        )

    hashes = {name for name, values in given.items() if any(holds_hash(value, set()) for value in values)}
    returns_hash = any(isinstance(node, ast.Return) and holds_hash(node, hashes) for node in nodes)
    return returns_hash and bool(hashed) and all(is_file_content(value, bytes_of_file) for value in hashed)


def _own_file_digests(source: str) -> set[str]:
    return {
        node.name
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.FunctionDef) and _hashes_only_a_file(node)
    }


@pytest.mark.parametrize(
    "body",
    [
        "return hashlib.sha256(path.read_bytes()).hexdigest()",
        "return hashlib.sha256((root / path).read_bytes()).hexdigest()",
        "return hashlib.sha256(open(path, 'rb').read()).hexdigest()",
        "data = path.read_bytes()\n    return hashlib.sha256(data).hexdigest()",
        "with path.open('rb') as handle:\n        return hashlib.file_digest(handle, 'sha256').hexdigest()",
        "value = hashlib.sha256(path.read_bytes()).hexdigest()\n    return f'sha256:{value}'",
        "return {'path': str(path), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}",
        "digest = hashlib.sha256()\n    digest.update(path.read_bytes())\n    return digest.hexdigest()",
        "digest = hashlib.new('sha256')\n    with open(path, 'rb') as handle:\n"
        "        for chunk in iter(lambda: handle.read(65536), b''):\n            digest.update(chunk)\n"
        "    return digest.hexdigest()",
        "digest = hashlib.sha256()\n    with path.open('rb') as handle:\n"
        "        while chunk := handle.read(65536):\n            digest.update(chunk)\n    return digest.hexdigest()",
    ],
)
def test_a_file_digest_is_found_by_what_it_does_and_not_by_its_name(body: str) -> None:
    assert _own_file_digests(f"def _sha256(path):\n    {body}\n") == {"_sha256"}


@pytest.mark.parametrize(
    "body",
    [
        "payload = json.loads(path.read_bytes())\n    return hashlib.sha256(canonical(payload)).hexdigest()",
        "with path.open('rb') as handle:\n        payload = json.load(handle)\n"
        "    return hashlib.sha256(json.dumps(payload).encode()).hexdigest()",
        "data = path.read_bytes()\n    data = data.replace(b'\\r\\n', b'\\n')\n    return hashlib.sha256(data).hexdigest()",
        "size = len(path.read_bytes())\n    return hashlib.sha256(memory).hexdigest(), size",
        "digest = hashlib.sha256()\n    digest.update(path.name.encode())\n    digest.update(path.read_bytes())\n"
        "    return digest.hexdigest()",
        "return hashlib.sha256(memory).hexdigest()",
    ],
)
def test_a_hash_of_something_made_from_a_file_is_not_a_copy_of_the_helper(body: str) -> None:
    assert _own_file_digests(f"def digest(path, memory):\n    {body}\n") == set()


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
