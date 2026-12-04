"""The Microsoft Store package (MSIX) of packaging/installer.py: everything but makeappx itself, which needs Windows."""

import importlib.util
import xml.etree.ElementTree as ElementTree
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
FOUNDATION = '{http://schemas.microsoft.com/appx/manifest/foundation/windows10}'


@pytest.fixture(scope='module')
def installer():
    spec = importlib.util.spec_from_file_location('packaging_installer', ROOT / 'packaging' / 'installer.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_msix_versions_have_four_numbers_ending_in_zero(installer):
    assert installer.msix_version('1.12.0') == '1.12.0.0'
    assert installer.msix_version('1.13.0rc1') == '1.13.0.0'  # Pre-releases are built, but never submitted
    assert installer.msix_version('2') == '2.0.0.0'
    with pytest.raises(SystemExit):
        installer.msix_version('dev')


def test_msix_identity_from_partner_center_or_placeholders(installer):
    assert installer.msix_identity({}) == installer.MSIX_IDENTITY_DEFAULTS
    reserved = {
        'MSIX_IDENTITY_NAME': '12345AKJ7.CANExplorer',
        'MSIX_PUBLISHER': 'CN=0A1B2C3D-0000-1111-2222-333344445555',
        'MSIX_PUBLISHER_DISPLAY_NAME': 'AKJ7',
    }
    assert installer.msix_identity(reserved) == reserved
    assert installer.msix_identity({'MSIX_IDENTITY_NAME': ''})['MSIX_IDENTITY_NAME'] == 'AKJ7.CANExplorer'


def test_msix_manifest(installer):
    identity = {
        'MSIX_IDENTITY_NAME': '12345AKJ7.CANExplorer',
        'MSIX_PUBLISHER': 'CN="Example & Co", O=Example',  # Quotes and ampersands are escaped
        'MSIX_PUBLISHER_DISPLAY_NAME': 'Example & Co',
    }
    root = ElementTree.fromstring(installer.msix_manifest('1.12.0', identity))
    element = root.find(f'{FOUNDATION}Identity')
    assert element.get('Name') == '12345AKJ7.CANExplorer' and element.get('Publisher') == identity['MSIX_PUBLISHER']
    assert element.get('Version') == '1.12.0.0' and element.get('ProcessorArchitecture') == 'x64'
    assert root.find(f'{FOUNDATION}Properties/{FOUNDATION}PublisherDisplayName').text == 'Example & Co'
    application = root.find(f'{FOUNDATION}Applications/{FOUNDATION}Application')
    assert application.get('Executable') == 'CANExplorer.exe'
    assert application.get('EntryPoint') == 'Windows.FullTrustApplication'
    manifest = installer.msix_manifest('1.12.0', identity)
    assert 'Name="runFullTrust"' in manifest and 'Alias="canexplorer.exe"' in manifest
    for image in installer.MSIX_IMAGES:  # Every image the manifest names is generated
        assert f'Assets\\{image}' in manifest


def test_msix_images_and_mapping(installer, tmp_path):
    from PyQt6.QtGui import QImage

    staging = tmp_path / 'msix'
    installer.msix_images(staging / 'Assets')
    for name, size in installer.MSIX_IMAGES.items():
        image = QImage(str(staging / 'Assets' / name))
        assert (image.width(), image.height()) == size
        assert image.pixelColor(0, 0).alpha() == 0  # Transparent around the icon
    (staging / 'AppxManifest.xml').write_text('<Package />')
    bundle = tmp_path / 'CANExplorer'
    (bundle / '_internal').mkdir(parents=True)
    (bundle / 'CANExplorer.exe').write_bytes(b'MZ')
    (bundle / '_internal' / 'python312.dll').write_bytes(b'MZ')

    lines = installer.msix_mapping(bundle, staging).splitlines()
    assert lines[0] == '[Files]'
    assert f'"{bundle / "CANExplorer.exe"}" "CANExplorer.exe"' in lines
    assert f'"{bundle / "_internal" / "python312.dll"}" "{Path("_internal") / "python312.dll"}"' in lines
    assert f'"{staging / "AppxManifest.xml"}" "AppxManifest.xml"' in lines
    assert len(lines) == 1 + 2 + 1 + len(installer.MSIX_IMAGES)


def test_windows_msix_goes_to_the_store_folder(installer, tmp_path, monkeypatch):
    """The unsigned package is kept apart from the installers, which are published on GitHub."""
    monkeypatch.setattr(installer, 'DIST', tmp_path)
    monkeypatch.setattr(installer, 'STORE_OUTPUT', tmp_path / 'store')
    monkeypatch.setattr(installer, 'app_version', lambda: '1.12.0')
    monkeypatch.setattr(installer, 'machine', lambda: 'x86_64')
    monkeypatch.setattr(installer, 'find_windows_sdk_tool', lambda name: name)
    commands = []
    monkeypatch.setattr(installer, 'run', commands.append)
    bundle = tmp_path / 'CANExplorer'
    bundle.mkdir()
    (bundle / 'CANExplorer.exe').write_bytes(b'MZ')

    target = installer.windows_msix(bundle)
    assert target == tmp_path / 'store' / 'CANExplorer-1.12.0-windows-x86_64.msix'
    assert commands == [['makeappx.exe', 'pack', '/o', '/f', tmp_path / 'msix-mapping.txt', '/p', target]]
    assert 'Version="1.12.0.0"' in (tmp_path / 'msix' / 'AppxManifest.xml').read_text()
