from __future__ import annotations

import pytest

from ops.scripts.registry.raw_capture_review_runtime import capture_review_reasons
from ops.scripts.registry.raw_intake_source_quality import extract_clean_lead

TITLE = "Library extends evening opening hours"
SECOND_TITLE = "Orbital telescope surveys distant galaxies"
ARTICLE = (
    "The library will extend evening opening hours on weekdays following a six-week trial. "
    "The council allocated funding for additional staff, while weekend hours remain unchanged."
)
OTHER = (
    "The observatory launched an infrared telescope aboard a satellite to measure distant galaxies. "
    "Researchers expect the instrument to provide calibrated measurements throughout its first mission."
)
SUMMARY = "**AI-generated summary**\n\n" + ARTICLE + "\n\nRead the full article for context.\n"
EMAIL_SIGNUP = '<label for="email">Get library opening hours by email</label><input id="email" type="email">'

ENGLISH_RIGHTS = "Copyright 2024 Example Press. All rights reserved."
EXTENDED_RIGHTS = ENGLISH_RIGHTS + " No material from this publication may be reproduced without prior written permission."
UNDATED_RIGHTS = EXTENDED_RIGHTS.replace(" 2024", "")
SYMBOL_RIGHTS = EXTENDED_RIGHTS.replace("Copyright 2024", "Copyright © 2024")
EMPHASIZED_HOLDER = EXTENDED_RIGHTS.replace("Example Press", "**Example Press**")
EMPHASIZED_RESERVATION = EXTENDED_RIGHTS.replace("All rights reserved.", "*All rights reserved.*")
HTML_BLOCK_NOTICE = f"<div>{EXTENDED_RIGHTS}</div>"
HTML_HOLDER = EXTENDED_RIGHTS.replace("Example Press", "<strong>Example Press</strong>")
KOREAN_RIGHTS = "저작권자 Example Press 무단 전재 및 재배포 금지"
PUBLICATION_NOTICE = (
    "Permission requests concerning any distribution of this publication must be addressed "
    "in writing to its publisher. Each application is considered individually."
)

PHOTO_ALT = "Archive photograph of the old council building and surrounding streets before reconstruction"
REFERENCE_IMAGE = f"![{PHOTO_ALT}][Photo]"
PHOTO_DEFINITION = '[photo]: https://example.com/image.jpg\n  "An archive photograph"'
PHOTO_CREDIT = "Photo credit: Example Archive. Copyright 2024."
PHOTO_AND_LEAD = "*도서관 외관. 무단 전재 및 재배포 금지. /사진=자료실* " + ARTICLE
TRAILING_CREDIT = " /사진=자료실 © Example Archive"
CREDITED_FOOTER = "Copyright 2024 Example Press /사진=자료실"
REPRINT_FOOTER = "무단 전재 및 재배포 금지"
PAREN_CREDIT = "(ⓒ Example Archive 제공)"
COLON_FOOTER = "매일경제: " + REPRINT_FOOTER
QUOTED_NOTICE_ARTICLE = (
    "법원은 지역 신문의 사진 이용을 제한한 조항을 심리했고, 원문 사용을 허가받지 않은 포털 운영자의 책임을 인정했다. "
    "재판부가 인용한 공지의 마지막 문장은 다음과 같다: 재배포를 금지합니다."
)
EXTENDED_REPRINT_FOOTER = REPRINT_FOOTER + ". AI 학습 및 활용 금지."
REPRINT_ARTICLE = (
    "법원은 지역 신문 기사를 무단 전재한 포털 운영자에게 손해배상 책임이 있다고 판결했다. "
    "재판부는 원문을 허가 없이 복제한 행위가 시장 경쟁을 해쳤다고 설명했으며, "
    "운영자는 판결에 불복해 항소할 계획이라고 밝혔다."
)
REPORT_COVER = f"# {TITLE}\n\nPrepared for the council\n\n# Research Report 27\n\n© 2024 Example Council"
REPORT = REPORT_COVER + "\n\n" + ARTICLE + "\n\n# Staffing and Budget Forecasts\n\n" + ARTICLE


