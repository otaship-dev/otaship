"""Bounded request-body reading for unauthenticated or form endpoints."""

from __future__ import annotations

from urllib.parse import parse_qs

from fastapi import Request


class BodyTooLarge(ValueError):
    pass


async def read_limited(request: Request, limit: int) -> bytes:
    """Read the body but stop as soon as it exceeds `limit` bytes (with or without Content-Length)."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise BodyTooLarge(f"request body larger than {limit} bytes")
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise BodyTooLarge(f"request body larger than {limit} bytes")
        chunks.append(chunk)
    return b"".join(chunks)


async def read_form(request: Request, limit: int = 16 * 1024) -> dict[str, str]:
    """Parse a small application/x-www-form-urlencoded body (first value per field)."""
    ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if ctype != "application/x-www-form-urlencoded":
        return {}
    raw = await read_limited(request, limit)
    try:
        parsed = parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=True, max_num_fields=50)
    except ValueError:
        return {}
    return {k: v[0] for k, v in parsed.items()}
