from __future__ import annotations

import ast
import hashlib
import importlib
import inspect
import json
import sys
import tempfile
import unittest
from collections.abc import Callable, Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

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


def _hashing_functions(module: ModuleType) -> Iterator[Callable[..., Any]]:
    """Yield the module's own functions that call hashlib and can be given one file."""
    for node in ast.parse(inspect.getsource(module)).body:
        if isinstance(node, ast.FunctionDef) and any(
            isinstance(name, ast.Name) and name.id == "hashlib" for name in ast.walk(node)
        ):
            function = getattr(module, node.name)
            try:
                inspect.signature(function).bind("file")
            except TypeError:
                continue
            yield function


def _is_a_copy_of_sha256_file(function: Callable[..., Any], directory: Path) -> bool:
    """Tell by running it whether a function gives the hash of any file, as the helper does."""
    for name, content in (("text", b"one\r\ntwo\n"), ("json", b'{"b": 1, "a": 2}'), ("bytes", bytes(range(256)))):
        path = directory / name
        path.write_bytes(content)
        try:
            if function(path) != sha256_file(path):
                return False
        except Exception:  # One that cannot take any file does something else.
            return False
    return True


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _digest_in_pieces(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for piece in iter(lambda: handle.read(65536), b""):
            digest.update(piece)
    return digest.hexdigest()


def _other_algorithm(path: Path) -> str:
    return hashlib.sha512(path.read_bytes()).hexdigest()


def _with_a_tag(path: Path) -> str:
    return hashlib.sha256(b"report\0" + path.read_bytes()).hexdigest()


def _with_a_tag_of_its_own(path: Path) -> str:
    digest = hashlib.sha256(b"report\0")
    digest.update(path.read_bytes())
    return digest.hexdigest()


def _of_the_parsed_json(path: Path) -> str:
    return hashlib.sha256(json.dumps(json.loads(path.read_bytes()), sort_keys=True).encode()).hexdigest()


def _of_text_with_one_kind_of_line_break(path: Path) -> str:
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def test_a_copy_of_the_file_hash_is_found_by_its_result(tmp_path: Path) -> None:
    functions = {function.__name__ for function in _hashing_functions(sys.modules[__name__])}
    copies = {name for name in functions if _is_a_copy_of_sha256_file(globals()[name], tmp_path)}

    assert functions >= {"_other_algorithm", "_with_a_tag", "_with_a_tag_of_its_own", "_of_the_parsed_json"}
    assert copies == {"_sha256", "_digest_in_pieces"}


def test_modules_do_not_define_their_own_file_digest(tmp_path: Path) -> None:
    owners = set()
    for path in sorted((REPO_ROOT / "ops" / "scripts").rglob("*.py")):
        if "hashlib" in path.read_text(encoding="utf-8"):
            name = ".".join(path.relative_to(REPO_ROOT).with_suffix("").parts)
            for function in _hashing_functions(importlib.import_module(name)):
                if _is_a_copy_of_sha256_file(function, tmp_path):
                    owners.add(f"{name}: {function.__name__}")

    assert owners == {
        "ops.scripts.core.artifact_binding_runtime: sha256_file",
        # Raises the registry's own error, which names the raw file.
        "ops.scripts.registry.raw_registry_runtime: file_sha256",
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
