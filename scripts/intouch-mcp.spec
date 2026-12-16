"""Build the standalone Windows x64 server and a SHA-256 checksum."""
import hashlib
from importlib.metadata import distribution
from pathlib import Path
import platform
import sys
import tomllib

if sys.platform != 'win32' or platform.machine().upper() != 'AMD64' or sys.maxsize <= 2**32:
    raise SystemExit('Use 64-bit Python on Windows x64.')

from PyInstaller.utils.win32 import versioninfo as vi

root = Path(SPECPATH).parent
project = tomllib.loads((root / 'pyproject.toml').read_text(encoding='utf-8'))['project']
name, version = project['name'], project['version']
if distribution(name).version != version:
    raise SystemExit('Install this checkout before building.')


def metadata_file(package):
    dist = distribution(package)
    path = next(p for p in dist.files if p.as_posix().endswith('.dist-info/METADATA'))
    return str(dist.locate_file(path)), path.parent.name


analysis = Analysis(
    [str(root / 'scripts' / 'standalone.py')],
    pathex=[str(root / 'src')],
    datas=[metadata_file(name), metadata_file('mcp'), (str(root / 'LICENSE'), '.')],
    excludes=['pytest', 'tkinter'],
)
# Hooks can collect entire dist-info folders. pip's installation records can
# contain private paths even when only METADATA was explicitly requested.
analysis.datas = [
    entry for entry in analysis.datas
    if Path(entry[0]).name not in {'direct_url.json', 'RECORD', 'INSTALLER', 'REQUESTED'}
]

file_version = tuple(map(int, version.split('.'))) + (0,)
details = {
    'FileDescription': 'InTouch MCP server',
    'FileVersion': version,
    'OriginalFilename': name + '.exe',
    'ProductName': 'InTouch MCP',
    'ProductVersion': version,
}
info = vi.VSVersionInfo(
    ffi=vi.FixedFileInfo(filevers=file_version, prodvers=file_version, fileType=1),
    kids=[
        vi.StringFileInfo([vi.StringTable('040904B0', [vi.StringStruct(k, v) for k, v in details.items()])]),
        vi.VarFileInfo([vi.VarStruct('Translation', [1033, 1200])]),
    ],
)

exe = EXE(
    PYZ(analysis.pure), analysis.scripts, analysis.binaries, analysis.datas, [],
    name=name, console=True, upx=False, version=info,
)
output = Path(exe.name)
with output.open('rb') as stream:
    digest = hashlib.file_digest(stream, 'sha256').hexdigest()
output.with_suffix('.exe.sha256').write_text(f'{digest}  {output.name}\n', encoding='ascii')