@pytest.mark.parametrize(
    ("body", "title", "filename", "expected"),
    [
        ("# " + TITLE, TITLE, "capture.md", ["raw_capture_body_missing"]),
        (TITLE, TITLE, "capture.md", ["raw_capture_body_missing"]),
        ("```\n" + OTHER + "\n```", TITLE, "capture.md", ["raw_capture_body_missing"]),
        (SUMMARY + "\n## Related articles\n\n" + OTHER, TITLE, "capture.md", ["raw_capture_summary_only"]),
        ("**세 줄 요약**\n\n" + ARTICLE, TITLE, "capture.md", ["raw_capture_summary_only"]),
        (SUMMARY + "\n" + ARTICLE, TITLE, "capture.md", []),
        ("# " + TITLE + "\n\n" + ARTICLE, TITLE, "library-2024-03.md", []),
        (ARTICLE, TITLE, "Orbital telescope surveys distant galaxies.md", ["raw_capture_filename_title_mismatch"]),
        (ARTICLE, TITLE, "Library — extends evening opening hours!.md", []),
        (OTHER, TITLE, "capture.md", ["raw_capture_title_body_mismatch"]),
        ("# Orbital telescope surveys distant galaxies\n\n" + ARTICLE, TITLE, "capture.md", ["raw_capture_heading_title_mismatch"]),
        ("입력: 2024-03-05\n\n© Example Archive\n\n" + ARTICLE, TITLE, "capture.md", []),
        (PHOTO_CREDIT + "\n\n" + ARTICLE, TITLE, "capture.md", []),
        (ARTICLE + "\n\n" + PHOTO_AND_LEAD, TITLE, "capture.md", []),
        (PHOTO_CREDIT, TITLE, "capture.md", []),
        (PAREN_CREDIT, TITLE, "capture.md", ["raw_capture_body_missing"]),
        ("The library facade. Copyright 2024. 무단 전재 및 재배포 금지. /사진=자료실\n\n" + ARTICLE,
         TITLE, "capture.md", []),
        ("# " + TITLE + "\n\n저작권자 Example Press 무단전재 및 재배포 금지\n\n" + OTHER,
         TITLE, "capture.md", ["raw_capture_title_body_mismatch"]),
        (SUMMARY + "\n" + PAREN_CREDIT, TITLE, "capture.md", ["raw_capture_summary_only"]),
        (PHOTO_AND_LEAD, TITLE, "capture.md", []),
        ("*The library facade. Copyright © Example Press. 무단 전재 및 재배포 금지. /사진=자료실* " + ARTICLE,
         TITLE, "capture.md", []),
        ("*Photo credit: © Example Archive* " + OTHER, TITLE, "capture.md", ["raw_capture_title_body_mismatch"]),
        ("Warehouses by the harbor (ⓒ Example 제공, 무단 전재 및 재배포 금지)", TITLE, "capture.md", []),
        (f"{ARTICLE}\n\n{PHOTO_CREDIT}\n\nCopyright Example Press\n\n{OTHER}",
         TITLE, "capture.md", []),
        ("**Photo: © Example Archive**" + OTHER, TITLE, "capture.md", ["raw_capture_title_body_mismatch"]),
        ("Research Report 27\n\n© 2024 Example Council\n\n" + ARTICLE, TITLE, "capture.md", []),
        (REPORT_COVER, TITLE, "capture.md", ["raw_capture_body_missing"]),
        (REPORT_COVER + "\n\n" + SUMMARY, TITLE, "capture.md", ["raw_capture_summary_only"]),
        (REPORT, TITLE, "capture.md", []),
        (REPORT + "\n\n# Orbital telescope surveys distant galaxies\n\n" + OTHER,
         TITLE, "capture.md", ["raw_capture_multiple_articles"]),
        (REPORT + "\n\nCopyright Example Press\n\n" + OTHER, TITLE, "capture.md", []),
        ("# Annual Report\n\nBrief update.\n\nCopyright 2024 Example Press\n\n" + OTHER,
         TITLE, "capture.md", ["raw_capture_title_body_mismatch"]),
        (ARTICLE + "\n\nCopyright Example Press\n\n" + OTHER, TITLE, "capture.md", []),
        (ARTICLE + "\n\nCopyright Example Press\n\n## Related articles\n\n" + OTHER, TITLE, "capture.md", []),
        ("# " + TITLE + "\n\n" + ARTICLE + "\n\n# Orbital telescope surveys distant galaxies\n\n" + OTHER, TITLE, "capture.md", ["raw_capture_multiple_articles"]),
        (ARTICLE, "도서관 야간 운영 시간 연장", "capture.md", []),
        ("<!-- " + OTHER + " -->\n\n" + ARTICLE, TITLE, "capture.md", []),
        (f"<div>\n{ARTICLE}\n</div>", TITLE, "capture.md", []),
        ("<span>&lt;library&gt;</span>", "", "capture.md", []),
        ("<p>&lt;library&gt;</p>", "", "capture.md", []),
        ("<div>**AI-generated summary**</div>\n\n" + ARTICLE,
         TITLE, "capture.md", ["raw_capture_summary_only"]),
        (f"<span>`{PAREN_CREDIT}`</span>", "", "capture.md", []),
        (ARTICLE, "Brief", "capture.md", []),
    ],
)
def test_capture_review_signals(body, title, filename, expected):
    assert capture_review_reasons(body=body, title=title, filename=filename) == expected


@pytest.mark.parametrize("notice", [
    EXTENDED_RIGHTS, UNDATED_RIGHTS, EXTENDED_RIGHTS.replace(". ", ".\n"), KOREAN_RIGHTS, HTML_HOLDER,
    EXTENDED_RIGHTS.replace("Press", 'Pr<span title="a > b"\nlang="en">es</span>s'),
    EXTENDED_RIGHTS.replace("All rights", "All<br>rights"),
    EXTENDED_RIGHTS.replace("reserved.", r"reserved\."),
    KOREAN_RIGHTS + ". All rights reserved.",
    KOREAN_RIGHTS + ". All rights reserved. No part may be reproduced without permission.",
    "© Example Press All rights reserved.", "All rights reserved.",
])
def test_standalone_rights_notice_supplies_no_article_evidence(notice):
    assert extract_clean_lead(notice) == ""
    assert capture_review_reasons(body=notice, title=TITLE, filename="raw.md") == ["raw_capture_body_missing"]
    assert extract_clean_lead(f"{notice}\n\n{ARTICLE}") == ARTICLE
    body = f"# {TITLE}\n\n{ARTICLE}\n\n# {SECOND_TITLE}\n\n{notice}"
    assert capture_review_reasons(body=body, title=TITLE, filename="raw.md") == []


