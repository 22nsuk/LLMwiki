from __future__ import annotations

import json
import tempfile
import unicodedata
import unittest
from pathlib import Path
from unittest import mock

from ops.scripts.core.filesystem_runtime import (
    FilesystemTransactionError,
    create_text_exclusive,
)
from ops.scripts.core.schema_constants_runtime import (
    RAW_INTAKE_PROMOTION_PROFILE_BUNDLE_SCHEMA_PATH,
    RAW_INTAKE_PROMOTION_REPORT_SCHEMA_PATH,
)
from ops.scripts.core.schema_runtime import load_schema, validate_with_schema
from ops.scripts.eval.wiki_page_runtime import section_body
from ops.scripts.registry.raw_intake_promotion import main as promotion_main
from ops.scripts.registry.raw_intake_promotion_runtime import (
    render_family_pages,
    scaffold_profile_bundle,
    validate_profile_bundle,
)
from ops.scripts.registry.raw_intake_promotion_shared_runtime import (
    CONCEPT_ANALYSIS_SCAFFOLD_HEADINGS,
)
from ops.scripts.registry.raw_intake_promotion_validation_runtime import (
    validate_profile_bundle_data,
)
from tests.cli_test_runtime import invoke_cli_main
from tests.test_source_page_substance_runtime import cohort_336_fingerprint_source_text

REPO_ROOT = Path(__file__).resolve().parents[1]

SUBSTANTIVE_SOURCE_TEXT = """---
title: Example district opens a second pump station
---

# Example district opens a second pump station

## Summary
The district commissioned a 12 MW pump station in March 2026. It expects peak canal flow to rise by 15 percent.

## Key points
- 12 MW station commissioned in March 2026
- peak canal flow expected to rise by 15 percent
- two orchards were connected in the first phase
- frost alerts now reach growers through the district channel

## Limitations / caveats
- operator statement only; flow readings were not published
"""


def sample_synthesis_analysis_blocks() -> list[dict[str, str]]:
    return [
        {
            "heading": "Core model",
            "body": "밸브 하나 같은 작은 설비 결함이 넓은 구획의 침수로 이어지는 입구가 된다.",
            "purpose": "core-model",
        },
        {
            "heading": "Common misread",
            "body": "이 묶음은 센서 정확도 주장의 크기를 판정하는 문서가 아니다.",
            "purpose": "common-misread",
        },
        {
            "heading": "Key variables",
            "body": "fault surface, alert signal, verification status, operating priority를 분리한다.",
            "purpose": "key-variables",
        },
        {
            "heading": "Mechanism",
            "body": "설비 결함은 정비 문제이자 구역 간 물 배분 신호가 된다.",
            "purpose": "mechanism",
        },
        {
            "heading": "How the evidence changes the answer",
            "body": "fault surface, district alert signal, accuracy claim을 분리해서 읽는다.",
            "purpose": "evidence-changes-answer",
        },
        {
            "heading": "Evidence ladder",
            "body": "실제 침수 기록은 직접 evidence이고, 센서 정확도 주장은 bridge context다.",
            "purpose": "evidence-ladder",
        },
        {
            "heading": "Concrete examples",
            "body": "독립 검증 전에도 정확도 주장이 운영 계획의 언어로 증폭된다.",
            "purpose": "concrete-examples",
        },
        {
            "heading": "Tensions / counterevidence",
            "body": "밸브 결함과 서리 경보 신호가 같은 운영 route에서 우선순위를 키운다.",
            "purpose": "tensions-counterevidence",
        },
        {
            "heading": "What would change the answer",
            "body": "실제 침수 기록은 강한 evidence이고, 센서 정확도 주장은 bridge context로만 둔다.",
            "purpose": "answer-change-conditions",
        },
        {
            "heading": "Boundary",
            "body": "순수 장비 사양 비교와 판매사 홍보 문구는 이 synthesis의 중심이 아니다.",
            "purpose": "boundary",
        },
    ]


def sample_concept_body_blocks() -> list[dict[str, str]]:
    return [
        {
            "heading": "Core model",
            "body": (
                "밸브·배관 surface가 침수의 입구가 되고, frost alert surface를 "
                "함께 묶으면서 정확도 주장이 운영 판단으로 번지는 경로를 본다."
            ),
        },
        {
            "heading": "Common misread",
            "body": "이 concept는 센서 정확도 주장의 크기를 판정하는 문서가 아니다.",
        },
        {
            "heading": "Key variables",
            "body": "fault surface, alert signal, verification status, operating priority를 분리한다.",
        },
        {
            "heading": "Mechanism",
            "body": "설비 결함은 정비 문제이자 구역 간 물 배분 신호가 된다.",
        },
        {
            "heading": "Evidence ladder",
            "body": "강한 evidence는 확인된 침수 기록이고, 약한 evidence는 센서 정확도 주장이다.",
        },
        {
            "heading": "Concrete examples",
            "body": "valve fault와 district frost alert 조합을 대표 사례로 둔다.",
        },
        {
            "heading": "Boundary",
            "body": "순수 장비 사양 비교와 판매사 홍보는 이 concept의 중심이 아니다.",
        },
    ]


