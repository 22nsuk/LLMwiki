from __future__ import annotations

import datetime as dt
import json
import os
import re
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, BinaryIO

from ops.scripts.core.artifact_binding_runtime import sha256_bytes
from ops.scripts.core.policy_runtime import report_path
from ops.scripts.core.yaml_runtime import (
    YamlKeyCollision,
    dump_simple_yaml,
    parse_simple_yaml,
)
from ops.scripts.registry.raw_capture_review_runtime import (
    capture_review_reasons,
    independent_paragraph_rows,
    markdown_row_blocks,
)

RAW_NORMALIZATION_RECOVERY_PATH = Path("ops/operator/raw-normalization-recovery")

FRONTMATTER_END = re.compile(r"^---(?:\n|\Z)", re.MULTILINE)
# What shows nothing on a line: Unicode whitespace other than the line break,
# and the format characters without a glyph (soft hyphen, zero-width and
# direction marks, byte order mark).
_UNSEEN_FORMAT = r"\u00ad\u061c\u180e\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff"
_UNSEEN = rf"(?:[^\S\n]|[{_UNSEEN_FORMAT}])"
_UNSEEN_NOT_INDENTATION = rf"(?:[^\S \t\n]|[{_UNSEEN_FORMAT}])"
# Lines that show nothing may come first: a line holding only a no-break
# space, say, looks blank to a person, and writing a new header above the block
# under it would leave two. Four columns of indentation make the line an
# indented code block, which is body text and not a frontmatter delimiter.
# On the delimiter's own line, characters that do not show may stand before or
# after the "---": the block still reads as frontmatter to a person, and the
# parser cannot read it. The pattern is matched after the file's byte order
# mark is taken off, so the mark cannot pass for such a character in front of
# an indented code block.
FRONTMATTER_LIKE_START_RE = re.compile(
    rf"\A(?:{_UNSEEN}*\n)* {{0,3}}(?:{_UNSEEN_NOT_INDENTATION}{_UNSEEN}*)?---{_UNSEEN}*(?:\n|\Z)"
)
# The numeric formats the date converter reads month-first.
MONTH_FIRST_NUMERIC_DATE_FORMATS = ("%m/%d/%Y", "%m-%d-%Y")
FRONTMATTER_FIELD_ORDER = [
    "title",
    "source",
    "author",
    "published",
    "created",
    "description",
    "tags",
]
REQUIRED_METADATA_FIELDS = ("title", "source", "published", "created")
OPTIONAL_METADATA_FIELDS = ("author", "description", "tags")
TRANSPORT_HEADER_PREFIXES = (
    "Title:",
    "URL Source:",
    "Published Time:",
    "Number of Pages:",
    "Markdown Content:",
)
COOKIE_BANNER_LABELS = {"This website uses cookies", "Consent Selection"}
COOKIE_BANNER_VENDOR_LINK = re.compile(r"\[\]\(https://www\.cookiebot\.com/[^()\s]*\)")
COOKIE_BANNER_ACTIONS = "Allow all Customize Allow selection Deny"
COOKIE_NOISE_MARKERS = (
    "cookiebot.com",
    "This website uses cookies",
    "Consent Selection",
    "[#GPC_",
    "[[#IABV2SETTINGS#]]",
    "[#IABV2_",
    "Cookie declaration last updated",
    "Please state your consent ID and date",
    "Allow all Customize Allow selection Deny",
    "Do not sell or share my personal information",
    "[Cross-domain consent",
    "List of domains your consent applies to:",
)
COOKIE_OPTION_RE = re.compile(
    r"^(?:\*\*(?:Necessary|Preferences|Statistics|Marketing)\*\*|"
    r"(?:Necessary|Preferences|Statistics|Marketing)\s+\d+-\s+\[x\]|"
    r"-\s+\[x\]\s*)$"
)
TITLE_LINE_RE = re.compile(r"^Title:\s*(.+?)\s*$", re.MULTILINE)
URL_SOURCE_LINE_RE = re.compile(r"^URL Source:\s*(https?://\S+)\s*$", re.MULTILINE)
URL_LINE_RE = re.compile(r"^- URL:\s*(https?://\S+)\s*$", re.MULTILINE)
ABSOLUTE_URL_RE = re.compile(r"https?://[^\s)>]+")
H1_RE = re.compile(r"^#\s+(.+?)\s*$", re.MULTILINE)
PUBLISHED_TIME_RE = re.compile(r"^Published Time:\s*(.+?)\s*$", re.MULTILINE)
LAST_UPDATED_RE = re.compile(r"^\*\*Last Updated:\*\*\s*(.+?)(?:\s*\|.*)?\s*$", re.MULTILINE)
CAPTURE_DATE_RE = re.compile(r"^- Capture date:\s*(.+?)\s*$", re.MULTILINE)
URL_DATE_RE = re.compile(r"/(20\d{2})[-_/](\d{2})[-_/](\d{2})(?:[/?#]|$)")
LOCAL_BLOB_URL = r"blob:http://localhost(?::[0-9]+)?/[^()\s]+"
BLOB_LOCALHOST_RE = re.compile(
    rf"^[ \t]*(?:{LOCAL_BLOB_URL}|!\[[^\]\n]*\]\({LOCAL_BLOB_URL}\))[ \t]*$\n?", re.MULTILINE,
)
REPLACEMENT_CHAR = "\ufffd"


