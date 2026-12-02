"""Render the Deep Work Tracker app icon and build icons/icon.icns.

Usage (from the repo root, with the .venv active):
    python icons/generate_icon.py

Draws with AppKit only (already a dependency via rumps/pyobjc), writes a
1024px master PNG, then uses `sips` + `iconutil` to produce the .icns.
"""
import math
import shutil
import subprocess
import tempfile
from pathlib import Path

from AppKit import (
    NSAffineTransform,
    NSBezierPath,
    NSBitmapImageRep,
    NSCalibratedRGBColorSpace,
    NSColor,
    NSCompositingOperationSourceOver,
    NSGradient,
    NSGraphicsContext,
    NSLineCapStyleButt,
    NSLineCapStyleRound,
    NSPNGFileType,
    NSShadow,
)
from Foundation import NSMakeRect, NSPoint, NSSize

SIZE = 1024
HERE = Path(__file__).resolve().parent


def rgb(hex_str, alpha=1.0):
    h = hex_str.lstrip("#")
    r, g, b = (int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))
    return NSColor.colorWithCalibratedRed_green_blue_alpha_(r, g, b, alpha)


def lerp_color(c1, c2, t):
    return NSColor.colorWithCalibratedRed_green_blue_alpha_(
        c1.redComponent() + (c2.redComponent() - c1.redComponent()) * t,
        c1.greenComponent() + (c2.greenComponent() - c1.greenComponent()) * t,
        c1.blueComponent() + (c2.blueComponent() - c1.blueComponent()) * t,
        1.0,
    )


def polar(cx, cy, r, deg):
    """Point on a circle; 0deg = 12 o'clock, increasing clockwise."""
    rad = math.radians(90 - deg)
    return NSPoint(cx + r * math.cos(rad), cy + r * math.sin(rad))


def arc_path(cx, cy, r, start_deg, end_deg, width, cap):
    p = NSBezierPath.bezierPath()
    # AppKit angles: 0 = 3 o'clock, counter-clockwise. Convert from clock angles.
    p.appendBezierPathWithArcWithCenter_radius_startAngle_endAngle_clockwise_(
        NSPoint(cx, cy), r, 90 - start_deg, 90 - end_deg, True
    )
    p.setLineWidth_(width)
    p.setLineCapStyle_(cap)
    return p