@pytest.mark.parametrize("paragraph", [
    f"{ENGLISH_RIGHTS} {ARTICLE}",
    f"{UNDATED_RIGHTS} {ARTICLE}",
    "Copyright Example Press won its appeal. All rights reserved.",
    f"{KOREAN_RIGHTS} {ARTICLE}",
    f"{ARTICLE} {ENGLISH_RIGHTS}",
    f"{EMPHASIZED_HOLDER} The *library* extended its hours.",
    f"{HTML_HOLDER} The <em>library</em> extended its hours.",
    HTML_HOLDER.replace("<", "&lt;"),
    SYMBOL_RIGHTS.replace("©", "&copy;") + " The library extended its hours.",
    SYMBOL_RIGHTS.replace("©", r"\&copy;"),
    SYMBOL_RIGHTS.replace("©", "&amp;copy;"),
    EXTENDED_RIGHTS.replace("Example Press", r"\*\*Example Press\*\*"),
    EXTENDED_RIGHTS.replace("All rights reserved.", "All rights reserved.*"),
    "Copyright law changed today. All rights reserved.",
    "Copyright 2024 marked a turning point. All rights reserved.",
    "Copyright 2024 River Flood Delays Many Train Services. All rights reserved.",
    "© Example Press. Staff won a prize. All rights reserved.",
    f"{KOREAN_RIGHTS}. {ARTICLE} All rights reserved.",
    "© Library archive illustration of a piano part that was reproduced without permission.",
    ENGLISH_RIGHTS + " No material entered the building without permission.",
    ENGLISH_RIGHTS + " No material was removed from the historical archive during the hearings and the court "
    "today released a detailed transcript explaining why the disputed newspaper interview was reproduced "
    "without the author’s permission.",
    "No material entered the building without permission.",
    "저작권자 권리를 다룬 판결이다. 무단 전재 및 재배포 금지",
])
def test_mixed_or_ambiguous_rights_text_keeps_the_paragraph(paragraph):
    assert extract_clean_lead(paragraph) == paragraph
    assert capture_review_reasons(body=paragraph, title="", filename="raw.md") == []


def test_formatted_notice_with_softbreaks_uses_visible_text_for_selection():
    notice = EXTENDED_RIGHTS.replace("Example Press", "__Example\nPress__")
    lead = "The *library* extended its hours."
    body = "광고\n" + notice
    assert capture_review_reasons(body=body, title=TITLE, filename="raw.md") == ["raw_capture_body_missing"]
    assert extract_clean_lead(body + "\n\n" + lead) == lead


@pytest.mark.parametrize(("outside", "expected"), [
    (PUBLICATION_NOTICE, ["raw_capture_summary_only"]),
    ("Permission to reuse material on this site will be granted only with the prior written "
     "consent of the publisher.", ["raw_capture_summary_only"]),
    (TITLE + "\n\n" + ENGLISH_RIGHTS, ["raw_capture_summary_only"]),
    ("Library network.\n\nOpening credits.", ["raw_capture_summary_only"]),
    (f"<footer>{ARTICLE}</footer>", ["raw_capture_summary_only"]),
    (f"[{ARTICLE}](/story)", ["raw_capture_summary_only"]),
    ("The library extended its opening hours.", []),
    (f"{ENGLISH_RIGHTS}\n\n{ARTICLE}", []),
    (f"{ARTICLE} {KOREAN_RIGHTS}", []),
    ("<p>The council allocated funding for the trial.</p>", []),
])
def test_summary_needs_article_prose_outside_the_summary(outside, expected):
    assert capture_review_reasons(body=SUMMARY + "\n" + outside, title=TITLE, filename="raw.md") == expected


def test_publisher_named_in_title_is_not_evidence_of_article_text():
    reasons = capture_review_reasons(
        body=SUMMARY + "\n" + ENGLISH_RIGHTS, title=f"{TITLE} | Example Press", filename="raw.md",
    )
    assert reasons == ["raw_capture_summary_only"]


def test_summary_preserves_title_mismatch_for_corroborated_body():
    body = SUMMARY.replace(ARTICLE, OTHER) + "\n" + OTHER
    assert capture_review_reasons(body=body, title=TITLE, filename="raw.md") == ["raw_capture_title_body_mismatch"]


def test_summary_in_next_story_does_not_requalify_first_story():
    second_summary = SUMMARY.replace(ARTICLE, OTHER)
    body = f"# {TITLE}\n\n{ARTICLE}\n\n# {SECOND_TITLE}\n\n{second_summary}\n{OTHER}"
    assert capture_review_reasons(body=body, title=TITLE, filename="raw.md") == ["raw_capture_multiple_articles"]


@pytest.mark.parametrize(("title", "outside", "expected"), [
    (TITLE, "Evening library hours have changed.", []),
    (TITLE, KOREAN_RIGHTS, ["raw_capture_summary_only"]),
    ("", ARTICLE, []),
    ("", ENGLISH_RIGHTS, ["raw_capture_summary_only"]),
])
def test_summary_without_topic_words(title, outside, expected):
    body = f"AI-generated summary\n\n1.\n\nRead the full article.\n\n{outside}"
    assert capture_review_reasons(body=body, title=title, filename="raw.md") == expected


def test_short_korean_article_and_credit_after_summary():
    body = ("세 줄 요약\n\n도서관 야간 개방을 시범 운영한다.\n\n기사 본문과 함께 읽어 주세요.\n\n"
            "시립 도서관 야간 운영이 확정됐다. /사진=자료실")
    assert capture_review_reasons(body=body, title="시립 도서관 야간 운영", filename="raw.md") == []