def sample_family() -> dict:
    return {
        "family_slug": "orchard-irrigation-and-frost-alerts",
        "registry_ids": ["W-224", "W-270"],
        "synthesis": {
            "stem": "synthesis--orchard-irrigation-and-frost-alerts-2026-04-22",
            "title": "Orchard Irrigation and Frost Alerts 2026-04-22",
            "created": "2026-04-22",
            "question": "이 묶음의 source들을 나란히 놓으면 어떤 구조가 보이는가?",
            "short_answer": "관개 설비 기록은 실제 결함과 구역 경보 신호를 함께 본다.",
            "source_stems": [
                "source--example-valve-fault-floods-two-orchard-blocks-2026-04-21",
                "source--example-frost-alerts-across-three-valley-districts-2026-04-21",
            ],
            "bridge_source_stems": [
                "source--example-sensor-vendor-accuracy-claims-critique-2026-04-12",
            ],
            "integration_note": (
                "기존 corpus의 sensor critique와 이번 intake fault/alert source를 함께 읽으면 "
                "정확도 주장과 실제 결함 surface를 같은 route에서 분리해 볼 수 있다."
            ),
            "bridge_integration": {
                "kind": "bridge_context_integrated",
            },
            "evidence_map": [
                {
                    "channel": "fault evidence",
                    "sources": [
                        "source--example-valve-fault-floods-two-orchard-blocks-2026-04-21"
                    ],
                    "what_they_show": "밸브 하나 같은 작은 설비 결함이 실제 침수 피해를 만든다.",
                    "caveat": "단일 결함 기록은 구역 전체의 경보 구조를 직접 증명하지 않는다.",
                    "implication": "fault evidence와 alert evidence를 분리해서 읽는다.",
                },
                {
                    "channel": "alert evidence",
                    "sources": [
                        "source--example-frost-alerts-across-three-valley-districts-2026-04-21"
                    ],
                    "what_they_show": "구역 관리자는 서리 경보를 물 배분 신호로 쓴다.",
                    "caveat": "경보 발령 주체와 운영 반응은 별도 evidence가 필요하다.",
                    "implication": "결함을 정비 문제와 물 배분 신호로 동시에 본다.",
                },
                {
                    "channel": "bridge context",
                    "sources": ["source--example-sensor-vendor-accuracy-claims-critique-2026-04-12"],
                    "what_they_show": "센서 정확도 주장은 독립 검증 전에도 운영 계획의 언어로 증폭된다.",
                    "caveat": "claim critique는 결함 증명이 아니라 해석 맥락이다.",
                    "implication": "정확도 주장은 core evidence가 아니라 bridge evidence로 둔다.",
                },
            ],
            "analysis_blocks": sample_synthesis_analysis_blocks(),
            "what_this_synthesis_excludes": [
                "이 문서는 순수 장비 사양 비교만을 직접 다루지 않는다."
            ],
            "tensions_and_contradictions": [
                "작은 설비 결함의 현실과 과장된 완전 자동화 서사는 다른 속도로 움직인다."
            ],
            "implications_for_future_ingest": [
                "후속 source는 fault, alert, accuracy claim을 먼저 분리 태깅한다."
            ],
            "decision_or_takeaway": "관개 route는 결함 기록과 구역 경보를 같이 읽게 만든다.",
            "follow_up_questions": [
                "센서 정확도 주장은 언제 실증 evidence를 앞질러 운영 계획을 움직이는가?"
            ],
            "wiki_placement_note": [
                "Bridge 검토는 source 배치만 설명하고, 본문 분석은 fault/alert/accuracy claim의 관계를 직접 서술한다."
            ],
            "related_pages": ["query--example-intake-absorption-decisions-2026-04-22"],
            "source_trace": [
                "wiki/query--example-intake-absorption-decisions-2026-04-22.md",
                "raw/web-snapshots/demo.md",
            ],
        },
        "concept": {
            "stem": "concept--orchard-irrigation-and-frost-alerts",
            "title": "Orchard Irrigation and Frost Alerts",
            "created": "2026-04-22",
            "summary": "설비 결함과 구역 경보, 센서 정확도 주장을 함께 읽는 개념이다.",
            "why_it_matters_here": "관개 기록은 실제 결함과 구역 운영을 함께 본다.",
            "main_body_blocks": sample_concept_body_blocks(),
            "scope_boundaries": ["이 concept는 결함 기록과 구역 경보가 함께 보일 때 적합하다."],
            "examples_and_non_examples": ["example은 valve fault와 district frost alert 조합이다."],
            "how_to_reuse_this_concept": ["fault, alert, claim 세 층을 분리 표시한다."],
            "route_map_for_future_ingest": ["확인된 결함은 fault layer로, 급수 권한은 allocation layer로 보낸다."],
            "signals_for_future_ingest": ["water allocation, district alert, pump failure를 분리한다."],
            "focus_source_stems": [
                "source--example-valve-fault-floods-two-orchard-blocks-2026-04-21"
            ],
            "bridge_source_stems": [
                "source--example-sensor-vendor-accuracy-claims-critique-2026-04-12",
                "source--example-frost-sensor-and-grower-policy-response-2026-04-17",
            ],
            "continuity_resolution": {
                "status": "integrated_in_main_body",
            },
            "carryover_decision": "sensor accuracy follow-up과 기존 policy-response source를 bridge로 유지한다.",
            "related_pages": ["query--example-intake-absorption-decisions-2026-04-22"],
            "open_questions": ["소규모 설비 결함과 구역 경보는 언제 같은 route로 연결되는가?"],
            "source_trace": [
                "wiki/synthesis--orchard-irrigation-and-frost-alerts-2026-04-22.md",
                "raw/web-snapshots/demo.md",
            ],
        },
    }