@dataclass(frozen=True)
class RawMarkdownDocument:
    path: Path
    text: str
    frontmatter_present: bool
    frontmatter: dict[str, Any]
    body: str


@dataclass(frozen=True)
class RawMarkdownQualityReport:
    path: str
    frontmatter_present: bool
    missing_title: bool
    missing_source: bool
    blank_published: bool
    blank_created: bool
    transport_noise_present: bool
    cookie_noise_present: bool
    blob_noise_present: bool
    replacement_char_present: bool
    capture_review_reasons: list[str]
    manual_review_required: bool
    manual_review_reasons: list[str]


@dataclass(frozen=True)
class RawMarkdownNormalizationResult:
    path: str
    changed: bool
    frontmatter_present_before: bool
    pre_sha256: str
    post_sha256: str
    metadata: dict[str, Any]
    removed_noise_classes: list[str]
    manual_review_required: bool
    manual_review_reasons: list[str]
    quality: RawMarkdownQualityReport
    text: str
    source_identity: tuple[int, int]
    recovery_root: Path

    def write_if_changed(self, path: Path) -> None:
        write_raw_markdown_updates([(path, self)])


def _source_stamp(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _read_source_snapshot(handle: BinaryIO, path: Path) -> tuple[bytes, tuple[int, int]]:
    before = os.fstat(handle.fileno())
    if not stat.S_ISREG(before.st_mode):
        raise ValueError(f"normalization source is not a regular file: {path.name}")
    handle.seek(0)
    source = handle.read()
    after = os.fstat(handle.fileno())
    named = path.stat()
    if (
        _source_stamp(before) != _source_stamp(after)
        or (after.st_dev, after.st_ino) != (named.st_dev, named.st_ino)
        or len(source) != after.st_size
    ):
        raise ValueError(f"source changed since normalization: {path.name}")
    return source, (after.st_dev, after.st_ino)


def _verified_source_bytes(
    handle: BinaryIO, path: Path, result: RawMarkdownNormalizationResult, expected_hash: str,
) -> bytes:
    source, identity = _read_source_snapshot(handle, path)
    if identity != result.source_identity or sha256_bytes(source) != expected_hash:
        raise ValueError(f"source changed since normalization: {result.path}")
    return source


def _sync_directory(path: Path) -> None:
    # Windows does not offer a portable directory fsync through os.open.
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _write_source_bytes(handle: BinaryIO, content: bytes) -> None:
    handle.seek(0)
    if handle.write(content) != len(content):
        raise OSError("short raw normalization write")
    handle.truncate()
    os.fsync(handle.fileno())


@dataclass
class _PreparedRawWrite:
    path: Path
    result: RawMarkdownNormalizationResult
    backup: Path
    write_started: bool = False
    retain_backup: bool = False


def raw_normalization_recovery_root(vault: Path) -> Path:
    # The operator subtree is excluded from raw inventory, public exports and
    # generated-artifact retention cleanup. Do not redirect private backups.
    root = vault.resolve() / RAW_NORMALIZATION_RECOVERY_PATH
    if root.resolve() != root:
        raise ValueError("raw normalization recovery path must not traverse a symlink")
    return root


def require_raw_recovery_clear(root: Path) -> None:
    if root.exists() or root.is_symlink():
        raise FileExistsError(f"raw normalization recovery directory already exists: {root}")


def _prepare_raw_write(path: Path, result: RawMarkdownNormalizationResult) -> _PreparedRawWrite:
    # Opening read/write without truncation also checks source write access.
    with path.open("r+b", buffering=0) as handle:
        original = _verified_source_bytes(handle, path, result, result.pre_sha256)
    device, inode = result.source_identity
    directory = result.recovery_root / f"{device:x}-{inode:x}"
    directory.mkdir(mode=0o700)
    pending, backup = directory / "original.pending", directory / "original.bak"
    metadata = directory / "source.json"
    try:
        recovery_info = json.dumps({
            "version": 1,
            "source": str(path.resolve(strict=True)),
            "device": device,
            "inode": inode,
            "pre_sha256": result.pre_sha256,
            "post_sha256": result.post_sha256,
        }, indent=2).encode("utf-8")
        for destination, content in ((metadata, recovery_info), (pending, original)):
            with destination.open("xb", buffering=0) as handle:
                if handle.write(content) != len(content):
                    raise OSError("short raw normalization backup write")
                os.fsync(handle.fileno())
        pending.rename(backup)
        _sync_directory(directory)
        _sync_directory(directory.parent)
    except (OSError, ValueError, KeyboardInterrupt):
        pending.unlink(missing_ok=True)
        backup.unlink(missing_ok=True)
        metadata.unlink(missing_ok=True)
        directory.rmdir()
        raise
    return _PreparedRawWrite(path, result, backup)


def _backup_bytes(update: _PreparedRawWrite) -> bytes:
    original = update.backup.read_bytes()
    if sha256_bytes(original) != update.result.pre_sha256:
        update.retain_backup = True
        raise OSError(f"raw normalization backup changed: {update.backup}")
    return original


def _apply_raw_write(update: _PreparedRawWrite) -> None:
    path, result = update.path, update.result
    content = result.text.encode("utf-8")
    with path.open("r+b", buffering=0) as handle:
        _verified_source_bytes(handle, path, result, result.pre_sha256)
        original = _backup_bytes(update)
        # Record possible mutation before entering the write. An interrupt
        # between the write and its verification must not discard recovery.
        update.write_started = True
        try:
            _write_source_bytes(handle, content)
        except (OSError, ValueError, KeyboardInterrupt) as exc:
            # The current source may already be partially overwritten. Restore
            # through the same open inode rather than resolving the path again.
            try:
                _write_source_bytes(handle, original)
                _verified_source_bytes(handle, path, result, result.pre_sha256)
            except (OSError, ValueError, KeyboardInterrupt) as restore_exc:
                update.retain_backup = True
                raise OSError(
                    f"raw normalization write failed: {exc}; restore failed: {restore_exc}; "
                    f"recovery backup retained: {update.backup}"
                ) from exc
            update.write_started = False
            raise
        _verified_source_bytes(handle, path, result, result.post_sha256)


def _restore_raw_write(update: _PreparedRawWrite) -> None:
    original = _backup_bytes(update)
    with update.path.open("r+b", buffering=0) as handle:
        # Never roll back a completed write over a subsequently changed source.
        _verified_source_bytes(handle, update.path, update.result, update.result.post_sha256)
        _write_source_bytes(handle, original)
        _verified_source_bytes(handle, update.path, update.result, update.result.pre_sha256)


def _cleanup_raw_backups(prepared: Sequence[_PreparedRawWrite]) -> list[str]:
    errors = []
    for update in prepared:
        if not update.retain_backup:
            try:
                update.backup.unlink()
                (update.backup.parent / "source.json").unlink()
                update.backup.parent.rmdir()
            except OSError as exc:
                errors.append(f"{update.backup}: {exc}")
    return errors


def write_raw_markdown_updates(updates: Sequence[tuple[Path, RawMarkdownNormalizationResult]]) -> None:
    """Recoverable same-inode writes; callers must exclude concurrent editors."""
    if not updates:
        return
    root = updates[0][1].recovery_root
    if root.resolve() != root:
        raise ValueError("raw normalization recovery path must not traverse a symlink")
    if any(result.recovery_root != root for _, result in updates):
        raise ValueError("raw normalization write batch must belong to one vault")
    require_raw_recovery_clear(root)
    if not any(result.changed for _, result in updates):
        return
    # Exclusive creation protects unresolved recovery data and excludes another
    # normalizer using this vault. External editors still require coordination.
    root.mkdir(mode=0o700, parents=True)
    prepared: list[_PreparedRawWrite] = []
    try:
        # The operator directory may have just been created with its parents.
        for parent in (root.parent, root.parent.parent, root.parent.parent.parent):
            _sync_directory(parent)
        for path, result in updates:
            if result.changed:
                prepared.append(_prepare_raw_write(path, result))
        for update in prepared:
            _apply_raw_write(update)
    except (OSError, ValueError, KeyboardInterrupt) as exc:
        errors = []
        for update in reversed(prepared):
            if update.write_started and not update.retain_backup:
                try:
                    _restore_raw_write(update)
                except (OSError, ValueError, KeyboardInterrupt) as restore_exc:
                    update.retain_backup = True
                    errors.append(f"{restore_exc}; recovery backup retained: {update.backup}")
        errors.extend(_cleanup_raw_backups(prepared))
        if not any(update.retain_backup for update in prepared):
            try:
                root.rmdir()
            except OSError as cleanup_exc:
                errors.append(f"{root}: {cleanup_exc}")
        if errors:
            raise OSError(f"raw normalization failed: {exc}; rollback/cleanup issues: {'; '.join(errors)}") from exc
        raise
    errors = _cleanup_raw_backups(prepared)
    try:
        root.rmdir()
    except OSError as cleanup_exc:
        errors.append(f"{root}: {cleanup_exc}")
    if errors:
        raise OSError(f"raw normalization sources committed; backup cleanup failed: {'; '.join(errors)}")


def _normalized_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def split_frontmatter(text: str, *, preserve_invalid_header: bool = True, for_rewrite: bool = False) -> tuple[bool, dict[str, Any], str]:
    normalized = _normalized_newlines(text)
    if not normalized.startswith("---\n"):
        return False, {}, normalized

    closing = FRONTMATTER_END.search(normalized, 4)
    if closing is None:
        return False, {}, normalized

    frontmatter_text = normalized[4:closing.start()]
    body = normalized[closing.end():]
    try:
        frontmatter = parse_simple_yaml(frontmatter_text, for_rewrite=for_rewrite)
    except YamlKeyCollision:
        raise
    except Exception:  # broad-exception: tolerant_parse_boundary
        # Writers retain malformed metadata verbatim. Body analysis can still
        # use the delimited body independently of the YAML values.
        return False, {}, normalized if preserve_invalid_header else body
    return True, frontmatter, body


def load_raw_markdown_document(path: Path, *, for_rewrite: bool = False) -> RawMarkdownDocument:
    return _parse_document(path, path.read_text(encoding="utf-8"), for_rewrite=for_rewrite)


def _parse_document(path: Path, text: str, *, for_rewrite: bool) -> RawMarkdownDocument:
    frontmatter_present, frontmatter, body = split_frontmatter(text, for_rewrite=for_rewrite)
    return RawMarkdownDocument(
        path=path,
        text=text,
        frontmatter_present=frontmatter_present,
        frontmatter=frontmatter,
        body=body,
    )


def iter_raw_markdown_paths(base_path: Path) -> list[Path]:
    if base_path.is_file():
        return [base_path] if base_path.suffix.lower() == ".md" else []
    if not base_path.exists():
        return []
    return sorted(path for path in base_path.rglob("*.md") if path.is_file())


def _string_value(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _list_value(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        result: list[str] = []
        for item in value:
            text = _string_value(item)
            if text is not None:
                result.append(text)
        return result
    text = _string_value(value)
    return [text] if text is not None else []


def _humanize_filename(path: Path) -> str | None:
    stem = path.stem.replace("_", " ").replace("-", " ")
    stem = re.sub(r"\s+", " ", stem).strip()
    return stem or None


def _normalized_date_text(text: str) -> str:
    return text.replace("\u00a0", " ").strip()


def _parse_date_to_iso(value: str | None) -> str | None:
    text = _string_value(value)
    if text is None:
        return None
    if text.lower() == "unknown":
        return "unknown"

    normalized = _normalized_date_text(text)
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", *MONTH_FIRST_NUMERIC_DATE_FORMATS, "%B %d, %Y", "%b %d, %Y"):
        try:
            return dt.datetime.strptime(normalized, fmt).date().isoformat()
        except ValueError:
            continue

    try:
        return parsedate_to_datetime(normalized).date().isoformat()
    except (TypeError, ValueError, IndexError, OverflowError):
        return None


def _extract_title(document: RawMarkdownDocument) -> str | None:
    frontmatter_title = _string_value(document.frontmatter.get("title"))
    if frontmatter_title is not None:
        return frontmatter_title

    match = TITLE_LINE_RE.search(document.body)
    if match:
        value = _string_value(match.group(1))
        if value is not None:
            return value

    match = H1_RE.search(document.body)
    if match:
        value = _string_value(match.group(1))
        if value is not None:
            return value

    return _humanize_filename(document.path)


def _extract_source(document: RawMarkdownDocument) -> str | None:
    frontmatter_source = _string_value(document.frontmatter.get("source"))
    if frontmatter_source is not None:
        return frontmatter_source

    match = URL_SOURCE_LINE_RE.search(document.body)
    if match:
        value = _string_value(match.group(1))
        if value is not None:
            return value

    match = URL_LINE_RE.search(document.body)
    if match:
        value = _string_value(match.group(1))
        if value is not None:
            return value

    match = ABSOLUTE_URL_RE.search(document.body)
    if match:
        value = _string_value(match.group(0))
        if value is not None:
            return value

    return None


def _is_ambiguous_numeric_date(value: Any) -> bool:
    """Whether the converter would read the value month-first while day-first gives another date.

    The test uses the converter's own formats, so it covers every spelling the
    converter accepts, such as a space before a one-digit day.
    """
    text = _string_value(value)
    if text is None:
        return False
    normalized = _normalized_date_text(text)
    for fmt in MONTH_FIRST_NUMERIC_DATE_FORMATS:
        try:
            parsed = dt.datetime.strptime(normalized, fmt)
        except ValueError:
            continue
        return parsed.day <= 12 and parsed.day != parsed.month
    return False


def _existing_date(value: Any) -> dt.date | str | None:
    if isinstance(value, dt.date):
        return value
    if _is_ambiguous_numeric_date(value):
        # Rewriting it as ISO would record one of the two readings as fact. The
        # trimmed text only decides the question; the recorded value is kept.
        return str(value)
    text = _string_value(value)
    return _parse_date_to_iso(text) or text


def _extract_published(document: RawMarkdownDocument) -> dt.date | str:
    existing = _existing_date(document.frontmatter.get("published"))
    if existing is not None:
        return existing

    match = PUBLISHED_TIME_RE.search(document.body)
    if match:
        value = _parse_date_to_iso(match.group(1))
        if value is not None:
            return value

    match = LAST_UPDATED_RE.search(document.body)
    if match:
        value = _parse_date_to_iso(match.group(1))
        if value is not None:
            return value

    source = _extract_source(document)
    if source:
        match = URL_DATE_RE.search(source)
        if match:
            return f"{match.group(1)}-{match.group(2)}-{match.group(3)}"

    return "unknown"


def _extract_created(document: RawMarkdownDocument) -> dt.date | str:
    existing = _existing_date(document.frontmatter.get("created"))
    if existing is not None:
        return existing

    match = CAPTURE_DATE_RE.search(document.body)
    if match:
        value = _parse_date_to_iso(match.group(1))
        if value is not None:
            return value

    return "unknown"


def _preserved_frontmatter_metadata(document: RawMarkdownDocument) -> dict[str, Any]:
    preserved: dict[str, Any] = {}
    for key, value in document.frontmatter.items():
        if key == "tags":
            preserved[key] = _list_value(value)
            continue
        preserved[key] = value
    return preserved


def _frontmatter_field_changed(current: Any, target: Any, *, key: str) -> bool:
    if key == "tags":
        return _list_value(current) != _list_value(target)
    return _string_value(current) != _string_value(target)


def _metadata_changed(document: RawMarkdownDocument, metadata: dict[str, Any]) -> bool:
    if not document.frontmatter_present:
        return True
    for key, target in metadata.items():
        if _frontmatter_field_changed(document.frontmatter.get(key), target, key=key):
            return True
    return False


def _build_normalized_metadata(document: RawMarkdownDocument) -> dict[str, Any]:
    metadata = _preserved_frontmatter_metadata(document)
    metadata["title"] = _extract_title(document)
    metadata["source"] = _extract_source(document)
    metadata["published"] = _extract_published(document)
    metadata["created"] = _extract_created(document)
    return metadata


def strip_transport_headers(body: str, *, frontmatter: dict[str, Any] | None = None) -> tuple[str, bool]:
    """Remove the leading capture metadata shared by normalization and lead selection."""
    if not body.lstrip().startswith(TRANSPORT_HEADER_PREFIXES):
        return body, False
    lines = body.split("\n")
    end = _transport_header_end(body, lines, frontmatter)
    return ("\n".join(lines[end:]), True) if end else (body, False)


def _transport_header_end(body: str, lines: list[str], frontmatter: dict[str, Any] | None) -> int:
    end = 0
    # Without a delimiter, legacy captures with frontmatter can start with
    # standalone paragraphs duplicating metadata. Keep any other paragraph.
    duplicate_prefix = True
    for block, rows in markdown_row_blocks(body, lines):
        if block.level != 0 or block.map is None:
            continue
        setext = block.type == "heading_open" and block.markup in {"=", "-"}
        if block.type != "paragraph_open" and not setext:
            break
        start, stop = block.map
        # A Setext underline can absorb the transport prefix into the heading.
        # Keep its title and underline, even when the title starts with "Title:".
        for i in range(start, stop - 2 if setext else stop):
            label = lines[i].lstrip(" ")
            if i not in rows or lines[i].startswith("    ") or not label.startswith(TRANSPORT_HEADER_PREFIXES):
                return end
            if label.rstrip() == "Markdown Content:":
                return i + 1
            if frontmatter is not None:
                key, _, value = label.partition(":")
                field = {"Title": "title", "URL Source": "source", "Published Time": "published"}.get(key)
                stored = _string_value(frontmatter.get(field)) if field else None
                if stored is not None and stored != value.strip():
                    return end
                duplicate_prefix &= stored is not None
            elif not setext:
                end = i + 1
        if setext:
            break
        if duplicate_prefix:
            end = stop
    return end


def _strip_capture_noise(body: str) -> tuple[str, list[str]]:
    has_banner = COOKIE_BANNER_ACTIONS in body
    has_blob = BLOB_LOCALHOST_RE.search(body) is not None
    if not (has_banner or has_blob):
        return body, []

    lines = body.split("\n")
    paragraph_rows, list_rows = independent_paragraph_rows(body, lines)
    removed: set[int] = set()
    banner_start: int | None = None
    removed_banner = removed_blob = False
    for i, line in enumerate(lines):
        label = line.strip()
        if not label:
            continue
        paragraph = i in paragraph_rows
        if has_blob and paragraph and BLOB_LOCALHOST_RE.fullmatch(line):
            removed.add(i)
            removed_blob = True
            continue
        if has_banner and paragraph and (label in COOKIE_BANNER_LABELS or COOKIE_BANNER_VENDOR_LINK.fullmatch(label)):
            if banner_start is None:
                banner_start = i
        elif banner_start is not None and (paragraph or i in list_rows):
            if label == COOKIE_BANNER_ACTIONS:
                removed.update(range(banner_start, i + 1))
                removed_banner = True
            elif COOKIE_OPTION_RE.fullmatch(label):
                continue
            banner_start = None
        else:
            banner_start = None

    classes = []
    if removed_banner:
        classes.append("cookie_banner")
    if removed_blob:
        classes.append("blob_localhost")
    return "\n".join(line for i, line in enumerate(lines) if i not in removed), classes


def _cleanup_body(document: RawMarkdownDocument, metadata: dict[str, Any] | None = None) -> tuple[str, list[str]]:
    updated, removed_transport = strip_transport_headers(document.body, frontmatter=document.frontmatter if document.frontmatter_present else None)
    updated, removed_noise_classes = _strip_capture_noise(updated)
    # Keep one explicit boundary when removing it would make the next write
    # interpret article text as a second transport header.
    if updated.lstrip().startswith(TRANSPORT_HEADER_PREFIXES) and strip_transport_headers(
        updated, frontmatter=metadata if metadata is not None else _build_normalized_metadata(document),
    )[1]:
        updated = "Markdown Content:\n\n" + updated.lstrip("\n")
        removed_transport = removed_transport and not document.body.lstrip("\n").startswith("Markdown Content:\n")
    if removed_transport:
        removed_noise_classes.insert(0, "transport_header")

    updated = updated.strip("\n")
    if updated:
        updated += "\n"
    else:
        updated = ""
    return updated, removed_noise_classes


def _render_frontmatter(metadata: dict[str, Any]) -> str:
    ordered_keys = [key for key in FRONTMATTER_FIELD_ORDER if key in metadata]
    ordered_keys.extend(key for key in metadata if key not in ordered_keys)

    ordered = {key: metadata[key] for key in ordered_keys}
    return "---\n" + dump_simple_yaml(ordered) + "---"


def _compose_text(frontmatter: str, body: str) -> str:
    if body:
        return f"{frontmatter}\n\n{body}"
    return f"{frontmatter}\n"


def raw_markdown_capture_review_reasons(document: RawMarkdownDocument) -> list[str]:
    """Share title resolution and noise-aware analysis across all report callers."""
    cleaned_body, _ = _cleanup_body(document)
    return _capture_reasons(document, cleaned_body)


def _capture_reasons(document: RawMarkdownDocument, cleaned_body: str) -> list[str]:
    title = _extract_title(document)
    reasons = capture_review_reasons(
        body=document.body, title=title or "", filename=document.path.name,
    )
    # Keep original boundary signals, and detect gaps hidden by removable noise.
    if cleaned_body != document.body:
        reasons.extend(capture_review_reasons(
            body=cleaned_body, title=title or "", filename=document.path.name,
        ))
    return list(dict.fromkeys(reasons))


def raw_markdown_quality_report(vault: Path, path: Path) -> RawMarkdownQualityReport:
    document = load_raw_markdown_document(path)
    cleaned_body, removed = _cleanup_body(document)
    return _quality_report(vault, document, cleaned_body, removed)


def _quality_report(
    vault: Path, document: RawMarkdownDocument, cleaned_body: str, removed: list[str],
) -> RawMarkdownQualityReport:
    body = document.body
    title = _string_value(document.frontmatter.get("title"))
    source = _string_value(document.frontmatter.get("source"))
    published = _string_value(document.frontmatter.get("published"))
    created = _string_value(document.frontmatter.get("created"))

    cookie_noise_present = any(
        marker in body
        for marker in COOKIE_NOISE_MARKERS
    ) or any(COOKIE_OPTION_RE.match(line.strip()) for line in body.splitlines())
    replacement_char_present = REPLACEMENT_CHAR in body
    manual_review_reasons: list[str] = []
    if replacement_char_present:
        manual_review_reasons.append("replacement_char")
    if source is None:
        manual_review_reasons.append("missing_source")
    capture_reasons = _capture_reasons(document, cleaned_body)
    manual_review_reasons.extend(capture_reasons)

    return RawMarkdownQualityReport(
        path=report_path(vault, document.path),
        frontmatter_present=document.frontmatter_present,
        missing_title=title is None,
        missing_source=source is None,
        blank_published=published is None,
        blank_created=created is None,
        transport_noise_present="transport_header" in removed,
        cookie_noise_present=cookie_noise_present,
        blob_noise_present="blob_localhost" in removed,
        replacement_char_present=replacement_char_present,
        capture_review_reasons=capture_reasons,
        manual_review_required=bool(manual_review_reasons),
        manual_review_reasons=manual_review_reasons,
    )


def normalize_raw_markdown_file(vault: Path, path: Path) -> RawMarkdownNormalizationResult:
    with path.open("rb") as handle:
        source, source_identity = _read_source_snapshot(handle, path)
    document = _parse_document(path, source.decode("utf-8"), for_rewrite=True)
    metadata = _build_normalized_metadata(document)
    cleaned_body, removed_noise_classes = _cleanup_body(document, metadata)
    quality = _quality_report(vault, document, cleaned_body, removed_noise_classes)
    # The file opens like frontmatter, but no block could be read from it.
    unreadable_frontmatter = not document.frontmatter_present and bool(
        FRONTMATTER_LIKE_START_RE.match(_normalized_newlines(document.text).removeprefix("\ufeff"))
    )

    manual_review_reasons: list[str] = []
    if unreadable_frontmatter:
        manual_review_reasons.append("unreadable_frontmatter")
    if any(_is_ambiguous_numeric_date(document.frontmatter.get(key)) for key in ("published", "created")):
        manual_review_reasons.append("ambiguous_date")
    if REPLACEMENT_CHAR in cleaned_body:
        manual_review_reasons.append("replacement_char")
    if _string_value(metadata.get("source")) is None:
        manual_review_reasons.append("missing_source")
    manual_review_reasons.extend(quality.capture_review_reasons)

    normalized_text = document.text
    if unreadable_frontmatter:
        # A new header above a block that could not be read would leave two
        # frontmatter blocks and push the recorded metadata into the body.
        metadata, removed_noise_classes = {}, []
    elif _metadata_changed(document, metadata):
        normalized_text = _compose_text(_render_frontmatter(metadata), cleaned_body)
    elif document.body.strip("\n") != cleaned_body.strip("\n"):
        original_header = _normalized_newlines(document.text).removesuffix(document.body).removesuffix("\n")
        normalized_text = _compose_text(original_header, cleaned_body)
    changed = normalized_text != document.text
    pre_sha256 = sha256_bytes(source)
    post_sha256 = sha256_bytes(normalized_text.encode("utf-8")) if changed else pre_sha256

    return RawMarkdownNormalizationResult(
        path=report_path(vault, path),
        changed=changed,
        frontmatter_present_before=document.frontmatter_present,
        pre_sha256=pre_sha256,
        post_sha256=post_sha256,
        metadata=metadata,
        removed_noise_classes=removed_noise_classes,
        manual_review_required=bool(manual_review_reasons),
        manual_review_reasons=manual_review_reasons,
        quality=quality,
        text=normalized_text,
        source_identity=source_identity,
        recovery_root=vault.resolve() / RAW_NORMALIZATION_RECOVERY_PATH,
    )


def apply_raw_markdown_normalization(vault: Path, path: Path) -> RawMarkdownNormalizationResult:
    result = normalize_raw_markdown_file(vault, path)
    result.write_if_changed(path)
    return result


def raw_markdown_quality_pass(
    vault: Path,
    *,
    emitter: Any,
    raw_markdown_contract: dict | None = None,
    base_path: Path | None = None,
) -> list[RawMarkdownQualityReport]:
    del raw_markdown_contract
    raw_root = base_path or vault / "raw"
    reports = [raw_markdown_quality_report(vault, path) for path in iter_raw_markdown_paths(raw_root)]

    for report in reports:
        page = report.path
        if not report.frontmatter_present:
            emitter.issue(
                {
                    "type": "raw_markdown_missing_frontmatter",
                    "page": page,
                    "detail": page,
                },
                "raw_markdown_missing_frontmatter",
            )
            continue

        if report.missing_title:
            emitter.issue(
                {
                    "type": "raw_markdown_missing_title",
                    "page": page,
                    "detail": page,
                },
                "raw_markdown_missing_title",
            )
        if report.missing_source:
            emitter.issue(
                {
                    "type": "raw_markdown_missing_source",
                    "page": page,
                    "detail": page,
                },
                "raw_markdown_missing_source",
            )
        if report.blank_published:
            emitter.issue(
                {
                    "type": "raw_markdown_blank_published",
                    "page": page,
                    "detail": page,
                },
                "raw_markdown_blank_published",
            )
        if report.blank_created:
            emitter.issue(
                {
                    "type": "raw_markdown_blank_created",
                    "page": page,
                    "detail": page,
                },
                "raw_markdown_blank_created",
            )
        if report.transport_noise_present:
            emitter.issue(
                {
                    "type": "raw_markdown_transport_noise",
                    "page": page,
                    "detail": page,
                },
                "raw_markdown_transport_noise",
            )
        if report.cookie_noise_present:
            emitter.issue(
                {
                    "type": "raw_markdown_cookie_noise",
                    "page": page,
                    "detail": page,
                },
                "raw_markdown_cookie_noise",
            )
        if report.blob_noise_present:
            emitter.issue(
                {
                    "type": "raw_markdown_blob_noise",
                    "page": page,
                    "detail": page,
                },
                "raw_markdown_blob_noise",
            )
        if report.replacement_char_present:
            emitter.issue(
                {
                    "type": "raw_markdown_replacement_char",
                    "page": page,
                    "detail": page,
                },
                "raw_markdown_replacement_char",
            )

    return reports