@pytest.mark.parametrize("layout", [
    "{credit} {body}", "{body} {credit}", "*{body}* {credit}", "{body} *{credit}*", "*{body} {credit}*",
    "**[{body}](https://example.com/article)** *{credit}*",
])
@pytest.mark.parametrize("body", [ARTICLE, ARTICLE.rstrip(".")])
def test_credit_span_is_independent_of_emphasis(layout, body):
    line = layout.format(body=body, credit=PAREN_CREDIT)
    assert extract_clean_lead(line) == body
    assert capture_review_reasons(body=line, title=TITLE, filename="capture.md") == []


@pytest.mark.parametrize(("line", "lead"), [
    (f"{ARTICLE} {PAREN_CREDIT} {OTHER}", ARTICLE + " " + OTHER),
    (f"{ARTICLE} {PAREN_CREDIT} {OTHER} {PAREN_CREDIT}", ARTICLE + " " + OTHER),
    (f"{ARTICLE} *사진: 자료실* {OTHER}", f"{ARTICLE} *사진: 자료실* {OTHER}"),
    (f"{ARTICLE} /사진=자료실", f"{ARTICLE} /사진=자료실"),
    (f"Photo credit: © Example Archive. {ARTICLE}", f"Photo credit: © Example Archive. {ARTICLE}"),
    (f"![cover](image.jpg){ARTICLE}", ARTICLE),
    ("before![cover](image.jpg)after", "before after"),
    (f"(© 2024 Example Archive) {ARTICLE}", f"(© 2024 Example Archive) {ARTICLE}"),
    (f"{ARTICLE} (ⓒ Example Archive 제공, 무단 전재 금지)", ARTICLE),
    (PHOTO_CREDIT, PHOTO_CREDIT),
    (PAREN_CREDIT, ""),
    ("자료 화면 /사진=자료실에서 받은 뒤 편집부가 내용을 확인했다.", "자료 화면 /사진=자료실에서 받은 뒤 편집부가 내용을 확인했다."),
    (f"![사진: 자료실](image.jpg) {ARTICLE}", ARTICLE),
    (f"`{PAREN_CREDIT}` {ARTICLE}", PAREN_CREDIT + " " + ARTICLE),
])
def test_credit_spans_keep_surrounding_text(line, lead):
    assert extract_clean_lead(line) == lead


@pytest.mark.parametrize(("source", "expected"), [
    (f"**#MeToo** {ARTICLE} {PAREN_CREDIT}", f"#MeToo {ARTICLE}"),
    (f"![photo](cover.png) **#MeToo** {ARTICLE}", f"#MeToo {ARTICLE}"),
    (f"\\# A literal hash {ARTICLE} {PAREN_CREDIT}", f"# A literal hash {ARTICLE}"),
    (f"`[label](address)` {ARTICLE} {PAREN_CREDIT}", f"[label](address) {ARTICLE}"),
    (f"# {ARTICLE} {PAREN_CREDIT}\n\n{OTHER}", OTHER),
    (f"{ARTICLE} {PAREN_CREDIT}\n===\n\n{OTHER}", OTHER),
    (f"{ARTICLE}\n===\n\n{OTHER}", OTHER),
    (f"![photo](cover.png)\n[{ARTICLE}](/news)", ""),
    (f"[{ARTICLE}][story]\n\n[story]: /news", ""),
    (f"`[label](address)` {ARTICLE}", f"[label](address) {ARTICLE}"),
    (f"# [{TITLE}](/news)\n{ARTICLE}", ARTICLE),
    (f"<!-- source note\nends here --> {ARTICLE}", ARTICLE),
    (f"{HTML_BLOCK_NOTICE}<p>{ARTICLE}</p>", ARTICLE),
    (f"<div><p>{EXTENDED_RIGHTS} {ARTICLE}</p></div>", f"{EXTENDED_RIGHTS} {ARTICLE}"),
    ("<p>&lt;!-- &amp;copy; --&gt;</p>", "<!-- &copy; -->"),
    ("<p>&am<span>p;</span> &unknown &copy</p>", "&amp; &unknown ©"),
    (f"A literal `<script>` tag.\n\n{ARTICLE}", ARTICLE),
    ("Literal `<script>x</script>` tag.", "Literal <script>x</script> tag."),
    ("<p title='<script>'>libr<script data-end='</script>'>hidden</script>ary</p>", "library"),
    ("<p>&am<!--hidden-->p;</p>", "&amp;"),
    ('> <div><script type=module\n>\n> defer="</script>">hidden</script>visible</div>', "visible"),
    ("> <div><script>\n>\n> hidden\n> </script\n> >visible</div>", "visible"),
    ("<div title='\n\n<script>'>visible</div>", "visible"),
    ("<div><!unknown><script>hidden</script>visible</div>", "visible"),
    ("Literal `<!--` and `<script>` in code.", "Literal <!-- and <script> in code."),
    ("\u00a0\nLibrary <script>hidden</script>hours", "Library hours"),
    (f"# Heading <script>\n\n```js\n\n</script>\n\n<style>{OTHER}</style>{ARTICLE}", ARTICLE),
    (f"<div><script>\n\n{OTHER}\n\n</script><p>{ARTICLE}</p></div>", ARTICLE),
    *((f"Library <script{attributes}>\n\n{OTHER}\n\n</script>hours", "Library hours") for attributes in (
        ' type="module"\u00a0async', ' type="module"\fasync', " type=module\u3000", ' data-a="b"\u00a0data-c=Library\u00a0\ud55c\uad6d',
        " data-a=b\u00a0data-c='d'", " data-a=\u00a0 async",
    )),
    (f"Title: {TITLE}\nMarkdown Content:\n{ARTICLE}", ARTICLE),
    (f"---\ntitle: Capture\n---\n\nTitle: Article material\n{ARTICLE}", f"Title: Article material {ARTICLE}"),
    (f"{ARTICLE}\nTitle: new weekday schedule", f"{ARTICLE} Title: new weekday schedule"),
    (f'*Archive* <span title="old\nbuilding">library</span> {ARTICLE}',
     f'*Archive* <span title="old building">library</span> {ARTICLE}'),
    (f"{ARTICLE}\n# {TITLE}\n{OTHER}", ARTICLE),
])
def test_lead_uses_original_markdown_structure(source, expected):
    assert extract_clean_lead(source) == expected


