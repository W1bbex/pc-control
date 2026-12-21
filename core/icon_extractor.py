from __future__ import annotations

import ctypes
import io
import logging
import os
import sys
from ctypes import wintypes
from typing import Any

from PIL import Image

LOG = logging.getLogger("icon_extractor")

_IS_WINDOWS = sys.platform == "win32"
if sys.platform == "win32":
    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    shell32 = ctypes.windll.shell32
else:
    user32 = None
    gdi32 = None
    shell32 = None

class ICONINFO(ctypes.Structure):
    _fields_ = [
        ('fIcon', wintypes.BOOL),
        ('xHotspot', wintypes.DWORD),
        ('yHotspot', wintypes.DWORD),
        ('hbmMask', wintypes.HBITMAP),
        ('hbmColor', wintypes.HBITMAP),
    ]

class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ('biSize', wintypes.DWORD),
        ('biWidth', wintypes.LONG),
        ('biHeight', wintypes.LONG),
        ('biPlanes', wintypes.WORD),
        ('biBitCount', wintypes.WORD),
        ('biCompression', wintypes.DWORD),
        ('biSizeImage', wintypes.DWORD),
        ('biXPelsPerMeter', wintypes.LONG),
        ('biYPelsPerMeter', wintypes.LONG),
        ('biClrUsed', wintypes.DWORD),
        ('biClrImportant', wintypes.DWORD),
    ]

class BITMAP(ctypes.Structure):
    _fields_ = [
        ('bmType', wintypes.LONG),
        ('bmWidth', wintypes.LONG),
        ('bmHeight', wintypes.LONG),
        ('bmWidthBytes', wintypes.LONG),
        ('bmPlanes', wintypes.WORD),
        ('bmBitsPixel', wintypes.WORD),
        ('bmBits', ctypes.c_void_p),
    ]

class BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ('bmiHeader', BITMAPINFOHEADER),
        ('bmiColors', wintypes.DWORD * 3),
    ]

class SHFILEINFOW(ctypes.Structure):
    _fields_ = [
        ('hIcon', wintypes.HICON),
        ('iIcon', ctypes.c_int),
        ('dwAttributes', wintypes.DWORD),
        ('szDisplayName', wintypes.WCHAR * 260),
        ('szTypeName', wintypes.WCHAR * 80),
    ]

SHGFI_ICON = 0x000000100
SHGFI_LARGEICON = 0x000000000

if _IS_WINDOWS and user32 is not None and gdi32 is not None and shell32 is not None:
    user32.GetIconInfo.argtypes = [wintypes.HICON, ctypes.POINTER(ICONINFO)]
    user32.GetIconInfo.restype = wintypes.BOOL

    user32.DestroyIcon.argtypes = [wintypes.HICON]
    user32.DestroyIcon.restype = wintypes.BOOL

    user32.PrivateExtractIconsW.argtypes = [
        wintypes.LPCWSTR, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.POINTER(wintypes.HICON), ctypes.POINTER(wintypes.UINT),
        wintypes.UINT, wintypes.UINT
    ]
    user32.PrivateExtractIconsW.restype = wintypes.UINT

    gdi32.GetDIBits.argtypes = [
        wintypes.HDC,
        wintypes.HBITMAP,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.UINT
    ]
    gdi32.GetDIBits.restype = ctypes.c_int

    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteObject.restype = wintypes.BOOL

    user32.GetDC.argtypes = [wintypes.HWND]
    user32.GetDC.restype = wintypes.HDC

    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    user32.ReleaseDC.restype = ctypes.c_int

    gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi32.CreateCompatibleDC.restype = wintypes.HDC

    gdi32.DeleteDC.argtypes = [wintypes.HDC]
    gdi32.DeleteDC.restype = wintypes.BOOL

    shell32.SHGetFileInfoW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(SHFILEINFOW),
        wintypes.UINT,
        wintypes.UINT,
    ]
    shell32.SHGetFileInfoW.restype = ctypes.c_void_p


    gdi32.GetObjectW.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p]
    gdi32.GetObjectW.restype = ctypes.c_int


