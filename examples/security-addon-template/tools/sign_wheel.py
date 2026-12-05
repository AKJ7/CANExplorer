"""Sign a built wheel for CANExplorer's add-on provenance check: adds RECORD.jws to its .dist-info.

    python tools/sign_wheel.py dist/example_security_addon-1.0.0-py3-none-any.whl signer-key.pem "Example Automotive"

The key is an Ed25519 or ECDSA P-256 private key (PEM, unencrypted, or give its password in ADDON_KEY_PASSWORD).
Users trust the matching public key in the Security Manager (Add → Add-on signer). RECORD.jws is the name the wheel
format reserves for RECORD signatures, so the signature does not need to be listed in RECORD.
"""

import os
import sys
import zipfile
from pathlib import Path

from cryptography.hazmat.primitives import serialization

from can_explorer.core.security.security_addon import SIGNATURE_FILE, sign_manifest


def main(wheel: str, key_file: str, signer: str = '') -> None:
    password = os.environ.get('ADDON_KEY_PASSWORD')
    key = serialization.load_pem_private_key(Path(key_file).read_bytes(), password.encode() if password else None)
    with zipfile.ZipFile(wheel) as archive:
        record = next(name for name in archive.namelist() if name.endswith('.dist-info/RECORD'))
        if record.replace('RECORD', SIGNATURE_FILE) in archive.namelist():
            sys.exit(f'{wheel} is signed already')
        token = sign_manifest(key, archive.read(record).decode('utf-8'), signer)
    with zipfile.ZipFile(wheel, 'a', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(record.replace('RECORD', SIGNATURE_FILE), token + '\n')
    print(f'Signed {wheel}')


if __name__ == '__main__':
    main(*sys.argv[1:4])
