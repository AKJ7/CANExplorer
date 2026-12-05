"""Command line signing and verification of flash images with the Security Manager's keys.

Usage:
    can-sign sign IMAGE --key ENTRY [--scheme ecdsa-sha256] [--output FILE] [--base-address HEX]
    can-sign verify IMAGE [--signature FILE] [--trusted ENTRY_OR_PEM] [--base-address HEX]

ENTRY is a TLS client certificate of the key store or 'profile:<name>' (a PKCS#11 token, a key server or an add-on).
The key store is unlocked with CANEXPLORER_KEYSTORE_PASSWORD, or the password is asked for.
Exit status: 0 signed / verified, 1 refused or failed.
"""

import argparse
import getpass
import sys

from can_explorer.core.diagnostics.flashing import ImageError, load_image
from can_explorer.core.security import image_signing, keystore


def _store(unlock: bool) -> keystore.KeyStore:
    store = keystore.default_store()
    if unlock and store.exists and not store.unlock_from_environment():
        store.unlock(getpass.getpass(f'Password of the key store {store.path}: '))
    return store


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog='can-sign', description='Sign and verify flash images.')
    commands = parser.add_subparsers(dest='command', required=True)
    sign = commands.add_parser('sign', help='sign an image (writes a detached .sig.json file)')
    sign.add_argument('image')
    sign.add_argument('--key', required=True, help='key store client certificate, or profile:<name>')
    sign.add_argument('--scheme', default='ecdsa-sha256', choices=image_signing.SCHEMES)
    sign.add_argument('--output', help='signature file (default: IMAGE.sig.json)')
    sign.add_argument('--base-address', default='0', help='hex address of a binary image')
    verify = commands.add_parser('verify', help="check an image's signature")
    verify.add_argument('image')
    verify.add_argument('--signature', help='signature file (default: IMAGE.sig.json)')
    verify.add_argument('--trusted', default='', help='trusted certificates: a key store entry or a PEM file')
    verify.add_argument('--base-address', default='0', help='hex address of a binary image')
    args = parser.parse_args(argv)
    try:
        image = load_image(args.image, int(args.base_address, 16))
        if args.command == 'sign':
            signer, certificate, description = image_signing.signer_from(_store(True), args.key)
            signed = image_signing.sign_image(image, signer, args.scheme, certificate, description)
            path = signed.save(args.output or f'{args.image}{image_signing.SUFFIX}')
            print(f'Signed {args.image} ({args.scheme}, digest {signed.digest.hex()}): {path}')
            return 0
        signed = image_signing.ImageSignature.load(args.signature or f'{args.image}{image_signing.SUFFIX}')
        result = image_signing.verify_image(image, signed, image_signing.trusted_from(_store(False), args.trusted))
    except (ImageError, image_signing.ImageSigningError, keystore.KeyStoreError, ValueError, OSError) as e:
        print(f'error: {e}', file=sys.stderr)
        return 1
    who = f' by {result.subject}' if result.subject else ''
    if result.ok:
        print(f'Signature OK{who}' + (f' ({result.reason})' if result.reason else ''))
        return 0
    print(f'Signature REFUSED{who}: {result.reason}', file=sys.stderr)
    return 1


if __name__ == '__main__':
    sys.exit(main())