def sample_refresh() -> dict:
    return {
        "target_stem": "synthesis--reservoir-levels-and-pump-demand-pressure-2026-04-14",
        "registry_ids": ["W-301", "W-302"],
        "synthesis": {
            "stem": "synthesis--reservoir-levels-and-pump-demand-pressure-2026-04-14",
            "title": "Reservoir Levels and Pump Demand Pressure 2026-04-14",
            "created": "2026-04-14",
            "question": "question",
            "short_answer": "answer",
            "source_stems": [
                "source--example-spring-inflows-raise-reservoir-levels-2026-04-21",
                "source--example-growers-stockpile-water-on-drought-fears-2026-04-21",
            ],
            "bridge_source_stems": [
                "source--example-canal-upgrade-and-reservoir-inflow-stability-2026-04-14",
                "source--example-district-allocation-risk-and-cross-basin-supply-2026-04-14",
            ],
            "integration_note": (
                "기존 corpus의 buffer/supply frame에 이번 intake의 grower stockpiling과 larger spring inflow를 "
                "겹치면, buffer와 pump pressure가 동시에 커질 수 있는 구조가 더 선명해진다."
            ),
            "bridge_integration": {
                "kind": "bridge_context_integrated",
            },
            "evidence_map": [
                {
                    "channel": "new demand-pressure evidence",
                    "sources": ["source--example-growers-stockpile-water-on-drought-fears-2026-04-21"],
                    "what_they_show": "precautionary water demand can push pump pressure.",
                    "caveat": "grower demand alone does not prove supply impairment.",
                    "implication": "pump pressure and supply stress stay separate until flow readings confirm linkage.",
                },
                {
                    "channel": "new buffer evidence",
                    "sources": ["source--example-spring-inflows-raise-reservoir-levels-2026-04-21"],
                    "what_they_show": "larger spring inflow can offset part of the demand pressure.",
                    "caveat": "spring inflow is not automatic pump-station stability.",
                    "implication": "buffer and pressure can rise together.",
                },
                {
                    "channel": "legacy frame",
                    "sources": [
                        "source--example-district-allocation-risk-and-cross-basin-supply-2026-04-14"
                    ],
                    "what_they_show": "supply resilience and pump pressure are separate layers.",
                    "caveat": "legacy context must not override fresh demand evidence.",
                    "implication": "refresh the synthesis as buffered-but-stressed, not solved.",
                },
            ],
            "analysis_blocks": [
                {
                    "heading": "Core model",
                    "body": "기존 source는 공급 여유가 남아 있어도 pump 수요 압력이 커질 수 있음을 보여 준다.",
                    "purpose": "core-model",
                },
                {
                    "heading": "Common misread",
                    "body": "inflow headline만으로 pump demand pressure가 해소됐다고 볼 수 없다.",
                    "purpose": "common-misread",
                },
                {
                    "heading": "Key variables",
                    "body": "pump demand, spring inflow, reservoir buffer, grower storage를 분리한다.",
                    "purpose": "key-variables",
                },
                {
                    "heading": "Mechanism",
                    "body": "새 intake는 precautionary demand가 운영 buffer와 별개로 수위를 밀 수 있음을 보강한다.",
                    "purpose": "mechanism",
                },
                {
                    "heading": "How the evidence changes the answer",
                    "body": "pump demand, spring inflow, reservoir buffer, grower storage를 분리한다.",
                    "purpose": "evidence-changes-answer",
                },
                {
                    "heading": "Evidence ladder",
                    "body": "grower stockpiling은 direct pressure evidence이고 spring inflow는 offsetting flow evidence다.",
                    "purpose": "evidence-ladder",
                },
                {
                    "heading": "Concrete examples",
                    "body": "spring inflow가 커져도 pump station 안정으로 곧장 번역되지 않는다는 점이 반복된다.",
                    "purpose": "concrete-examples",
                },
                {
                    "heading": "Tensions / counterevidence",
                    "body": "예방적 물 수요가 pump 압력을 만들고 spring inflow는 그 압력을 지연시키거나 완화한다.",
                    "purpose": "tensions-counterevidence",
                },
                {
                    "heading": "What would change the answer",
                    "body": "grower stockpiling은 direct pressure evidence이고 spring inflow는 offsetting flow evidence다.",
                    "purpose": "answer-change-conditions",
                },
                {
                    "heading": "Boundary",
                    "body": "이 synthesis는 유역 전체보다 reservoir level과 pump demand pressure에 한정한다.",
                    "purpose": "boundary",
                },
            ],
            "what_this_synthesis_excludes": ["유역 전체가 아니라 reservoir layer를 본다."],
            "tensions_and_contradictions": ["buffer와 pressure가 동시에 강화된다."],
            "implications_for_future_ingest": ["pump, supply, reservoir, operation을 분리 태깅한다."],
            "decision_or_takeaway": "buffered-but-stressed frame이 핵심이다.",
            "follow_up_questions": ["pump pressure가 supply impairment로 번지는 선행지표는 무엇인가?"],
            "wiki_placement_note": [
                "Refresh 판단은 route note에만 남기고, 본문은 buffer와 pressure의 동시 작동 모델로 통합한다."
            ],
            "related_pages": [
                "concept--reservoir-levels-and-pump-demand-pressure",
                "query--example-intake-absorption-decisions-2026-04-22",
            ],
            "source_trace": [
                "raw/web-snapshots/demo.md",
                "wiki/query--example-intake-absorption-decisions-2026-04-22.md",
            ],
        },
    }


