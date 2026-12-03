"""Draw Hitman's app icon and write it as an .icns file.

    python make_icon.py OUT.icns

Drawn with AppKit, which pywebview already installs, so the build needs no
image editor and the repository holds no binary artwork. The colours are the
app's own, from app.css: the dark panels, the blue accent, the red of a failed
request for the bullseye.
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

import AppKit
from Foundation import NSMakePoint, NSMakeRect

CANVAS = 1024.0
CENTRE = CANVAS / 2

# (file name in the .iconset, size in pixels) — the set iconutil expects.
SIZES = [
    (f"icon_{points}x{points}{suffix}.png", points * scale)
    for points in (16, 32, 128, 256, 512)
    for scale, suffix in ((1, ""), (2, "@2x"))
]


def color(hex_code: str, alpha: float = 1.0):
    r, g, b = (int(hex_code[i : i + 2], 16) / 255 for i in (1, 3, 5))
    return AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(r, g, b, alpha)


def draw(scale: float) -> None:
    """Draw on a 1024-point canvas; ``scale`` is pixels per point.

    The shadow is the one thing the transform does not scale, so it is given
    in pixels.
    """
    # Apple's grid: an 824-point rounded square, centred, with room for a shadow.
    plate = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
        NSMakeRect(100, 100, 824, 824), 185, 185
    )
    AppKit.NSGraphicsContext.saveGraphicsState()
    shadow = AppKit.NSShadow.alloc().init()
    shadow.setShadowOffset_((0, -10 * scale))
    shadow.setShadowBlurRadius_(24 * scale)
    shadow.setShadowColor_(color("#000000", 0.35))
    shadow.set()
    color("#16181d").setFill()
    plate.fill()
    AppKit.NSGraphicsContext.restoreGraphicsState()

    gradient = AppKit.NSGradient.alloc().initWithStartingColor_endingColor_(
        color("#2c313a"), color("#16181d")
    )
    gradient.drawInBezierPath_angle_(plate, -90)  # lighter at the top

    accent = color("#4c8dff")
    accent.setStroke()
    ring = AppKit.NSBezierPath.bezierPathWithOvalInRect_(
        NSMakeRect(CENTRE - 250, CENTRE - 250, 500, 500)
    )
    ring.setLineWidth_(44)
    ring.stroke()

    ticks = AppKit.NSBezierPath.bezierPath()
    for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
        ticks.moveToPoint_(NSMakePoint(CENTRE + dx * 150, CENTRE + dy * 150))
        ticks.lineToPoint_(NSMakePoint(CENTRE + dx * 350, CENTRE + dy * 350))
    ticks.setLineWidth_(44)
    ticks.setLineCapStyle_(AppKit.NSLineCapStyleRound)
    ticks.stroke()

    color("#f85149").setFill()
    AppKit.NSBezierPath.bezierPathWithOvalInRect_(
        NSMakeRect(CENTRE - 48, CENTRE - 48, 96, 96)
    ).fill()


def render(pixels: int) -> bytes:
    rep = AppKit.NSBitmapImageRep.alloc().initWithBitmapDataPlanes_pixelsWide_pixelsHigh_bitsPerSample_samplesPerPixel_hasAlpha_isPlanar_colorSpaceName_bytesPerRow_bitsPerPixel_(
        None, pixels, pixels, 8, 4, True, False, AppKit.NSDeviceRGBColorSpace, 0, 0
    )
    context = AppKit.NSGraphicsContext.graphicsContextWithBitmapImageRep_(rep)
    AppKit.NSGraphicsContext.saveGraphicsState()
    AppKit.NSGraphicsContext.setCurrentContext_(context)
    context.setImageInterpolation_(AppKit.NSImageInterpolationHigh)
    transform = AppKit.NSAffineTransform.transform()
    transform.scaleBy_(pixels / CANVAS)
    transform.concat()
    draw(pixels / CANVAS)
    context.flushGraphics()
    AppKit.NSGraphicsContext.restoreGraphicsState()
    return bytes(rep.representationUsingType_properties_(AppKit.NSBitmapImageFileTypePNG, {}))


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("usage: make_icon.py OUT.icns")
    out = Path(sys.argv[1])
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as work:
        iconset = Path(work) / "Hitman.iconset"
        iconset.mkdir()
        for name, pixels in SIZES:
            (iconset / name).write_bytes(render(pixels))
        subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(out)], check=True)


if __name__ == "__main__":
    main()