def _write_library_source(tmp_path):
    from tests.test_raw_intake_source_quality import write_source

    write_source(tmp_path / "wiki" / "source--quality.md", summary=ARTICLE, key_points=[
        "The library trial measured weekday attendance over six weeks.",
        "The council approved additional staffing for longer opening hours.",
        "Weekend schedules remained outside the scope of the trial.",
        "The announcement did not report long-term operating costs.",
    ])


@pytest.mark.parametrize("suffix", ["md", "html"])
@pytest.mark.parametrize(("markup", "expected"), [
    pytest.param(
        "<p>The library will extend its hours on <time>December 1</time> "
        "to give evening visitors more time to use the reading rooms.</p>",
        "The library will extend its hours on December 1 to give evening visitors more time to use the reading rooms.",
        id="date",
    ),
    pytest.param("<p>" + EXTENDED_RIGHTS.replace("2024", "<time>2024</time>") + "</p>", "", id="notice-year"),
    pytest.param(f"<script><!--{ARTICLE}--></script>", "", id="script-only"),
    pytest.param(f"<div><script>\n\n{ARTICLE}\n\n</script></div>", "", id="multiblock-script"),
    pytest.param(f"The library <style>\n\n{OTHER}\n\n</style>reports that {ARTICLE}", f"The library reports that {ARTICLE}", id="multiblock-style"),
    pytest.param(f"<p>The library <style>{OTHER}</style>announced its decision. {ARTICLE}</p>",
                 f"The library announced its decision. {ARTICLE}", id="inline-style"),
    pytest.param(f"The library <script>{OTHER}</script>reports that {ARTICLE}", f"The library reports that {ARTICLE}", id="inline-script"),
    pytest.param(f"<p>&#91;{ARTICLE}&#93;(/story)</p>", f"[{ARTICLE}](/story)", id="literal-brackets"),
    pytest.param(f"<p>[{ARTICLE}](/story)</p>", "", id="markdown-link"),
    pytest.param(f"<p>![{ARTICLE}][R & D]</p>\n\n[R & D]: /image.jpg", "", id="reference-image-ampersand"),
    pytest.param(f"<p>[{ARTICLE}][R & D]</p>\n\n[R & D]: /story", "", id="reference-link-ampersand"),
    pytest.param(f"<div><style>\n\n{OTHER}\n\n</style\n><p>{ARTICLE}</p></div>", ARTICLE, id="split-close"),
    pytest.param("<p>" + ARTICLE.replace("library", "<code>library</code>") + "</p>", ARTICLE, id="inline-code"),
    pytest.param("<p>" + EXTENDED_RIGHTS.replace("Press", "<ins>Press</ins>") + "</p>", "", id="inline-ins"),
    pytest.param(f"<div><script>const marker = '<!--';</script><p>{ARTICLE}</p><!-- footer --></div>",
                 ARTICLE, id="comment-marker-in-script"),
    pytest.param(f"<div><!--\n\n{ARTICLE}\n\n--></div>", "", id="multiblock-comment"),
    pytest.param(f"<div><!-- advertising\n\n<script>code\n-->\n<p>{ARTICLE}</p></div>", ARTICLE,
                 id="script-spelling-inside-comment"),
    pytest.param(f"<div><script type=module\n\n defer>{ARTICLE}</script></div>", "",
                 id="multiblock-opening-tag"),
    pytest.param(f"<div><style media='screen > print'\n\n >{OTHER}</style><p>{ARTICLE}</p></div>", ARTICLE,
                 id="article-after-multiblock-opener"),
    pytest.param(f"# <script>\n\n{OTHER}\n\n</script>", "", id="script-in-heading"),
    pytest.param(f"# Title <script>\n\n{OTHER}\n\n</script>{ARTICLE}", ARTICLE, id="article-after-heading-script"),
])
def test_html_capture_intake_report(tmp_path, suffix, markup, expected):
    from ops.scripts.registry.raw_intake_source_quality import build_report
    from tests.minimal_vault_runtime import seed_minimal_vault
    from tests.test_raw_intake_source_quality import (
        matrix_entry,
        write_matrix,
    )

    seed_minimal_vault(tmp_path)
    raw_path = f"raw/capture.{suffix}"
    (tmp_path / raw_path).write_text(markup, encoding="utf-8")
    _write_library_source(tmp_path)
    write_matrix(tmp_path / "matrix.json", [matrix_entry(raw_path=raw_path)])
    report = build_report(tmp_path, matrix_path="matrix.json")
    assert extract_clean_lead(markup) == expected
    finding = report["findings"][0]
    assert finding["cleaned_raw_lead"]["char_count"] == len(expected)
    assert ("raw_capture_body_missing" in finding["issues"]) == (not expected and suffix == "md")
    assert report["status"] == ("pass" if expected else "fail")


