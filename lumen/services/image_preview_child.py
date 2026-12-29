"""Fixed-argv child process that renders WebP previews of one stored raster image.

Argv: ``<source> (<output> <long_edge> <quality>)+``. Exit status 0 with no output
file means the source must be served as it is (animation would be lost).
"""

from __future__ import annotations

import sys
import warnings
from pathlib import Path

_MAX_IMAGE_PIXELS = 40_000_000
_FORMATS = ("PNG", "JPEG", "WEBP")


def render(source: Path, targets: list[tuple[Path, int, int]]) -> None:
    from PIL import Image, ImageOps

    warnings.simplefilter("error", Image.DecompressionBombWarning)
    with Image.open(source, formats=list(_FORMATS)) as opened:
        if opened.width * opened.height > _MAX_IMAGE_PIXELS:
            raise ValueError("image dimensions exceed limit")
        if getattr(opened, "is_animated", False):
            return
        # A CMYK or grayscale profile would be wrong on the converted pixels.
        profile = opened.info.get("icc_profile") if opened.mode in ("RGB", "RGBA") else None
        image = ImageOps.exif_transpose(opened)
        transparent = "A" in image.getbands() or "transparency" in image.info
        image = image.convert("RGBA" if transparent else "RGB")
    for output, edge, quality in targets:
        preview = image.copy()
        preview.thumbnail((edge, edge), Image.Resampling.LANCZOS)  # never enlarges
        preview.save(output, "WEBP", quality=quality, method=4, icc_profile=profile)


def _apply_limits() -> None:
    import resource

    for kind, value in ((resource.RLIMIT_CPU, 10), (resource.RLIMIT_AS, 768 * 1024 * 1024)):
        try:
            resource.setrlimit(kind, (value, value))
        except (OSError, ValueError):  # macOS refuses an address-space limit
            pass


def main() -> int:
    try:
        _apply_limits()
        arguments = sys.argv[1:]
        if len(arguments) < 4 or (len(arguments) - 1) % 3:
            raise ValueError("invalid preview invocation")
        targets = [(Path(arguments[i]), int(arguments[i + 1]), int(arguments[i + 2]))
                   for i in range(1, len(arguments), 3)]
        render(Path(arguments[0]), targets)
        return 0
    except Exception:
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
