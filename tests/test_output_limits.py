import base64

from jkb_mcp.output_limits import (
    BoundedTextAccumulator,
    cap_text,
    image_within_limit,
)


def test_accumulator_under_limit_no_truncation():
    acc = BoundedTextAccumulator(1000)
    acc.append("hello ")
    acc.append("world")
    assert acc.get() == "hello world"


def test_accumulator_truncates_at_boundary():
    acc = BoundedTextAccumulator(10)
    acc.append("0123456789ABCDEF")  # 16 bytes, cap is 10
    text = acc.get()
    assert text.startswith("0123456789")
    assert "truncated at 10 bytes" in text
    assert "6 additional byte" in text


def test_accumulator_discards_after_cap_but_counts_dropped():
    acc = BoundedTextAccumulator(5)
    acc.append("12345")
    acc.append("more stuff that should be discarded")
    text = acc.get()
    assert text.startswith("12345")
    assert "truncated at 5 bytes" in text


def test_accumulator_empty():
    acc = BoundedTextAccumulator(100)
    assert acc.is_empty()
    assert acc.get() == ""


def test_cap_text_under_limit():
    assert cap_text("short", 100) == "short"


def test_cap_text_over_limit():
    result = cap_text("x" * 100, 10)
    assert result.startswith("x" * 10)
    assert "truncated at 10 bytes" in result


def test_cap_text_none():
    assert cap_text(None, 10) is None


def test_image_within_limit_small_png():
    data = base64.b64encode(b"x" * 100).decode()
    assert image_within_limit(data, max_bytes=1000, is_svg=False) is True


def test_image_within_limit_oversized_png():
    data = base64.b64encode(b"x" * 10000).decode()
    assert image_within_limit(data, max_bytes=1000, is_svg=False) is False


def test_image_within_limit_svg():
    svg = "<svg>" + "a" * 100 + "</svg>"
    assert image_within_limit(svg, max_bytes=1000, is_svg=True) is True
    assert image_within_limit(svg, max_bytes=10, is_svg=True) is False