@pytest.mark.parametrize("item", [
    "- item <script>start\n\n  hidden\n\n  </script> end\n\n",
    "> item <script>start\n>\n> hidden\n>\n> </script> end\n>\n",
])
def test_nested_raw_text_scanning_grows_with_input(item, monkeypatch):
    from markdown_it.rules_block import StateBlock

    # Count real block-parser work; a clock threshold would depend on CI load.
    push = StateBlock.push
    count = 0

    def counted_push(state, *args):
        nonlocal count
        count += 1
        return push(state, *args)

    monkeypatch.setattr(StateBlock, "push", counted_push)
    counts = []
    for size in (16, 64):
        count = 0
        source = item * size + "\n" + ARTICLE
        assert extract_clean_lead(source) == ARTICLE
        assert capture_review_reasons(body=source, title=TITLE, filename="capture.md") == []
        counts.append(count)
    assert 0 < counts[1] <= 5 * counts[0]


@pytest.mark.parametrize(("body", "lead"), [
    (f"{REFERENCE_IMAGE}\n\n{PHOTO_DEFINITION}", ""),
    (f"{REFERENCE_IMAGE}\n\n{ARTICLE}\n\n{PHOTO_DEFINITION}", ARTICLE),
    (f"{PHOTO_DEFINITION}\n\nBefore ![Archive\nphotograph][PHOTO] after", "Before after"),
    (f"{PHOTO_DEFINITION}\n\n![photo][] ![photo] {ARTICLE}", ARTICLE),
    (f"{REFERENCE_IMAGE}\n\n```\n{PHOTO_DEFINITION}\n```", REFERENCE_IMAGE),
])
def test_reference_images_use_document_definitions(body, lead):
    assert extract_clean_lead(body) == lead
    assert capture_review_reasons(body=body, title="", filename="capture.md") == (
        [] if lead else ["raw_capture_body_missing"]
    )


@pytest.mark.parametrize("notice", [CREDITED_FOOTER, COLON_FOOTER, EXTENDED_REPRINT_FOOTER, "> " + REPRINT_FOOTER])
@pytest.mark.parametrize(("following", "mixed"), [
    ("", False), (OTHER, False), (f"- {OTHER}", False),
    (f"## Related articles\n\n# {SECOND_TITLE}\n\n{OTHER}", False),
    (f"# {SECOND_TITLE}", False), (f"# {SECOND_TITLE}\n\n- {OTHER}", False),
    (f"# {SECOND_TITLE}\n\n> {OTHER}", False), (f"# {SECOND_TITLE}\n\n```\n{OTHER}\n```", False),
    (f"# {SECOND_TITLE}\n\n{OTHER}", True),
])
def test_second_story_needs_a_heading_and_article_prose(notice, following, mixed):
    body = f"# {TITLE}\n\n{ARTICLE}\n\n{notice}\n\n{following}"
    assert capture_review_reasons(body=body, title=TITLE, filename="capture.md") == (
        ["raw_capture_multiple_articles"] if mixed else []
    )


@pytest.mark.parametrize(("first", "second", "mixed"), [
    (f"<div>{ARTICLE}</div>", OTHER, True),
    (f'<p>The announcement said <a href="/">{ARTICLE}</a> in full.</p>', OTHER, True),
    (ARTICLE, f'<div><a href="/story">{OTHER}</a></div>', False),
    (ARTICLE, f'<a href="/story">{OTHER}</a>', False),
    (f'<a href="/story">{ARTICLE}</a>', OTHER, False),
    (ARTICLE, f'<strong><a href="/story">{OTHER}</a></strong>', False),
    (ARTICLE, f"**[{OTHER}][story]**\n\n[story]: /story", False),
    (ARTICLE, f'<a href="/story">Read more</a> {OTHER}', True),
    (ARTICLE, f'<a href="/story">\n\n{OTHER}\n\n</a> {OTHER}', True),
    (ARTICLE, f'<q>{OTHER}</q>', False),
    (ARTICLE, "<button>Subscribe now</button>", False),
    (ARTICLE, f"<button>Listen</button> {OTHER}", True),
    (ARTICLE, f"{EMAIL_SIGNUP} {OTHER}", True),
    (ARTICLE, f"<article><p>{OTHER}</p></article>", True),
    (ARTICLE, f"<div><blockquote><p>{OTHER}</p></blockquote></div>", False),
    (f"<ul>\n\n<li><p>{ARTICLE}</p></li>\n\n</ul>", OTHER, False),
    (ARTICLE, f"<div><ol><li>{OTHER}</li></ol><pre><code>{OTHER}</code></pre></div>", False),
    (ARTICLE, f"> <div>{OTHER}</div>", False),
    (f"<div>Intro.<blockquote>{ARTICLE}</blockquote></div>", OTHER, False),
    ("<div>" + "<p>Brief library update.</p>" * 5 + "</div>", OTHER, False),
    (ARTICLE, f"<div><blockquote>Archived quote.</blockquote><p>{OTHER}</p></div>", True),
])
def test_html_prose_at_article_boundaries(first, second, mixed):
    body = f"# {TITLE}\n\n{first}\n\n# {SECOND_TITLE}\n\n{second}"
    assert capture_review_reasons(body=body, title=TITLE, filename="capture.md") == (
        ["raw_capture_multiple_articles"] if mixed else []
    )


