"""Bounded accumulators for cell output so a pathological cell (huge print,
giant dataframe repr, runaway traceback) can't blow up memory, the MCP
response size, or the caller's token budget.

Truncation happens as data arrives, not just at the end -- a producer that
keeps emitting after the cap is hit gets its output discarded (not buffered)
while we keep draining/discarding messages until the kernel goes idle.
"""

class BoundedTextAccumulator:
    """Accumulates text chunks up to max_bytes, then discards further input
    but tracks how many bytes were dropped so a single clear marker can be
    appended once."""

    def __init__(self, max_bytes):
        self.max_bytes = max_bytes
        self._chunks = []
        self._size = 0
        self._dropped = 0
        self._truncated = False

    def append(self, text):
        if text is None:
            return
        data = text.encode("utf-8", errors="replace")
        if self._size >= self.max_bytes:
            self._dropped += len(data)
            self._truncated = True
            return
        remaining = self.max_bytes - self._size
        if len(data) <= remaining:
            self._chunks.append(text)
            self._size += len(data)
        else:
            # Split at a safe boundary; decode-with-replace handles any
            # multi-byte character we happen to cut through.
            keep = data[:remaining]
            self._chunks.append(keep.decode("utf-8", errors="replace"))
            self._size += len(keep)
            self._dropped += len(data) - remaining
            self._truncated = True

    def get(self):
        text = "".join(self._chunks)
        if self._truncated:
            text += (
                f"\n[... output truncated at {self.max_bytes:,} bytes; "
                f"{self._dropped:,} additional byte(s) discarded ...]\n"
            )
        return text

    def is_empty(self):
        return not self._chunks


def cap_text(text, max_bytes):
    """One-shot truncation for a value that arrives as a single chunk
    (e.g. an execute_result's text/plain), not a stream."""
    if text is None:
        return None
    data = text.encode("utf-8", errors="replace")
    if len(data) <= max_bytes:
        return text
    kept = data[:max_bytes].decode("utf-8", errors="replace")
    dropped = len(data) - max_bytes
    return (
        kept
        + f"\n[... output truncated at {max_bytes:,} bytes; "
        f"{dropped:,} additional byte(s) discarded ...]\n"
    )


def image_within_limit(b64data, max_bytes, is_svg=False):
    """Returns True if the decoded (or raw, for SVG text) image payload is
    within max_bytes, without decoding the payload at all."""
    if is_svg:
        return len(b64data.encode("utf-8", errors="replace")) <= max_bytes
    # Base64 decodes to exactly 3 bytes per 4 chars minus padding; padding
    # ('=') only *shrinks* the true size, so this estimate never understates
    # it and a full decode just to measure is unnecessary.
    estimated_decoded = len(b64data) * 3 // 4
    return estimated_decoded <= max_bytes
