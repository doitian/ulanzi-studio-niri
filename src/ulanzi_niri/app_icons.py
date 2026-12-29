"""Extract macOS app icons, including ones that only exist in an asset catalog."""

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

_EXTRACT_JS = """
ObjC.import('AppKit');
function run([app, output]) {
  const size = 256;
  const icon = $.NSWorkspace.sharedWorkspace.iconForFile(app);
  const bitmap = $.NSBitmapImageRep.alloc.initWithBitmapDataPlanesPixelsWidePixelsHighBitsPerSampleSamplesPerPixelHasAlphaIsPlanarColorSpaceNameBytesPerRowBitsPerPixel(
    null, size, size, 8, 4, true, false, $.NSDeviceRGBColorSpace, 0, 0);
  $.NSGraphicsContext.setCurrentContext($.NSGraphicsContext.graphicsContextWithBitmapImageRep(bitmap));
  icon.drawInRectFromRectOperationFraction(
    $.NSMakeRect(0, 0, size, size), $.NSZeroRect, $.NSCompositingOperationCopy, 1);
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
    """Return a cached PNG of the app's icon, or ``None`` when there is no such app."""
    app = find_app(name)
    if app is None:
        return None
    app = app.resolve()  # macOS badges the icon of a symlink, and Safari.app is one.
    key = hashlib.sha1(f"{app}:{app.stat().st_mtime_ns}".encode()).hexdigest()[:16]
    output = cache_dir / f"app-{key}.png"
    if output.is_file():
        return output
    try:
        subprocess.run(
            ["osascript", "-l", "JavaScript", "-e", _EXTRACT_JS, os.fspath(app), os.fspath(output)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("failed to read the icon of %s: %s", app, getattr(exc, "stderr", None) or exc)
        return None
    return output