def _resolve_icon_bitmap_size(icon_info: Any, fallback_size: int | None) -> tuple[int, int]:
    width = fallback_size or 256
    height = fallback_size or 256
    bm = BITMAP()
    target_bmp = icon_info.hbmColor or icon_info.hbmMask
    if target_bmp and gdi32 is not None and gdi32.GetObjectW(target_bmp, ctypes.sizeof(bm), ctypes.byref(bm)):
        if bm.bmWidth > 0 and bm.bmHeight > 0:
            width = int(bm.bmWidth)
            height = max(1, int(bm.bmHeight if icon_info.hbmColor else bm.bmHeight // 2))
    return width, height


def _release_icon_resources(mem_dc: Any, hdc: Any, icon_info: Any) -> None:
    if mem_dc and gdi32 is not None:
        gdi32.DeleteDC(mem_dc)
    if hdc and user32 is not None:
        user32.ReleaseDC(0, hdc)
    if icon_info.hbmColor and gdi32 is not None:
        gdi32.DeleteObject(icon_info.hbmColor)
    if icon_info.hbmMask and gdi32 is not None:
        gdi32.DeleteObject(icon_info.hbmMask)


def _hicon_to_image(hicon: Any, size: int | None = None) -> Any:
    """Converts a Win32 HICON to a PIL Image preserving alpha.
    Auto-detects actual bitmap dimensions via GetObjectW to support High DPI screens."""
    if not user32 or not gdi32:
        return None
    icon_info = ICONINFO()
    if not user32.GetIconInfo(hicon, ctypes.byref(icon_info)):
        return None

    hdc = None
    mem_dc = None
    res = 0
    buf = None
    width = size or 256
    height = size or 256
    try:
        width, height = _resolve_icon_bitmap_size(icon_info, size)
        hdc = user32.GetDC(0)
        mem_dc = gdi32.CreateCompatibleDC(hdc)

        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = width
        bmi.bmiHeader.biHeight = -height  # Top-down DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = 0  # BI_RGB

        buf = ctypes.create_string_buffer(width * height * 4)
        bmp_to_draw = icon_info.hbmColor or icon_info.hbmMask
        res = gdi32.GetDIBits(mem_dc, bmp_to_draw, 0, height, ctypes.byref(buf), ctypes.byref(bmi), 0)
    finally:
        _release_icon_resources(mem_dc, hdc, icon_info)

    if res == 0 or not buf:
        return None

    img = Image.frombuffer('RGBA', (width, height), bytes(buf), 'raw', 'BGRA', 0, 1)

    # Check alpha channel. If all 0, make opaque
    try:
        alpha = img.split()[3]
        extrema = alpha.getextrema()
        if extrema[1] == 0:
            r, g, b, _ = img.split()
            img = Image.merge('RGBA', (r, g, b, Image.new('L', (width, height), 255)))
    except (IndexError, ValueError, TypeError, OSError) as exc:
        LOG.debug("Icon alpha normalization skipped: %s", exc)

    return img


def extract_app_icon_png(exe_path: Any, target_size: int = 100, padding: int = 2) -> bytes | None:
    """
    Extracts the highest-resolution icon from exe_path,
    resizes it to (target_size - 2*padding), centers it on a transparent
    (target_size x target_size) canvas, and returns PNG bytes.
    Returns None if extraction fails.
    """
    if not user32 or not shell32 or not exe_path or not os.path.exists(exe_path):
        return None

    sizes_to_try = [256, 128, 64, 48, 32]
    img = None

    # Method 1: PrivateExtractIconsW (high-resolution Win32 icons)
    for sz in sizes_to_try:
        hicons = (wintypes.HICON * 1)()
        icon_ids = (wintypes.UINT * 1)()
        cnt = user32.PrivateExtractIconsW(exe_path, 0, sz, sz, hicons, icon_ids, 1, 0)
        if cnt != 0xFFFFFFFF and cnt > 0 and hicons[0]:
            hicon = hicons[0]
            try:
                img = _hicon_to_image(hicon, sz)
            finally:
                user32.DestroyIcon(hicon)
            if img is not None:
                break

    # Method 2: Fallback to Shell SHGetFileInfoW (supports UWP stubs, shell aliases)
    if img is None:
        sfi = SHFILEINFOW()
        res = shell32.SHGetFileInfoW(exe_path, 0, ctypes.byref(sfi), ctypes.sizeof(sfi), SHGFI_ICON | SHGFI_LARGEICON)
        if res and sfi.hIcon:
            try:
                img = _hicon_to_image(sfi.hIcon)
            finally:
                user32.DestroyIcon(sfi.hIcon)

    if img is None:
        return None

    # Crop out transparent borders if icon is smaller than canvas
    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)

    # Fit into (target_size - 2*padding, target_size - 2*padding) preserving aspect ratio
    draw_size = target_size - (2 * padding)
    img.thumbnail((draw_size, draw_size), Image.Resampling.LANCZOS)

    canvas = Image.new('RGBA', (target_size, target_size), (0, 0, 0, 0))
    offset_x = (target_size - img.width) // 2
    offset_y = (target_size - img.height) // 2
    canvas.paste(img, (offset_x, offset_y), img)

    out = io.BytesIO()
    canvas.save(out, format='PNG')
    return out.getvalue()
