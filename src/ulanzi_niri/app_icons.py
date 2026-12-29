"""Render macOS app icons and SF Symbols to PNG through AppKit."""

from __future__ import annotations

import hashlib
import logging
import os
import subprocess
from pathlib import Path

log = logging.getLogger(__name__)

# Freedesktop names used by the widgets, mapped to the matching macOS app.
_ALIASES = {
    "chatgpt": "ChatGPT.app",
    "claude-desktop": "Claude.app",
}

_SYMBOL_PREFIX = "sf:"

_EXTRACT_JS = """
ObjC.import('AppKit');
function run([kind, source, output]) {
  const size = 256;
  let icon, width = size, height = size;
  if (kind === 'symbol') {
    const symbol = $.NSImage.imageWithSystemSymbolNameAccessibilityDescription(source, $());
    if (symbol.isNil()) throw new Error('no SF Symbol named ' + source);
    icon = symbol.imageWithSymbolConfiguration(
      $.NSImageSymbolConfiguration.configurationWithPointSizeWeight(200, $.NSFontWeightMedium));
    const scale = size * 0.86 / Math.max(icon.size.width, icon.size.height);
    width = icon.size.width * scale;
    height = icon.size.height * scale;
  } else {
    icon = $.NSWorkspace.sharedWorkspace.iconForFile(source);
  }
  const bitmap = $.NSBitmapImageRep.alloc.initWithBitmapDataPlanesPixelsWidePixelsHighBitsPerSampleSamplesPerPixelHasAlphaIsPlanarColorSpaceNameBytesPerRowBitsPerPixel(
    null, size, size, 8, 4, true, false, $.NSDeviceRGBColorSpace, 0, 0);
  $.NSGraphicsContext.setCurrentContext($.NSGraphicsContext.graphicsContextWithBitmapImageRep(bitmap));
  icon.drawInRectFromRectOperationFraction(
    $.NSMakeRect((size - width) / 2, (size - height) / 2, width, height),
    $.NSZeroRect, $.NSCompositingOperationCopy, 1);
  if (kind === 'symbol') {
    $.NSColor.colorWithDeviceRedGreenBlueAlpha(0.804, 0.804, 0.804, 1).set;
    $.NSRectFillUsingOperation($.NSMakeRect(0, 0, size, size), $.NSCompositingOperationSourceIn);
  }
  const png = bitmap.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $());
  if (!png.writeToFileAtomically(output, true)) throw new Error('cannot write ' + output);
}
"""


def _app_roots() -> tuple[Path, ...]:
    return (
        Path.home() / "Applications",
        Path("/Applications"),
        Path("/Applications/Utilities"),
        Path("/System/Applications"),
        Path("/System/Applications/Utilities"),
    )


def find_app(name: str) -> Path | None:
    """Locate ``Safari.app``, an absolute bundle path, or an aliased icon name."""
    name = _ALIASES.get(name, name)
    if not name.endswith(".app"):
        return None
    # An absolute name replaces the root it is joined to.
    return next((root / name for root in _app_roots() if (root / name).is_dir()), None)


def app_icon(name: str, cache_dir: Path) -> Path | None:
    """Return a cached PNG of an app's icon or an SF Symbol (``sf:clipboard``), if it exists."""
    if name.startswith(_SYMBOL_PREFIX):
        kind, source, version = "symbol", name.removeprefix(_SYMBOL_PREFIX), ""
    else:
        app = find_app(name)
        if app is None:
            return None
        app = app.resolve()  # macOS badges the icon of a symlink, and Safari.app is one.
        kind, source, version = "app", os.fspath(app), str(app.stat().st_mtime_ns)
    key = hashlib.sha1(f"{source}:{version}".encode()).hexdigest()[:16]
    output = cache_dir / f"{kind}-{key}.png"
    if output.is_file():
        return output
    try:
        subprocess.run(
            ["osascript", "-l", "JavaScript", "-e", _EXTRACT_JS, kind, source, os.fspath(output)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("failed to read icon %s: %s", name, getattr(exc, "stderr", None) or exc)
        return None
    return output
