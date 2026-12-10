"""T-015 tests: TC-AC01-01 full source/target format matrix (AC-01).

TEST_PLAN section 8 maps AC-01 to tests/test_matrix.py: all 36 combinations
of the six supported formats (BMP/GIF/JPEG/PNG/TIFF/WEBP) convert, and every
output re-opens in Pillow with ``format ==`` the target format.  Same-format
pairs pass ``force=True`` mirroring the CLI's ``--force`` rule.  All samples
come from the conftest.py factories generated at runtime.
"""

from __future__ import annotations

import pytest
from PIL import Image

from imgconv.core.converter import ConvertOptions, convert_one

FORMATS = ("BMP", "GIF", "JPEG", "PNG", "TIFF", "WEBP")


@pytest.mark.parametrize("dst_fmt", FORMATS)
@pytest.mark.parametrize("src_fmt", FORMATS)
def test_matrix_all_36_combinations_produce_valid_targets(make_image, src_fmt, dst_fmt, tmp_path):
    # TC-AC01-01 (AC-01): every combination succeeds; output format == target.
    src = make_image(src_fmt)
    dst = tmp_path / f"from_{src_fmt.lower()}.{dst_fmt.lower()}"
    record = convert_one(src, dst, dst_fmt.lower(), ConvertOptions(force=src_fmt == dst_fmt))
    assert record.status == "success"
    with Image.open(dst) as out:
        assert out.format == dst_fmt