@pytest.mark.parametrize("lead", [
    REPRINT_ARTICLE,
    REPRINT_FOOTER + ". AI 학습에 대한 법원의 판단은 달랐다.",
    "기사에 실린 조항의 제목은 " + EXTENDED_REPRINT_FOOTER,
    "The article quotes Example Press " + REPRINT_FOOTER,
    "법원은 무단 전재 및 재배포를 금지합니다.",
    "법원이 재배포를 금지합니다.",
    "공지: 재배포를 금지합니다.",
    "무단 전재한 기사가 여러 매체에 재배포됐다고 법원은 밝혔다.",
    "법원은 재배포 금지 조항이 해당 기사에 적용되는지 판단했다.",
])
def test_reprint_reporting_preserves_the_lead(lead):
    assert extract_clean_lead(lead) == lead
    assert capture_review_reasons(body=lead, title="", filename="capture.md") == []


def test_bracketed_usage_terms_preserve_the_paragraph():
    line = f"자료 사진 [열람 전용. 재배포 금지.] {ARTICLE}"
    assert extract_clean_lead(line) == line


def test_korean_summary_disclaimer_and_related_photo_caption_are_not_article_body():
    body = (
        "송고 2024년03월05일\n\n**세 줄 요약**\n\n"
        "시립 도서관의 야간 운영 시간이 연장된다.\n\n"
        "인공지능이 자동으로 줄인 요약 기술을 사용합니다.\n"
        "전체 내용을 이해하기 위해서는 기사 본문과 함께 읽어야 합니다.\n\n"
        "### 관심기사 예측\n\n- ![사진](photo.jpg)\n\t" + ARTICLE
    )
    assert capture_review_reasons(body=body, title="도서관 야간 운영 시간 연장", filename="snapshot.md") == [
        "raw_capture_summary_only"
    ]


def test_korean_particles_do_not_turn_shared_title_words_into_mismatch():
    title = "도서관 야간 운영 시간 연장"
    body = "도서관은 야간에 운영하는 시간을 연장한다고 밝혔다. " * 8
    assert capture_review_reasons(body=body, title=title, filename="snapshot.md") == []