def family_with_single_source_stem(stem: str) -> dict:
    family = sample_family()
    family["synthesis"]["source_stems"] = [stem]
    family["synthesis"]["bridge_source_stems"] = []
    family["concept"]["focus_source_stems"] = [stem]
    family["concept"]["bridge_source_stems"] = []
    for row in family["synthesis"]["evidence_map"]:
        row["sources"] = [stem]
    return family


def profile_source_stems(payload: dict) -> list[str]:
    stems: set[str] = set()
    for family in payload.get("families", []):
        for profile, fields in (
            (family["synthesis"], ("source_stems", "bridge_source_stems")),
            (family["concept"], ("focus_source_stems", "bridge_source_stems")),
        ):
            for field in fields:
                stems.update(profile.get(field, []))
    for refresh in payload.get("refreshes", []):
        for field in ("source_stems", "bridge_source_stems"):
            stems.update(refresh["synthesis"].get(field, []))
    return sorted(stems)


def seed_render_vault(vault: Path, payload: dict) -> Path:
    wiki = vault / "wiki"
    wiki.mkdir(parents=True)
    for stem in profile_source_stems(payload):
        (wiki / f"{stem}.md").write_text(SUBSTANTIVE_SOURCE_TEXT, encoding="utf-8")
    manifest = vault / "manifest.json"
    manifest.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return manifest


def vault_file_bytes(vault: Path) -> dict[str, bytes]:
    return {
        path.relative_to(vault).as_posix(): path.read_bytes()
        for path in sorted(vault.rglob("*"))
        if path.is_file()
    }


