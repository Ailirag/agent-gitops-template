"""Multimodal attachments & vision normalization pipeline (/data/attachments/).

Protects agents from:
- Oversized images > 4096px per side crashing vision APIs (e.g. ONE-4745 5898x1355).
- Unhashed mutable attachments (computes SHA-256 provenance for every file, e.g. ONE-5166).
- Binary Office/archive blobs (.docx, .xlsx, .eml, .zip) that models cannot read directly.
- Disk accumulation (TTL cleanup via keep_days).
"""

from __future__ import annotations

import email
import hashlib
import shutil
import struct
import time
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from email import policy
from pathlib import Path

TEXT_EXTENSIONS = {
    ".txt", ".md", ".log", ".json", ".yaml", ".yml", ".csv", ".tsv",
    ".xml", ".bsl", ".os", ".sql", ".py", ".js", ".ts", ".html", ".ini",
}
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}


@dataclass(frozen=True)
class ProcessedAttachment:
    original_name: str
    stored_path: Path
    sha256: str
    size_bytes: int
    kind: str  # "image" | "text" | "docx" | "xlsx" | "eml" | "zip" | "binary"
    extracted_text: str | None = None
    width: int | None = None
    height: int | None = None
    resized: bool = False


def inspect_image_dimensions(data: bytes) -> tuple[int, int] | None:
    """Fast pure-Python header parser for PNG and JPEG dimensions (fallback when Pillow absent)."""
    # PNG: signature (8B) + IHDR length (4B) + 'IHDR' (4B) + width (4B) + height (4B)
    if len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        w, h = struct.unpack(">II", data[16:24])
        return int(w), int(h)

    # JPEG: scan SOF markers
    if len(data) >= 4 and data[:2] == b"\xff\xd8":
        idx = 2
        n = len(data)
        sof_markers = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
        while idx + 4 < n:
            if data[idx] != 0xFF:
                idx += 1
                continue
            while idx < n and data[idx] == 0xFF:
                idx += 1
            if idx >= n:
                break
            marker = data[idx]
            idx += 1
            if marker in (0xD8, 0xD9) or (0xD0 <= marker <= 0xD7):
                continue
            if idx + 2 > n:
                break
            seg_len = struct.unpack(">H", data[idx : idx + 2])[0]
            if seg_len < 2 or idx + seg_len > n:
                break
            if marker in sof_markers and idx + 7 <= n:
                h, w = struct.unpack(">HH", data[idx + 3 : idx + 7])
                return int(w), int(h)
            idx += seg_len
    return None


def _extract_docx_text(path: Path, max_chars: int = 120_000) -> str:
    """Extract paragraphs and tables from .docx using stdlib zipfile + ElementTree."""
    out: list[str] = []
    with zipfile.ZipFile(path, "r") as zf:
        if "word/document.xml" not in zf.namelist():
            return ""
        xml_bytes = zf.read("word/document.xml")
    root = ET.fromstring(xml_bytes)
    ns_w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    for elem in root.iter():
        if elem.tag == f"{ns_w}p":
            runs = [t.text for t in elem.iter(f"{ns_w}t") if t.text]
            line = "".join(runs).strip()
            if line:
                out.append(line)
        elif elem.tag == f"{ns_w}tr":
            cells: list[str] = []
            for tc in elem.findall(f"{ns_w}tc"):
                cell_txt = "".join(t.text for t in tc.iter(f"{ns_w}t") if t.text).strip()
                cells.append(cell_txt)
            if any(cells):
                out.append(" | ".join(cells))
    joined = "\n".join(out)
    return joined[:max_chars]


def _extract_xlsx_text(path: Path, max_chars: int = 120_000) -> str:
    """Extract worksheet rows from .xlsx using stdlib zipfile + ElementTree."""
    ns_main = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    shared: list[str] = []
    sheets_out: list[str] = []
    with zipfile.ZipFile(path, "r") as zf:
        if "xl/sharedStrings.xml" in zf.namelist():
            s_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in s_root.findall(f"{ns_main}si"):
                txt = "".join(t.text for t in si.iter(f"{ns_main}t") if t.text)
                shared.append(txt)

        sheet_names = sorted(
            n for n in zf.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")
        )
        for sname in sheet_names[:10]:
            sh_root = ET.fromstring(zf.read(sname))
            rows_txt: list[str] = [f"### {Path(sname).stem}"]
            for row in sh_root.iter(f"{ns_main}row"):
                vals: list[str] = []
                for c in row.findall(f"{ns_main}c"):
                    ctype = c.attrib.get("t", "")
                    v_el = c.find(f"{ns_main}v")
                    raw_v = v_el.text if v_el is not None and v_el.text is not None else ""
                    if ctype == "s" and raw_v.isdigit() and int(raw_v) < len(shared):
                        vals.append(shared[int(raw_v)])
                    else:
                        vals.append(raw_v)
                if any(vals):
                    rows_txt.append("\t".join(vals))
            sheets_out.append("\n".join(rows_txt))
    return "\n\n".join(sheets_out)[:max_chars]


def _extract_eml_text(data: bytes, max_chars: int = 80_000) -> str:
    msg = email.message_from_bytes(data, policy=policy.default)
    headers = [
        f"Subject: {msg.get('subject', '')}",
        f"From: {msg.get('from', '')}",
        f"Date: {msg.get('date', '')}",
    ]
    body_parts: list[str] = []
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain":
                body_parts.append(part.get_content())
    else:
        if msg.get_content_type() in ("text/plain", "text/html"):
            body_parts.append(msg.get_content())
    return ("\n".join(headers) + "\n\n" + "\n".join(body_parts))[:max_chars]