@pytest.mark.parametrize(
    ("transport", "cookie", "article", "expected"),
    [
        (False, False, EXTENDED_RIGHTS, ["raw_capture_body_missing"]),
        pytest.param(False, False, ARTICLE + "\n\n# Sign up for updates\n\n<button>Subscribe now</button>",
                     [], id="subscription-button-after-article"),
        pytest.param(False, False, f"{ARTICLE}\n\n# Sign up for updates\n\n{EMAIL_SIGNUP}",
                     [], id="email-label-after-article"),
        pytest.param(False, False, f"{SUMMARY}\n<div>{EMAIL_SIGNUP}</div>",
                     ["raw_capture_summary_only"], id="email-label-after-summary"),
        pytest.param(False, False, HTML_BLOCK_NOTICE, ["raw_capture_body_missing"], id="html-block-notice"),
        pytest.param(False, False, f"> {HTML_BLOCK_NOTICE}{HTML_BLOCK_NOTICE}", ["raw_capture_body_missing"],
                     id="quoted-html-notices"),
        pytest.param(True, False, "", ["raw_capture_body_missing"], id="transport-only"),
        pytest.param(True, False, HTML_BLOCK_NOTICE, ["raw_capture_body_missing"], id="transport-and-html-notice"),
        pytest.param(True, False, f"{HTML_BLOCK_NOTICE}<p>{ARTICLE}</p>", [], id="article-after-html-notice"),
        pytest.param(False, False, UNDATED_RIGHTS, ["raw_capture_body_missing"], id="undated-notice"),
        pytest.param(False, False, UNDATED_RIGHTS + " " + ARTICLE, [], id="undated-notice-with-prose"),
        pytest.param(False, False, SYMBOL_RIGHTS, ["raw_capture_body_missing"], id="copyright-symbol"),
        pytest.param(False, False, SYMBOL_RIGHTS.replace("©", "&copy;"),
                     ["raw_capture_body_missing"], id="copyright-entity"),
        pytest.param(False, False, EMPHASIZED_HOLDER, ["raw_capture_body_missing"], id="emphasized-holder"),
        pytest.param(False, False, EMPHASIZED_RESERVATION, ["raw_capture_body_missing"], id="emphasized-reservation"),
        pytest.param(False, False, HTML_HOLDER, ["raw_capture_body_missing"], id="html-holder"),
        pytest.param(False, False, HTML_HOLDER + "\n\n" + ARTICLE, [], id="html-holder-before-article"),
        (False, False, KOREAN_RIGHTS, ["raw_capture_body_missing"]),
        (False, False, EXTENDED_RIGHTS + "\n\n" + ARTICLE, []),
        (False, True, SUMMARY, ["raw_capture_summary_only"]),
        (True, True, SUMMARY, ["raw_capture_summary_only"]),
        (False, False, SUMMARY + "\n" + ENGLISH_RIGHTS, ["raw_capture_summary_only"]),
        (True, True, SUMMARY + "\n" + KOREAN_RIGHTS, ["raw_capture_summary_only"]),
        (False, False, SUMMARY + "\n" + ARTICLE + TRAILING_CREDIT, []),
        (False, True, SUMMARY + f"\n# {TITLE}\n\n" + SUMMARY, ["raw_capture_summary_only"]),
        (True, False, "# Orbital telescope surveys distant galaxies\n\n" + OTHER,
         ["raw_capture_heading_title_mismatch", "raw_capture_title_body_mismatch"]),
        (True, False, ARTICLE, []),
        (False, True, ARTICLE, []),
        (True, False, PHOTO_AND_LEAD, []),
        (False, False, f"**#MeToo** {ARTICLE} {PAREN_CREDIT}", []),
        (False, False, f"![photo](cover.png)\n[{ARTICLE}](/news)", ["raw_capture_body_missing"]),
        (False, False, ARTICLE + TRAILING_CREDIT, []),
        (False, False, f"**{ARTICLE}{TRAILING_CREDIT}**", []),
        (False, False, f"Photo credit: © Example Archive. {ARTICLE}", []),
        (False, False, f"{REFERENCE_IMAGE}\n\n{PHOTO_DEFINITION}", ["raw_capture_body_missing"]),
        (False, False, f"{REFERENCE_IMAGE}\n\n[photo]:\nblob:http://localhost/123", ["raw_capture_body_missing"]),
        (False, False, f"{REFERENCE_IMAGE}\n\n{PHOTO_DEFINITION}\n\n{ARTICLE}", []),
        (False, False, f"![Photo](blob:http://localhost/123) {ARTICLE}", []),
        (False, True, ARTICLE + f" Unique introduction.\n\n# {TITLE}\n\n" + ARTICLE, []),
        (False, False, f"{ARTICLE}\n\n{COLON_FOOTER}\n\n{OTHER}", []),
        (False, False, f"{ARTICLE}\n\n{CREDITED_FOOTER}\n\n- {OTHER}", []),
        (False, False, f"{ARTICLE}\n\n{COLON_FOOTER}\n\n# {SECOND_TITLE}\n\n{OTHER}",
         ["raw_capture_multiple_articles"]),
        (False, False, f"<div>{ARTICLE}</div>\n\n# {SECOND_TITLE}\n\n{OTHER}",
         ["raw_capture_multiple_articles"]),
        (False, False, f"{ARTICLE}\n\n# {SECOND_TITLE}\n\n<div>{OTHER}</div>",
         ["raw_capture_multiple_articles"]),
        (False, False, f"{ARTICLE}\n\n# {SECOND_TITLE}\n\n<div><blockquote>{OTHER}</blockquote></div>", []),
        (False, False, f"<p>{ARTICLE} &copy", []),
        (False, False, f'{ARTICLE}\n\n# {SECOND_TITLE}\n\n<a href="/story">{OTHER}</a>', []),
        (False, False, QUOTED_NOTICE_ARTICLE + " /사진=자료실", []),
        (False, False, f"*{ARTICLE}* {PAREN_CREDIT}", []),
        (False, False, f"{ARTICLE} *{PAREN_CREDIT}*", []),
        (False, False, f"{ARTICLE} /사진=자료실\n\n# {TITLE}\n\n{ARTICLE}", []),
        (False, False, REPRINT_ARTICLE, []),
        (False, False, REPORT, []),
        (False, False, REPORT + "\n\nCopyright Example Press\n\n" + OTHER, []),
    ],
)
def test_capture_reports_agree_before_and_after_normalization(tmp_path, transport, cookie, article, expected):
    from ops.scripts.eval.wiki_lint import lint
    from ops.scripts.registry.raw_intake_source_quality import build_report
    from ops.scripts.registry.raw_markdown_runtime import (
        apply_raw_markdown_normalization,
        raw_markdown_quality_report,
    )
    from tests.minimal_vault_runtime import seed_minimal_vault
    from tests.test_raw_intake_source_quality import (
        matrix_entry,
        write_matrix,
    )

    seed_minimal_vault(tmp_path)
    path = tmp_path / "raw" / "source.md"
    header = (
        f"Title: {TITLE}\nURL Source: https://example.com/story\nMarkdown Content:\n"
        if transport else
        f'---\ntitle: "{TITLE}"\nsource: "https://example.com/story"\n'
        'published: "unknown"\ncreated: "unknown"\n---\n'
    )
    banner = "This website uses cookies\n\nAllow all Customize Allow selection Deny\n\n" if cookie else ""
    text = header + f"# {TITLE}\n\n" + banner + article
    # Empty captures and captures supplying their own heading have no synthetic H1.
    if not article or article.startswith("#"):
        text = header + article
    path.write_text(text, encoding="utf-8")
    _write_library_source(tmp_path)
    write_matrix(tmp_path / "matrix.json", [matrix_entry()])

    for phase in ("original", "normalized"):
        before = path.read_text(encoding="utf-8")
        assert raw_markdown_quality_report(tmp_path, path).capture_review_reasons == expected, phase
        candidates = [item for item in lint(tmp_path)["review_candidates"]
                      if item["type"] == "raw_snapshot_capture_review"]
        assert [item["detail"]["reasons"] for item in candidates] == ([expected] if expected else []), phase
        report = build_report(tmp_path, matrix_path="matrix.json")
        if "raw_capture_body_missing" in expected:
            assert report["findings"][0]["cleaned_raw_lead"]["status"] == "empty", phase
            assert set(report["findings"][0]["issues"]) == {
                "raw_body_empty", "cleaned_raw_lead_below_min_chars", *expected,
            }, phase
            assert report["status"] == "fail", phase
        else:
            assert report["findings"][0]["issues"] == expected, phase
            assert report["status"] == ("attention" if expected else "pass"), phase
        assert path.read_text(encoding="utf-8") == before
        result = apply_raw_markdown_normalization(tmp_path, path)
        assert result.manual_review_reasons == expected, phase
        assert article in result.text
        if phase == "original":
            assert ("cookie_banner" in result.removed_noise_classes) == cookie
            assert result.quality.capture_review_reasons == expected
        else:
            assert not result.changed
            assert path.read_text(encoding="utf-8") == before