def write_sample_absorption_matrix(matrix_path: Path) -> None:
    matrix_path.write_text(
        json.dumps(
            {
                "generated_at": "2026-04-22T11:00:00Z",
                "matrix": [
                    {
                        "registry_id": "W-224",
                        "source_page": "wiki/source--demo-a-2026-04-21.md",
                        "proposed_action": "create_new_synthesis_family",
                        "target": "orchard-irrigation-and-frost-alerts",
                        "review_status": "reviewed",
                    },
                    {
                        "registry_id": "W-225",
                        "source_page": "wiki/source--demo-b-2026-04-21.md",
                        "proposed_action": "create_new_synthesis_family",
                        "target": "orchard-irrigation-and-frost-alerts",
                        "review_status": "approved",
                    },
                    {
                        "registry_id": "W-999",
                        "source_page": "wiki/source--demo-pending-2026-04-21.md",
                        "proposed_action": "create_new_synthesis_family",
                        "target": "orchard-irrigation-and-frost-alerts",
                        "review_status": "pending",
                    },
                    {
                        "registry_id": "W-226",
                        "source_page": "wiki/source--new-c-2026-04-21.md",
                        "proposed_action": "refresh_existing_synthesis",
                        "target": "synthesis--old",
                        "review_status": "reviewed",
                    },
                ],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )


class RawIntakePromotionRuntimeTest(unittest.TestCase):
    def test_scaffold_groups_create_and_refresh_entries(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            matrix_path = temp_path / "raw-intake-absorption-matrix-2026-04-22.json"
            (temp_path / "wiki").mkdir()
            (temp_path / "wiki" / "source--example-sensor-vendor-accuracy-claims-critique-2026-04-12.md").write_text(
                """---
title: "Example Sensor Vendor Accuracy Claims Critique"
page_type: "source"
corpus: "wiki"
aliases:
  - "source--example-sensor-vendor-accuracy-claims-critique-2026-04-12"
tags:
  - "corpus/wiki"
  - "type/source"
---

# source--example-sensor-vendor-accuracy-claims-critique-2026-04-12

## Title
Example Sensor Vendor Accuracy Claims Critique

## Summary
Frost sensor accuracy claims need independent validation before orchard use.

## Why it matters
The source is useful bridge context for orchard irrigation and frost alerts analysis.

## Related pages
- [[concept--example-sensor-accuracy-claims-verification]]
""",
                encoding="utf-8",
            )
            (temp_path / "wiki" / "synthesis--old.md").write_text(
                """---
title: "Old Synthesis"
page_type: "synthesis"
corpus: "wiki"
created: "2026-04-10"
aliases:
  - "synthesis--old"
tags:
  - "corpus/wiki"
  - "type/synthesis"
---

# synthesis--old

## Question
old question

## Short answer
old answer

## Evidence considered
- [[source--legacy-a-2026-04-10]]
- [[source--new-c-2026-04-21]]

## Analysis
### Legacy frame
body one

### Fresh signal
body two

### Integrated view
body three

## What this synthesis excludes
not this

## Tensions / contradictions
tension

## Implications for future ingest
future

## Decision / takeaway
takeaway

## Follow-up questions
- none

## Related pages
- [[index]]
- [[concept--old]]

## Source trace
- `raw/fake.pdf`
""",
                encoding="utf-8",
            )
            write_sample_absorption_matrix(matrix_path)

            manifest = scaffold_profile_bundle(matrix_path, vault=temp_path)

            self.assertEqual(manifest["family_count"], 1)
            self.assertEqual(manifest["refresh_count"], 1)
            metadata = {
                item["name"]: item["value"]
                for item in manifest["metadata"]["properties"]
            }
            self.assertEqual(metadata["skipped_unreviewed_entry_count"], "1")
            self.assertEqual(metadata["review_status_counts"], "approved:1,pending:1,reviewed:2")
            self.assertEqual(manifest["$schema"], RAW_INTAKE_PROMOTION_PROFILE_BUNDLE_SCHEMA_PATH)
            schema = load_schema(REPO_ROOT / RAW_INTAKE_PROMOTION_PROFILE_BUNDLE_SCHEMA_PATH)
            self.assertEqual(validate_with_schema(manifest, schema), [])
            family = manifest["families"][0]
            refresh = manifest["refreshes"][0]
            self.assertEqual(family["family_slug"], "orchard-irrigation-and-frost-alerts")
            self.assertEqual(
                family["synthesis"]["source_stems"],
                ["source--demo-a-2026-04-21", "source--demo-b-2026-04-21"],
            )
            self.assertEqual(
                family["bridge_source_candidates"][0]["source_stem"],
                "source--example-sensor-vendor-accuracy-claims-critique-2026-04-12",
            )
            self.assertEqual(
                family["concept"]["bridge_source_stems"],
                ["source--example-sensor-vendor-accuracy-claims-critique-2026-04-12"],
            )
            self.assertEqual(refresh["target_stem"], "synthesis--old")
            self.assertEqual(refresh["synthesis"]["bridge_source_stems"], ["source--legacy-a-2026-04-10"])
            self.assertEqual(refresh["synthesis"]["source_stems"], ["source--new-c-2026-04-21"])
            self.assertEqual(
                [block["heading"] for block in family["synthesis"]["analysis_blocks"]],
                [
                    "Core model",
                    "Common misread",
                    "Key variables",
                    "Mechanism",
                    "How the evidence changes the answer",
                    "Evidence ladder",
                    "Concrete examples",
                    "Tensions / counterevidence",
                    "What would change the answer",
                    "Boundary",
                ],
            )
            self.assertEqual(
                [block["heading"] for block in family["concept"]["main_body_blocks"]],
                list(CONCEPT_ANALYSIS_SCAFFOLD_HEADINGS),
            )

    def test_scaffold_takes_refresh_metadata_from_the_header_alone(self) -> None:
        body = "\n# synthesis--old\n\ntitle: Quoted Title\ncreated: 1999-01-01\n"
        cases = {
            "comment after the value": ("---\ntitle: Old # working title\ncreated: 2026-04-10\n---\n", "Old", "2026-04-10"),
            "fields only in the body": ("---\npage_type: synthesis\n---\n", "Old", ""),
        }
        for name, (header, title, created) in cases.items():
            with self.subTest(case=name), tempfile.TemporaryDirectory() as temp_dir:
                vault = Path(temp_dir)
                (vault / "wiki").mkdir()
                (vault / "wiki" / "synthesis--old.md").write_text(header + body, encoding="utf-8")
                write_sample_absorption_matrix(vault / "matrix.json")

                refresh = scaffold_profile_bundle(vault / "matrix.json", vault=vault)["refreshes"][0]

                self.assertEqual(refresh["synthesis"]["title"], title)
                self.assertEqual(refresh["synthesis"]["created"], created)

    def test_scaffold_refuses_a_refresh_target_whose_header_cannot_be_read(self) -> None:
        header = "---\ntitle: Old\ncreated: 2026-04-10\n---\n"
        for name, damaged in {
            "invalid YAML": header.replace("title: Old", "title: Old: new"),
            "byte order mark": "\ufeff" + header,
        }.items():
            with self.subTest(case=name), tempfile.TemporaryDirectory() as temp_dir:
                vault = Path(temp_dir)
                (vault / "wiki").mkdir()
                (vault / "wiki" / "synthesis--old.md").write_text(damaged, encoding="utf-8")
                write_sample_absorption_matrix(vault / "matrix.json")

                with self.assertRaisesRegex(ValueError, r"wiki/synthesis--old\.md"):
                    scaffold_profile_bundle(vault / "matrix.json", vault=vault)

    def test_validate_manifest_rejects_concept_without_required_scaffold_headings(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            manifest_path = Path(temp_dir) / "manifest.json"
            family = sample_family()
            family["concept"]["main_body_blocks"] = [
                {
                    "heading": f"Ad hoc heading {index}",
                    "body": f"Ad hoc concept body {index}",
                }
                for index in range(len(CONCEPT_ANALYSIS_SCAFFOLD_HEADINGS))
            ]
            manifest_path.write_text(
                json.dumps({"families": [family], "refreshes": []}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

            report = validate_profile_bundle(manifest_path)

            self.assertEqual(report["status"], "fail")
            error_types = {item["type"] for item in report["errors"]}
            self.assertIn("missing_concept_main_body_scaffold_headings", error_types)
            missing = next(
                item["missing_headings"]
                for item in report["errors"]
                if item["type"] == "missing_concept_main_body_scaffold_headings"
            )
            self.assertEqual(missing, list(CONCEPT_ANALYSIS_SCAFFOLD_HEADINGS))

    def test_validate_manifest_rejects_split_continuity_and_followup_split_markers(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            manifest_path = Path(temp_dir) / "manifest.json"
            family = sample_family()
            family["synthesis"]["short_answer"] = "이번 batch 품질 판단 때문에 새 synthesis로 분리한다."
            family["synthesis"]["analysis_blocks"][0]["heading"] = "이 묶음이 새로 더하는 것"
            family["concept"]["continuity_blocks"] = [
                {
                    "heading": "기존 corpus와 이번 intake를 함께 읽으면 연속성이 분명해진다",
                    "body": "split continuity text",
                }
            ]
            refresh = sample_refresh()
            refresh["synthesis"]["analysis_blocks"][0]["heading"] = "2026-04-21 follow-up는 runtime issue"
            refresh["synthesis"]["integration_note"] = ""
            manifest_path.write_text(
                json.dumps({"families": [family], "refreshes": [refresh]}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

            report = validate_profile_bundle(manifest_path)

            self.assertEqual(report["status"], "fail")
            self.assertEqual(report["$schema"], RAW_INTAKE_PROMOTION_REPORT_SCHEMA_PATH)
            schema = load_schema(REPO_ROOT / RAW_INTAKE_PROMOTION_REPORT_SCHEMA_PATH)
            self.assertEqual(validate_with_schema(report, schema), [])
            error_types = {item["type"] for item in report["errors"]}
            self.assertIn("concept_continuity_split_block_present", error_types)
            self.assertIn("missing_synthesis_integration_note", error_types)
            self.assertIn("analysis_template_marker_present", error_types)
            self.assertIn("analysis_follow_up_split_marker_present", error_types)
            self.assertIn("synthesis_route_memo_marker_present", error_types)

    def test_render_family_pages_builds_bridge_links_and_refresh_pages(self) -> None:
        rendered = render_family_pages({"families": [sample_family()], "refreshes": [sample_refresh()]})

        synthesis_text = rendered["wiki/synthesis--orchard-irrigation-and-frost-alerts-2026-04-22.md"]
        concept_text = rendered["wiki/concept--orchard-irrigation-and-frost-alerts.md"]
        refresh_text = rendered["wiki/synthesis--reservoir-levels-and-pump-demand-pressure-2026-04-14.md"]

        self.assertIn("## Analysis", synthesis_text)
        self.assertIn("## Evidence map", synthesis_text)
        self.assertIn("| Channel | Sources | What they show | Caveat | Implication |", synthesis_text)
        self.assertIn("### What would change the answer", synthesis_text)
        self.assertNotIn("\n## What would change the answer\n", synthesis_text)
        self.assertIn("## Wiki placement note", synthesis_text)
        self.assertIn(
            "[[source--example-sensor-vendor-accuracy-claims-critique-2026-04-12]]",
            synthesis_text,
        )
        self.assertIn("기존 corpus의 sensor critique", synthesis_text)
        self.assertNotIn("기존 corpus의 sensor critique", section_body(synthesis_text, "Analysis") or "")

        self.assertIn("## Related pages", concept_text)
        self.assertIn("[[synthesis--orchard-irrigation-and-frost-alerts-2026-04-22]]", concept_text)
        self.assertIn("[[source--example-sensor-vendor-accuracy-claims-critique-2026-04-12]]", concept_text)
        self.assertIn("frost alert surface를 함께 묶으면서", concept_text)
        self.assertNotIn("기존 corpus와 이번 intake를 함께 읽으면 연속성이 분명해진다", concept_text)

        self.assertIn("[[concept--reservoir-levels-and-pump-demand-pressure]]", refresh_text)
        self.assertIn("[[source--example-canal-upgrade-and-reservoir-inflow-stability-2026-04-14]]", refresh_text)
        self.assertNotIn("### 2026-04-21 후속 근거", refresh_text)

    def test_validate_profile_bundle_blocks_cohort_fingerprint_source_substance(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            weak_stem = "source--weak-cohort-2026-05-29"
            wiki = vault / "wiki"
            wiki.mkdir(parents=True)
            (wiki / f"{weak_stem}.md").write_text(
                cohort_336_fingerprint_source_text("Weak cohort source"),
                encoding="utf-8",
            )
            payload = {"families": [family_with_single_source_stem(weak_stem)], "refreshes": []}

            without_vault = validate_profile_bundle_data(payload)
            with_vault = validate_profile_bundle_data(payload, vault=vault)

            self.assertEqual(without_vault["status"], "pass")
            self.assertEqual(with_vault["status"], "fail")
            substance_errors = [
                item
                for item in with_vault["errors"]
                if item["type"] == "source_page_substance_admission_failed"
            ]
            self.assertEqual(len(substance_errors), 1)
            self.assertEqual(substance_errors[0]["source_stem"], weak_stem)
            self.assertIn("boilerplate_key_point_pattern", substance_errors[0]["failures"])

    def test_render_family_pages_blocks_when_source_substance_fails(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            weak_stem = "source--weak-cohort-2026-06-17"
            wiki = vault / "wiki"
            wiki.mkdir(parents=True)
            (wiki / f"{weak_stem}.md").write_text(
                cohort_336_fingerprint_source_text("Another weak cohort source"),
                encoding="utf-8",
            )
            payload = {"families": [family_with_single_source_stem(weak_stem)], "refreshes": []}

            with self.assertRaisesRegex(ValueError, "profile bundle validation failed"):
                render_family_pages(payload, vault=vault)

    def test_validate_rejects_page_stems_with_path_separators(self) -> None:
        for field, stem in (
            ("synthesis", "synthesis--orchard/../../system/system-raw-registry"),
            ("synthesis", "synthesis--orchard\\..\\frost"),
            ("concept", "concept--orchard/frost"),
        ):
            with self.subTest(field=field, stem=stem):
                family = sample_family()
                family[field]["stem"] = stem

                report = validate_profile_bundle_data({"families": [family], "refreshes": []})

                self.assertEqual(report["status"], "fail")
                self.assertIn(
                    {
                        "type": "page_stem_path_separator",
                        "family_slug": family["family_slug"],
                        "stem": stem,
                    },
                    report["errors"],
                )
                schema = load_schema(REPO_ROOT / RAW_INTAKE_PROMOTION_REPORT_SCHEMA_PATH)
                self.assertEqual(validate_with_schema({**report, "manifest": "manifest.json"}, schema), [])

    def test_render_cli_writes_nothing_when_a_stem_leaves_the_wiki_folder(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            family = sample_family()
            family["synthesis"]["stem"] = "synthesis--orchard/../../system/system-raw-registry"
            manifest = seed_render_vault(vault, {"families": [family], "refreshes": []})
            registry = vault / "system" / "system-raw-registry.md"
            registry.parent.mkdir()
            registry.write_text("# registry\n", encoding="utf-8")
            before = vault_file_bytes(vault)

            with self.assertRaisesRegex(ValueError, "page_stem_path_separator"):
                promotion_main(["render", "--manifest", str(manifest), "--vault", str(vault)])

            self.assertEqual(vault_file_bytes(vault), before)

    def test_render_cli_replaces_existing_family_pages_only_when_asked(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            family = sample_family()
            manifest = seed_render_vault(vault, {"families": [family], "refreshes": []})
            concept_path = f"wiki/{family['concept']['stem']}.md"
            synthesis_path = f"wiki/{family['synthesis']['stem']}.md"
            (vault / concept_path).write_text("# hand-edited concept page\n", encoding="utf-8")
            before = vault_file_bytes(vault)
            args = ["render", "--manifest", str(manifest), "--vault", str(vault)]

            with self.assertRaisesRegex(ValueError, "would overwrite existing pages") as ctx:
                promotion_main(args)

            self.assertIn(concept_path, str(ctx.exception))
            self.assertNotIn(synthesis_path, str(ctx.exception))
            # The refusal comes before any write, so the new synthesis page is absent too.
            self.assertEqual(vault_file_bytes(vault), before)

            result = invoke_cli_main(promotion_main, [*args, "--overwrite-existing"])

            self.assertEqual(result.exit_code, 0)
            report = json.loads(result.stdout)
            self.assertEqual(report["status"], "pass")
            self.assertEqual(report["written_files"], sorted([concept_path, synthesis_path]))
            self.assertIn("## Summary", (vault / concept_path).read_text(encoding="utf-8"))
            self.assertTrue((vault / synthesis_path).exists())

    def test_render_cli_lets_a_refresh_replace_only_its_declared_target(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            refresh = sample_refresh()
            manifest = seed_render_vault(vault, {"families": [], "refreshes": [refresh]})
            target_path = vault / "wiki" / f"{refresh['target_stem']}.md"
            target_path.write_text("# earlier synthesis\n", encoding="utf-8")
            args = ["render", "--manifest", str(manifest), "--vault", str(vault)]

            result = invoke_cli_main(promotion_main, args)

            self.assertEqual(result.exit_code, 0)
            self.assertIn("## Analysis", target_path.read_text(encoding="utf-8"))

            # A refresh that renders under another stem is not refreshing its
            # declared target, so an existing page at that stem is protected.
            other_stem = "synthesis--unrelated-existing-page-2026-04-01"
            refresh["synthesis"]["stem"] = other_stem
            manifest.write_text(
                json.dumps({"families": [], "refreshes": [refresh]}, ensure_ascii=False),
                encoding="utf-8",
            )
            other_path = vault / "wiki" / f"{other_stem}.md"
            other_path.write_text("# unrelated page\n", encoding="utf-8")
            before = vault_file_bytes(vault)

            with self.assertRaisesRegex(ValueError, "would overwrite existing pages"):
                promotion_main(args)

            self.assertEqual(vault_file_bytes(vault), before)

    def test_render_cli_checks_the_path_it_writes_when_a_stem_is_decomposed(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            family = sample_family()
            # Render saves under the composed (NFC) name, so the decomposed
            # stem and the existing composed page are one file.
            stem = f"{family['concept']['stem']}-과수원-café"
            family["concept"]["stem"] = unicodedata.normalize("NFD", stem)
            manifest = seed_render_vault(vault, {"families": [family], "refreshes": []})
            saved_path = f"wiki/{unicodedata.normalize('NFC', stem)}.md"
            (vault / saved_path).write_text("# hand-edited concept page\n", encoding="utf-8")
            before = vault_file_bytes(vault)

            # Before this check the raw name was tested, the page was replaced.
            with self.assertRaisesRegex(ValueError, "would overwrite existing pages") as ctx:
                promotion_main(["render", "--manifest", str(manifest), "--vault", str(vault)])

            self.assertIn(saved_path, str(ctx.exception))
            self.assertEqual(vault_file_bytes(vault), before)

    def test_render_cli_rejects_two_pages_that_resolve_to_one_path(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            family = sample_family()
            refresh = sample_refresh()
            stem = "synthesis--orchard-과수원-2026-04-22"
            family["synthesis"]["stem"] = unicodedata.normalize("NFC", stem)
            refresh["synthesis"]["stem"] = unicodedata.normalize("NFD", stem)
            refresh["target_stem"] = refresh["synthesis"]["stem"]
            manifest = seed_render_vault(vault, {"families": [family], "refreshes": [refresh]})
            before = vault_file_bytes(vault)

            # Before this check the refresh replaced the family page written
            # a moment earlier, and the report listed two files.
            with self.assertRaisesRegex(ValueError, "more than one page to the same path") as ctx:
                promotion_main(["render", "--manifest", str(manifest), "--vault", str(vault)])

            self.assertIn(f"wiki/{family['synthesis']['stem']}.md", str(ctx.exception))
            self.assertEqual(vault_file_bytes(vault), before)

    def test_render_cli_rejects_pages_whose_paths_differ_only_in_letter_case(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            family = sample_family()
            refresh = sample_refresh()
            family["synthesis"]["stem"] = "synthesis--Orchard-twin-2026-04-22"
            refresh["synthesis"]["stem"] = "synthesis--orchard-twin-2026-04-22"
            refresh["target_stem"] = refresh["synthesis"]["stem"]
            manifest = seed_render_vault(vault, {"families": [family], "refreshes": [refresh]})
            before = vault_file_bytes(vault)

            # A case-insensitive filesystem keeps both names as one file, so
            # the refresh would replace the family page written a moment
            # earlier. The plan is refused on every filesystem.
            with self.assertRaisesRegex(ValueError, "more than one page to the same path") as ctx:
                promotion_main(["render", "--manifest", str(manifest), "--vault", str(vault)])

            self.assertIn(f"wiki/{family['synthesis']['stem']}.md", str(ctx.exception))
            self.assertIn(f"wiki/{refresh['synthesis']['stem']}.md", str(ctx.exception))
            self.assertIn("letter case", str(ctx.exception))
            self.assertEqual(vault_file_bytes(vault), before)

    def test_render_cli_does_not_replace_a_page_created_after_the_pre_write_check(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            family = sample_family()
            manifest = seed_render_vault(vault, {"families": [family], "refreshes": []})
            synthesis_path = f"wiki/{family['synthesis']['stem']}.md"
            concept_path = f"wiki/{family['concept']['stem']}.md"
            other_render_text = "# concept page from another render\n"
            calls: list[Path] = []

            def create_after_another_render(path: Path, text: str) -> Path:
                calls.append(path)
                if len(calls) == 2:
                    # Another render creates this page after our check passed.
                    path.write_text(other_render_text, encoding="utf-8")
                return create_text_exclusive(path, text)

            with (
                mock.patch(
                    "ops.scripts.registry.raw_intake_promotion_runtime.create_text_exclusive",
                    side_effect=create_after_another_render,
                ),
                self.assertRaisesRegex(ValueError, "appeared after the pre-write check") as ctx,
            ):
                promotion_main(["render", "--manifest", str(manifest), "--vault", str(vault)])

            self.assertEqual([path.name for path in calls], [Path(synthesis_path).name, Path(concept_path).name])
            self.assertIn(concept_path, str(ctx.exception))
            self.assertIn(f"already written: ['{synthesis_path}']", str(ctx.exception))
            self.assertEqual((vault / concept_path).read_text(encoding="utf-8"), other_render_text)
            self.assertIn("## Analysis", (vault / synthesis_path).read_text(encoding="utf-8"))

    def test_render_cli_writes_no_new_page_where_it_cannot_publish_without_replacing(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            family = sample_family()
            manifest = seed_render_vault(vault, {"families": [family], "refreshes": []})
            concept_path = f"wiki/{family['concept']['stem']}.md"
            synthesis_path = f"wiki/{family['synthesis']['stem']}.md"
            before = vault_file_bytes(vault)
            args = ["render", "--manifest", str(manifest), "--vault", str(vault)]

            with mock.patch(
                "ops.scripts.core.filesystem_runtime.os.link",
                side_effect=PermissionError("hard links are not permitted"),
            ):
                with self.assertRaisesRegex(FilesystemTransactionError, "was not written.*hard link failed"):
                    promotion_main(args)

                self.assertEqual(vault_file_bytes(vault), before)

                # Replacing is what the flag states, and a replace needs no hard link.
                result = invoke_cli_main(promotion_main, [*args, "--overwrite-existing"])

            self.assertEqual(result.exit_code, 0)
            self.assertEqual(json.loads(result.stdout)["written_files"], sorted([concept_path, synthesis_path]))


if __name__ == "__main__":
    unittest.main()