class AttachmentProcessor:
    """Stages, hashes, resizes images, and extracts text from task attachments."""

    def __init__(
        self,
        root_dir: Path,
        *,
        max_files: int = 30,
        max_file_mb: int = 25,
        max_image_side: int = 4096,
        keep_days: int = 7,
    ) -> None:
        self.root_dir = root_dir.resolve()
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self.max_files = max_files
        self.max_file_bytes = max_file_mb * 1024 * 1024
        self.max_image_side = max_image_side
        self.keep_days = keep_days

    def _normalize_image(self, dst_path: Path, data: bytes) -> tuple[int | None, int | None, bool]:
        dims = inspect_image_dimensions(data)
        try:
            from PIL import Image

            with Image.open(dst_path) as img:
                w, h = img.size
                if max(w, h) <= self.max_image_side:
                    return w, h, False
                scale = self.max_image_side / float(max(w, h))
                new_w = max(1, int(round(w * scale)))
                new_h = max(1, int(round(h * scale)))
                resized_img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
                fmt = img.format or "PNG"
                resized_img.save(dst_path, format=fmt)
                return new_w, new_h, True
        except ImportError:
            if dims is not None:
                w, h = dims
                if max(w, h) > self.max_image_side:
                    raise ValueError(
                        f"Image {dst_path.name} ({w}x{h}) exceeds max_image_side={self.max_image_side} "
                        "and Pillow is not installed to resize it"
                    )
                return w, h, False
            return None, None, False

    def ingest_bytes(
        self, bucket_key: str, filename: str, data: bytes
    ) -> ProcessedAttachment:
        """Validate size, compute original SHA-256, normalize image/text, and store in bucket."""
        if len(data) > self.max_file_bytes:
            raise ValueError(
                f"Attachment {filename!r} ({len(data)} bytes) exceeds max_file_bytes={self.max_file_bytes}"
            )
        safe_bucket = "".join(c for c in bucket_key if c.isalnum() or c in ("-", "_")) or "default"
        safe_name = Path(filename).name
        bucket_dir = self.root_dir / safe_bucket
        bucket_dir.mkdir(parents=True, exist_ok=True)

        existing_count = sum(1 for p in bucket_dir.iterdir() if p.is_file())
        if existing_count >= self.max_files and not (bucket_dir / safe_name).exists():
            raise ValueError(
                f"Attachment bucket {safe_bucket!r} reached max_files={self.max_files}"
            )

        orig_sha256 = hashlib.sha256(data).hexdigest()
        dst_path = bucket_dir / safe_name
        dst_path.write_bytes(data)
        ext = dst_path.suffix.lower()

        if ext in IMAGE_EXTENSIONS:
            w, h, resized = self._normalize_image(dst_path, data)
            return ProcessedAttachment(
                original_name=safe_name,
                stored_path=dst_path,
                sha256=orig_sha256,
                size_bytes=dst_path.stat().st_size,
                kind="image",
                width=w,
                height=h,
                resized=resized,
            )

        if ext == ".docx":
            txt = _extract_docx_text(dst_path)
            return ProcessedAttachment(
                original_name=safe_name,
                stored_path=dst_path,
                sha256=orig_sha256,
                size_bytes=len(data),
                kind="docx",
                extracted_text=txt,
            )

        if ext == ".xlsx":
            txt = _extract_xlsx_text(dst_path)
            return ProcessedAttachment(
                original_name=safe_name,
                stored_path=dst_path,
                sha256=orig_sha256,
                size_bytes=len(data),
                kind="xlsx",
                extracted_text=txt,
            )

        if ext == ".eml":
            txt = _extract_eml_text(data)
            return ProcessedAttachment(
                original_name=safe_name,
                stored_path=dst_path,
                sha256=orig_sha256,
                size_bytes=len(data),
                kind="eml",
                extracted_text=txt,
            )

        if ext == ".zip":
            entries_summary: list[str] = []
            total_uncompressed = 0
            with zipfile.ZipFile(dst_path, "r") as zf:
                for info in zf.infolist()[:50]:
                    total_uncompressed += info.file_size
                    if total_uncompressed > self.max_file_bytes * 4:
                        raise ValueError(f"Zip archive {safe_name!r} exceeds uncompressed safety limit")
                    entries_summary.append(f"- {info.filename} ({info.file_size} bytes)")
            return ProcessedAttachment(
                original_name=safe_name,
                stored_path=dst_path,
                sha256=orig_sha256,
                size_bytes=len(data),
                kind="zip",
                extracted_text="\n".join(entries_summary),
            )

        if ext in TEXT_EXTENSIONS:
            txt = data.decode("utf-8", errors="replace")[:120_000]
            return ProcessedAttachment(
                original_name=safe_name,
                stored_path=dst_path,
                sha256=orig_sha256,
                size_bytes=len(data),
                kind="text",
                extracted_text=txt,
            )

        return ProcessedAttachment(
            original_name=safe_name,
            stored_path=dst_path,
            sha256=orig_sha256,
            size_bytes=len(data),
            kind="binary",
        )

    def prune_expired(self, *, now_ts: float | None = None) -> int:
        cutoff = (now_ts if now_ts is not None else time.time()) - (self.keep_days * 86400.0)
        removed = 0
        for sub in list(self.root_dir.iterdir()):
            if sub.is_dir() and sub.stat().st_mtime < cutoff:
                shutil.rmtree(sub, ignore_errors=True)
                removed += 1
        return removed
