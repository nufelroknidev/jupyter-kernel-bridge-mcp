import base64
import os
import time

from jkb_mcp import image_store


def test_save_png_image(isolated_env):
    data = base64.b64encode(b"fake png bytes").decode()
    path = image_store.save_image("image/png", data, "conn.json", 1, now_ms=123456)
    assert os.path.exists(path)
    with open(path, "rb") as f:
        assert f.read() == b"fake png bytes"


def test_save_svg_image_as_text(isolated_env):
    svg = "<svg><circle/></svg>"
    path = image_store.save_image("image/svg+xml", svg, "conn.json", 1, now_ms=123456)
    assert os.path.exists(path)
    with open(path, "r", encoding="utf-8") as f:
        assert f.read() == svg


def test_sweep_deletes_old_files_by_age(isolated_env):
    d = image_store.output_dir()
    os.makedirs(d, exist_ok=True)

    old_path = os.path.join(d, "old.png")
    new_path = os.path.join(d, "new.png")
    with open(old_path, "wb") as f:
        f.write(b"old")
    with open(new_path, "wb") as f:
        f.write(b"new")

    old_time = time.time() - (10 * 86400)  # 10 days ago
    os.utime(old_path, (old_time, old_time))

    image_store.sweep(retention_days=7, max_total_bytes=10_000_000)

    assert not os.path.exists(old_path)
    assert os.path.exists(new_path)


def test_sweep_enforces_total_size_cap(isolated_env):
    d = image_store.output_dir()
    os.makedirs(d, exist_ok=True)

    paths = []
    for i in range(5):
        p = os.path.join(d, f"f{i}.png")
        with open(p, "wb") as f:
            f.write(b"x" * 1000)
        # stagger mtimes so ordering is deterministic (oldest = f0)
        t = time.time() - (5 - i) * 10
        os.utime(p, (t, t))
        paths.append(p)

    # Cap well under total (5000 bytes) so oldest files must go.
    image_store.sweep(retention_days=30, max_total_bytes=2500)

    remaining = [p for p in paths if os.path.exists(p)]
    assert len(remaining) <= 2
    # Oldest (f0, f1) should be the ones removed.
    assert paths[0] not in remaining
