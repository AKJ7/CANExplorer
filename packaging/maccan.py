"""Build the patched MacCAN Kvaser driver for macOS from its pinned source revision."""

import hashlib
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPOSITORY = 'https://github.com/mac-can/KvaserCAN-Library.git'
COMMIT = 'b45a0d8fa091493ea7cecb5a295042bf8ac103d4'
VERSION = '0.3.4'
PATCH = ROOT / 'tools' / 'maccan-leaf-v3.patch'
LICENSE = 'LICENSE.BSD-2-Clause'
BUNDLE_FOLDER = 'can_explorer/core/interfaces/maccan'


def _run(arguments: list[str], cwd: Path) -> None:
    subprocess.run(arguments, cwd=cwd, check=True)


def build_maccan(output: Path = ROOT / 'build' / 'maccan') -> Path:
    """Return the universal dylib, rebuilding when its source revision or patch changes."""
    if sys.platform != 'darwin':
        raise SystemExit('Building MacCAN requires macOS')
    output.mkdir(parents=True, exist_ok=True)
    library = output / 'libUVCANKVL.dylib'
    stamp = output / 'build-id'
    build_id = f'{COMMIT}:{hashlib.sha256(PATCH.read_bytes()).hexdigest()}'
    if library.is_file() and (output / LICENSE).is_file() and stamp.is_file() and stamp.read_text() == build_id:
        return library

    for tool in ('git', 'make', 'clang'):
        if not shutil.which(tool):
            raise SystemExit(f'Building MacCAN requires {tool} (install the Xcode command line tools)')
    with tempfile.TemporaryDirectory(dir=output) as directory:
        source = Path(directory)
        _run(['git', 'init', '--quiet'], source)
        _run(['git', 'fetch', '--quiet', '--depth', '1', REPOSITORY, COMMIT], source)
        _run(['git', 'checkout', '--quiet', '--detach', 'FETCH_HEAD'], source)
        _run(['git', 'apply', str(PATCH)], source)
        _run(['make', 'build_no'], source)
        _run(['make', '-C', 'Libraries/CANAPI', 'BINARY=UNIVERSAL'], source)
        built = source / 'Libraries' / 'CANAPI' / f'libUVCANKVL.{VERSION}.dylib'
        stamp.unlink(missing_ok=True)
        (source / LICENSE).replace(output / LICENSE)
        built.replace(library)
        stamp.write_text(build_id)
    return library


if __name__ == '__main__':
    print(build_maccan())
