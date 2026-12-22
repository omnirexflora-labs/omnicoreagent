"""Content-addressed local BlobStore and 16 KiB preview truncation for ATIF v2.0.

ATIF v2.0 specifies that large inline strings (such as multi-megabyte tool
outputs) should keep a preview inline and offload the full payload to a
content-addressed blob referenced by a ``urn:sha256:<64-hex>`` digest.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, BinaryIO

from atif.v2.models import BlobReference

DEFAULT_INLINE_LIMIT_BYTES = 16_384


def _digest_urn(payload: bytes) -> str:
    return f"urn:sha256:{hashlib.sha256(payload).hexdigest()}"


def _digest_hex(ref: BlobReference) -> str:
    digest = ref.digest or ""
    if digest.startswith("urn:sha256:"):
        return digest.removeprefix("urn:sha256:")
    if digest.startswith("sha256:"):
        return digest.removeprefix("sha256:")
    raise ValueError(f"Unsupported ATIF blob digest format: {digest!r}")


def _truncate_utf8_bytes(text: str, max_bytes: int) -> str:
    """Truncate ``text`` to at most ``max_bytes`` UTF-8 bytes without splitting a code point."""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[:max_bytes].decode("utf-8", errors="ignore")


class LocalAtifBlobStore:
    """Filesystem-backed implementation of the official ``atif.BlobStore`` protocol.

    Blobs are stored content-addressed under ``<root>/sha256/<two-char-prefix>/<hex>``
    so repeated identical outputs deduplicate automatically and never mutate once written.
    """

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def _path_for_hex(self, hex_digest: str) -> Path:
        return self.root / "sha256" / hex_digest[:2] / hex_digest

    def put(
        self,
        data: bytes | BinaryIO,
        media_type: str,
        *,
        filename: str | None = None,
    ) -> BlobReference:
        raw = data if isinstance(data, (bytes, bytearray)) else data.read()
        payload = bytes(raw)
        hex_digest = hashlib.sha256(payload).hexdigest()
        dest = self._path_for_hex(hex_digest)
        if not dest.exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_suffix(".tmp")
            tmp.write_bytes(payload)
            tmp.replace(dest)
        return BlobReference(
            digest=f"urn:sha256:{hex_digest}",
            media_type=media_type,
            size_bytes=len(payload),
            filename=filename,
        )

    def open(self, ref: BlobReference) -> BinaryIO:
        path = self._path_for_hex(_digest_hex(ref))
        if not path.is_file():
            raise FileNotFoundError(f"ATIF blob not found for {ref.digest}: {path}")
        return path.open("rb")


def build_text_output_part(
    text: str,
    *,
    blob_store: Any | None = None,
    inline_limit_bytes: int = DEFAULT_INLINE_LIMIT_BYTES,
    filename: str | None = None,
    media_type: str = "text/plain; charset=utf-8",
) -> dict[str, Any]:
    """Build an ATIF v2.0 text ``OutputContentPart`` with 16 KiB head truncation.

    When ``text`` exceeds ``inline_limit_bytes``, the returned part keeps a
    UTF-8-safe head preview and attaches ``modified_fields.text.truncation``
    with a ``urn:sha256:`` ``BlobReference``. If ``blob_store`` is provided,
    the full bytes are persisted via ``blob_store.put(...)``; otherwise a
    digest-only ``BlobReference`` is recorded so downstream tools still know
    the exact content hash and original byte size.
    """
    raw = text.encode("utf-8")
    if len(raw) <= inline_limit_bytes:
        return {"type": "text", "text": text}

    preview = _truncate_utf8_bytes(text, inline_limit_bytes)
    if blob_store is not None:
        ref = blob_store.put(raw, media_type, filename=filename)
        blob_dict = ref.model_dump(exclude_none=True)
    else:
        blob_dict = {
            "digest": _digest_urn(raw),
            "media_type": media_type,
            "size_bytes": len(raw),
        }
        if filename:
            blob_dict["filename"] = filename

    return {
        "type": "text",
        "text": preview,
        "modified_fields": {
            "text": {
                "truncation": {
                    "original_bytes": len(raw),
                    "strategy": "head",
                    "blob": blob_dict,
                }
            }
        },
    }