def draw():
    # --- Squircle tile (Apple's macOS grid: 824pt tile inside 1024 canvas) ---
    tile = NSMakeRect(100, 100, 824, 824)
    tile_path = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(tile, 185, 185)

    NSGraphicsContext.saveGraphicsState()
    shadow = NSShadow.alloc().init()
    shadow.setShadowColor_(NSColor.colorWithCalibratedWhite_alpha_(0, 0.35))
    shadow.setShadowOffset_(NSSize(0, -12))
    shadow.setShadowBlurRadius_(28)
    shadow.set()
    rgb("#1B1E4B").setFill()
    tile_path.fill()
    NSGraphicsContext.restoreGraphicsState()

    NSGraphicsContext.saveGraphicsState()
    tile_path.addClip()
    bg = NSGradient.alloc().initWithStartingColor_endingColor_(rgb("#3A3FC4"), rgb("#11132E"))
    bg.drawInRect_angle_(tile, -90)
    # soft top glow
    glow = NSGradient.alloc().initWithStartingColor_endingColor_(
        NSColor.colorWithCalibratedWhite_alpha_(1, 0.18),
        NSColor.colorWithCalibratedWhite_alpha_(1, 0.0),
    )
    glow.drawFromCenter_radius_toCenter_radius_options_(
        NSPoint(512, 900), 0, NSPoint(512, 900), 520, 0
    )
    NSGraphicsContext.restoreGraphicsState()

    # Inner hairline for a crisp edge
    rgb("#FFFFFF", 0.10).setStroke()
    edge = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
        NSMakeRect(102, 102, 820, 820), 183, 183
    )
    edge.setLineWidth_(3)
    edge.stroke()

    cx, cy, r, ring_w = 512, 482, 238, 58
    white = NSColor.whiteColor()

    # --- Crown and side button ---
    white.setFill()
    stem = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
        NSMakeRect(cx - 26, cy + r + ring_w / 2 - 8, 52, 50), 10, 10
    )
    stem.fill()
    crown = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
        NSMakeRect(cx - 78, cy + r + ring_w / 2 + 34, 156, 52), 24, 24
    )
    crown.fill()

    NSGraphicsContext.saveGraphicsState()
    t = NSAffineTransform.transform()
    bp = polar(cx, cy, r + ring_w / 2 + 30, 45)
    t.translateXBy_yBy_(bp.x, bp.y)
    t.rotateByDegrees_(-45)
    t.concat()
    NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
        NSMakeRect(-30, -22, 60, 44), 14, 14
    ).fill()
    NSGraphicsContext.restoreGraphicsState()

    # --- Dial face ---
    face = NSBezierPath.bezierPathWithOvalInRect_(
        NSMakeRect(cx - r + ring_w / 2, cy - r + ring_w / 2, 2 * r - ring_w, 2 * r - ring_w)
    )
    rgb("#0B0C22", 0.55).setFill()
    face.fill()

    # --- Ring track ---
    rgb("#FFFFFF", 0.16).setStroke()
    arc_path(cx, cy, r, 0, 360, ring_w, NSLineCapStyleButt).stroke()

    # --- Progress arc with a warm gradient (drawn as many thin slices) ---
    progress = 290
    c_start, c_end = rgb("#FFD15C"), rgb("#FF5E3A")
    steps = 240
    for i in range(steps):
        a0 = progress * i / steps
        a1 = progress * (i + 1) / steps + 0.6  # overlap to hide seams
        lerp_color(c_start, c_end, i / (steps - 1)).setStroke()
        arc_path(cx, cy, r, a0, min(a1, progress), ring_w, NSLineCapStyleButt).stroke()
    # Rounded caps
    for deg, col in ((0, c_start), (progress, c_end)):
        col.setFill()
        p = polar(cx, cy, r, deg)
        NSBezierPath.bezierPathWithOvalInRect_(
            NSMakeRect(p.x - ring_w / 2, p.y - ring_w / 2, ring_w, ring_w)
        ).fill()

    # --- Minute ticks inside the face ---
    for i in range(12):
        deg = i * 30
        inner = r - ring_w / 2 - (44 if i % 3 == 0 else 30)
        outer = r - ring_w / 2 - 16
        tick = NSBezierPath.bezierPath()
        tick.moveToPoint_(polar(cx, cy, inner, deg))
        tick.lineToPoint_(polar(cx, cy, outer, deg))
        tick.setLineWidth_(12 if i % 3 == 0 else 7)
        tick.setLineCapStyle_(NSLineCapStyleRound)
        rgb("#FFFFFF", 0.85 if i % 3 == 0 else 0.4).setStroke()
        tick.stroke()

    # --- Hand pointing at the end of the progress arc ---
    hand = NSBezierPath.bezierPath()
    hand.moveToPoint_(polar(cx, cy, 34, progress + 180))
    hand.lineToPoint_(polar(cx, cy, r - ring_w / 2 - 58, progress))
    hand.setLineWidth_(20)
    hand.setLineCapStyle_(NSLineCapStyleRound)
    NSGraphicsContext.saveGraphicsState()
    hs = NSShadow.alloc().init()
    hs.setShadowColor_(NSColor.colorWithCalibratedWhite_alpha_(0, 0.35))
    hs.setShadowOffset_(NSSize(0, -4))
    hs.setShadowBlurRadius_(8)
    hs.set()
    white.setStroke()
    hand.stroke()
    NSGraphicsContext.restoreGraphicsState()

    c_end.setFill()
    NSBezierPath.bezierPathWithOvalInRect_(NSMakeRect(cx - 30, cy - 30, 60, 60)).fill()
    white.setFill()
    NSBezierPath.bezierPathWithOvalInRect_(NSMakeRect(cx - 13, cy - 13, 26, 26)).fill()


def render_master(path: Path):
    rep = NSBitmapImageRep.alloc().initWithBitmapDataPlanes_pixelsWide_pixelsHigh_bitsPerSample_samplesPerPixel_hasAlpha_isPlanar_colorSpaceName_bytesPerRow_bitsPerPixel_(
        None, SIZE, SIZE, 8, 4, True, False, NSCalibratedRGBColorSpace, 0, 0
    )
    ctx = NSGraphicsContext.graphicsContextWithBitmapImageRep_(rep)
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.setCurrentContext_(ctx)
    ctx.setCompositingOperation_(NSCompositingOperationSourceOver)
    ctx.setShouldAntialias_(True)
    draw()
    ctx.flushGraphics()
    NSGraphicsContext.restoreGraphicsState()
    data = rep.representationUsingType_properties_(NSPNGFileType, {})
    data.writeToFile_atomically_(str(path), True)


def build_icns(master: Path, out: Path):
    with tempfile.TemporaryDirectory() as tmp:
        iconset = Path(tmp) / "icon.iconset"
        iconset.mkdir()
        for base in (16, 32, 128, 256, 512):
            for scale in (1, 2):
                px = base * scale
                name = f"icon_{base}x{base}{'@2x' if scale == 2 else ''}.png"
                subprocess.run(
                    ["sips", "-z", str(px), str(px), str(master), "--out", str(iconset / name)],
                    check=True, capture_output=True,
                )
        subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(out)], check=True)


if __name__ == "__main__":
    master = HERE / "icon_1024.png"
    render_master(master)
    build_icns(master, HERE / "icon.icns")
    print(f"Wrote {master} and {HERE / 'icon.icns'}")
