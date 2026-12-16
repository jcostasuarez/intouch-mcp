"""Synthetic, complete fragments of a native print-to-file export."""
import struct
import zlib


def chunk(kind, payload):
    return struct.pack('>I', len(payload)) + kind + payload + struct.pack('>I', zlib.crc32(kind + payload))


def tiny_png(*, raster=b'\x00\x10\x20\x30', width=1, height=1, trailer=b''):
    header = struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0)
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', header)
            + chunk(b'IDAT', zlib.compress(raster) + trailer) + chunk(b'IEND', b''))


APP_LINK = '<a href="application.html">Application</a>'
APP_BODY = 'Database &nbsp Report<br>Tag definitions\r\n<br>\r\n<br>'


def save_page(folder, name, body):
    (folder / 'application.html').write_bytes(APP_BODY.encode())
    (folder / f'{name}.html').write_text(
        f'<html><body><img src="{name}.png"><br>{body}<br>Database entries used in "{name}"<br><br>',
        encoding='utf-8',
    )
    (folder / f'{name}.png').write_bytes(tiny_png())
