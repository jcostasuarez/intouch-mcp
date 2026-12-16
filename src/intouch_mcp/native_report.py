"""Verify WindowMaker print-to-file artifacts without launching InTouch."""
from __future__ import annotations

import html
from pathlib import Path
import re
import struct
from urllib.parse import unquote
import zlib

from . import windows as wnd
from .common import has_links


def _verify_pixels(compressed: bytearray, row_size: int, height: int) -> None:
    """Check the complete raster stream without allocating a decoded bitmap."""
    stream = zlib.decompressobj()
    offset = 0
    for start in range(0, len(compressed), 65536):
        pending = compressed[start:start + 65536]
        while pending:
            block = stream.decompress(pending, 65536)
            if stream.unused_data or offset + len(block) > row_size * height:
                raise ValueError('Unexpected trailing pixel data')
            # Each non-interlaced scanline starts with a filter byte.
            if any(value > 4 for value in block[(-offset) % row_size::row_size]):
                raise ValueError('Invalid PNG row filter')
            offset += len(block)
            pending = stream.unconsumed_tail
    if not stream.eof or offset != row_size * height:
        raise ValueError('Incomplete PNG raster')


def png_size(path: Path) -> tuple[int, int]:
    """Validate the non-interlaced PNG format produced by the native exporter."""
    try:
        with path.open('rb') as f:
            if f.read(8) != b'\x89PNG\r\n\x1a\n':
                raise ValueError('Bad signature')
            width = height = row_size = 0
            palette = False
            pixels = bytearray()
            while True:
                header = f.read(8)
                if len(header) != 8:
                    raise ValueError('Missing chunk or IEND')
                size, kind = struct.unpack('>I4s', header)
                if size > 128 * 1024 * 1024 or f.tell() + size + 4 > path.stat().st_size:
                    raise ValueError('Invalid PNG chunk size')
                data = f.read(size)
                crc = f.read(4)
                if len(data) != size or crc != struct.pack('>I', zlib.crc32(data, zlib.crc32(kind))):
                    raise ValueError('Invalid PNG CRC')
                if kind == b'IHDR':
                    if width or size != 13:
                        raise ValueError('Invalid PNG header')
                    width, height, depth, color, comp, method, interlace = struct.unpack('>IIBBBBB', data)
                    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(color)
                    depths = {0: (1, 2, 4, 8, 16), 3: (1, 2, 4, 8)}.get(color, (8, 16))
                    if not channels or depth not in depths or comp or method or interlace:
                        raise ValueError('Unsupported PNG format')
                    row_size = 1 + (width * channels * depth + 7) // 8
                    if not width or not height or row_size * height > 512 * 1024 * 1024:
                        raise ValueError('Invalid or oversized PNG dimensions')
                elif not width:
                    raise ValueError('Missing IHDR')
                elif kind == b'PLTE':
                    if palette or pixels or not 0 < size <= 768 or size % 3 or color in (0, 4):
                        raise ValueError('Invalid palette')
                    palette = True
                elif kind == b'IDAT':
                    if len(pixels) + size > 512 * 1024 * 1024:
                        raise ValueError('Oversized PNG data')
                    pixels.extend(data)
                elif kind == b'IEND':
                    if size or f.read(1) or not pixels or (color == 3 and not palette):
                        raise ValueError('Incomplete or malformed PNG')
                    _verify_pixels(pixels, row_size, height)
                    return width, height
                elif not kind[0] & 0x20:
                    raise ValueError('Unknown critical PNG chunk')
    except (ValueError, zlib.error) as exc:
        raise ValueError(f'Invalid PNG {path.name}: {exc}') from exc


def check_exit(code: int | None, *, recovered: bool = False) -> None:
    # After a server restart only the output files can be verified.
    if code is None and recovered:
        return
    if type(code) is not int:
        raise ValueError('Missing WindowMaker report exit code')
    if code:
        raise ValueError(f'WindowMaker report failed (0x{code & 0xFFFFFFFF:08X}). '
                         'Check the Windows Application log and ArchestrA Logger.')


def _read_fragment(path: Path) -> tuple[bytes, str]:
    # WindowMaker 17.3 terminates both kinds of print fragment with two line breaks.
    # Even a complete fragment has no </html> tag.
    if not path.is_file():
        raise ValueError(f'Missing WindowMaker report page {path.name}')
    raw = path.read_bytes()
    text = wnd.decode_report(raw).replace('\x00', '').rstrip()
    if not re.search(r'<br\s*/?>\s*<br\s*/?>\Z', text[-256:], re.I):
        raise ValueError(f'Incomplete WindowMaker report page {path.name}')
    return raw, text


def _check_application(path: Path) -> None:
    _, text = _read_fragment(path)
    if not re.search(r'\bDatabase(?:\s|&nbsp;?)+Report\b', text, re.I):
        raise ValueError('Missing database section in WindowMaker application page')


def verify_output(report: Path, expected: list[str] | None = None) -> dict[str, str]:
    """Validate the complete application index, window pages and their referenced PNGs."""
    index = report / 'appinfo.txt'
    if not report.is_dir() or has_links(report) or not index.is_file():
        raise ValueError('Missing or unsafe WindowMaker report directory or index')
    pages = wnd.report_windows(index.read_bytes(), native=True)
    if not pages:
        raise ValueError('WindowMaker produced no window report')
    if expected is not None and sorted(t.casefold() for t in pages) != sorted(t.casefold() for t in expected):
        raise ValueError('WindowMaker report titles do not match the saved window index')
    _check_application(report / 'application.html')
    for title, name in pages.items():
        page = report / name
        image = page.with_suffix('.png')
        if not page.is_file() or not image.is_file():
            raise ValueError(f'Missing WindowMaker report page or PNG for {title!r}')
        raw, text = _read_fragment(page)
        images = re.findall(r'''<img\b[^>]*?\s+src\s*=\s*["']([^"']+)["']''', text, re.I)
        reference = html.unescape(images[0]) if len(images) == 1 else ''
        if reference != image.name and unquote(reference) != image.name:
            raise ValueError(f'Wrong or missing PNG reference in {name}')
        footer = f'Database entries used in "{title}"'
        if not any(line.strip().casefold() == footer.casefold() for line in wnd.report_lines(raw)):
            raise ValueError(f'Missing or mismatched WindowMaker report footer for {title!r}')
        png_size(image)
    return pages
