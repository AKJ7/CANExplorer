# Packaging

`packaging/build.py` builds a standalone bundle of the application for the current platform in `dist/`:

```bash
uv run python packaging/build.py --archive                   # PyInstaller (default)
uv run python packaging/build.py --backend nuitka --archive  # Compiled with Nuitka
uv run python packaging/build.py --backend nuitka --onefile  # Single executable (Linux, Windows)
```

| | PyInstaller | Nuitka |
|---|---|---|
| Method | Bundles the Python bytecode with an interpreter | Compiles the Python code to C and native code |
| Build time | About a minute | Tens of minutes (cached between builds) |
| Requirements | – | A C compiler: gcc/clang (Linux, with `patchelf`), Xcode command line tools (macOS), MSVC or a downloaded MinGW (Windows) |
| Output | `dist/CANExplorer/` (`.app` on macOS) | Same, or a single executable with `--onefile` |

`--archive` also zips the bundle to `dist/CANExplorer-<version>-<platform>-<arch>[-nuitka].zip`.

Both builds include the QML files, the Qt QML modules, the grammar files of ldfparser and lark, and all python-can
interface modules (which python-can imports by name at run time). CANExplorer's own interfaces are read from the
`can.interface` entry points of the installed package, so an interface registered in `pyproject.toml` is bundled
without further changes (run `uv sync` after adding one); a test compares both. The build writes `can_explorer/_build_version.py`
(removed afterwards) with the version, the commit (from git, else `GITHUB_SHA`), the build date (UTC, or
`SOURCE_DATE_EPOCH` for reproducible builds) and the backend; the About dialog, the crash report and the system
report show them (`can_explorer/build_info.py`). Nuitka also takes the version from it, as it cannot relate the
package metadata of an editable install to the package.

On Windows, `--j2534-bridge PYTHON` also builds the [J2534 bridge](../reference/interfaces.md#32-bit-drivers)
with a 32-bit Python, which needs PyInstaller, into `j2534-bridge32/` of the bundle. The release workflow creates
that Python with uv:

```bash
uv venv build/j2534-bridge-python --python cpython-3.12-windows-x86-none
uv pip install --python build/j2534-bridge-python pyinstaller
uv run python packaging/build.py --archive --j2534-bridge build/j2534-bridge-python/Scripts/python.exe
```

The release bundles contain MQTT and the USB adapters without a vendor driver (the `mqtt` and `usb` extras, synced
with `--extra mqtt --extra usb`): gs_usb, CANalyst-II and the panda through pyusb, with the libusb library of
`libusb-package` (LGPL-2.1, loaded as a shared library like python-can itself). The `drivers` extra is not bundled:
`cantact` has no build for current Python versions and `python-ics` and `nixnet` need vendor drivers anyway.

On macOS the build also compiles the MacCAN Kvaser driver for the [`kvaser_mac` interface](../reference/interfaces.md#kvaser-on-macos)
and bundles it, so users need not build or patch it themselves. `packaging/maccan.py` fetches the pinned
MacCAN-KvaserCAN 0.3.4 commit with git, applies `tools/maccan-leaf-v3.patch` (Leaf v3 support), builds
`libUVCANKVL.dylib` for arm64 and x86_64 with the Xcode command line tools and keeps it in `build/maccan/`, where it is
reused until the commit or the patch changes. The bundle gets it in `can_explorer/core/interfaces/maccan/`, with its
BSD-2-Clause license (MacCAN-KvaserCAN is dual-licensed BSD-2-Clause / GPL-3.0-or-later). The build fails if the
driver cannot be built or does not end up in the bundle; `--no-kvaser-mac` leaves it out. Run
`uv run python packaging/maccan.py` on its own to build the driver for running from source.

After building, the release workflow runs `--check-interfaces` on each bundle (see
[Command line](../reference/command-line.md#canexplorer)): it fails the job when an interface or libusb does not
load, which a build itself does not notice for modules that are only loaded by name. A bundled MacCAN driver must
load too (a wrong architecture or a broken signature fails here); elsewhere it is reported as optional. Run it on a local build with
`dist/CANExplorer/CANExplorer --check-interfaces` (`dist/CANExplorer.app/Contents/MacOS/CANExplorer` on macOS).

MF4 log files are only supported when asammdf is installed in the build environment. The release bundles are
built without it to keep them small (it adds pandas); to include it, sync with `--extra mf4` before
building.

## Snap

`snap/snapcraft.yaml` packs the PyInstaller bundle (`dist/CANExplorer`, built first) into a snap with the core22
base and the gnome extension, with strict confinement. The release workflow builds it on Ubuntu 22.04 with
`snapcore/action-build`, installs it and runs `canexplorer --help`, and for `v*` tags publishes it with
`snapcore/action-publish`: to `stable`, to `candidate` for `-rc` tags and to `beta` for other pre-releases.

Publishing needs, once:

1. The snap name: `snapcraft register canexplorer` with the Snap Store account of the project.
2. The repository secret `SNAPCRAFT_STORE_CREDENTIALS`, from
   `snapcraft export-login --snaps canexplorer --acls package_access,package_push,package_release -`.

The interfaces `can-bus` and `raw-usb` are not connected automatically; users connect them (see
[Installation](../getting-started/installation.md#snap)), or the Snap Store grants auto-connection on request.

## Installers

`packaging/installer.py` turns the bundle into the installers of the platform, in `dist/installers`:

```bash
uv run python packaging/build.py
uv run python packaging/installer.py                  # All formats of the platform
uv run python packaging/installer.py --formats deb    # Only some
```

| Platform | Format | Tool |
|---|---|---|
| Windows | `CANExplorer-<version>-windows-x86_64-setup.exe`: Inno Setup installer for the current user or all users, with start menu entry, optional desktop icon and uninstaller, in English or German | [Inno Setup 6](https://jrsoftware.org/isinfo.php) (`choco install innosetup`) |
| Windows | `dist/store/….msix`: the [Microsoft Store](#microsoft-store) package, unsigned | `makeappx` of the Windows SDK |
| Linux | `….AppImage`: runs on any distribution with glibc 2.35 or newer | `appimagetool`, downloaded to `build/` when not installed |
| Linux | `….deb`: installs to `/opt/canexplorer` with `/usr/bin/canexplorer`, a menu entry and icons | `dpkg-deb` |
| macOS | `….dmg`: the app and a link to *Applications* to drag it to | `hdiutil` |

The Windows installer keeps a fixed `AppId`, so a new version installs over the previous one. The installers are
not code signed; signing needs certificates (an Authenticode certificate for Windows, an Apple Developer ID with
notarization for macOS), which can be added to the release workflow as secrets. The Microsoft Store package needs
none: the Store signs it.

## Microsoft Store

`packaging/installer.py --formats msix` (part of the default formats on Windows) packs the bundle into an MSIX
package in `dist/store`, not `dist/installers`: it is not signed, because the Store signs packages itself when it
publishes them, so the project needs no code signing certificate for the Store. An unsigned package cannot be
installed outside the Store, and it is not attached to GitHub releases.

The package is a full-trust desktop application (`runFullTrust`) of the unchanged bundle, for Windows 10 1809 and
later, with the command line alias `canexplorer.exe` (e.g. `canexplorer --check-interfaces` in a terminal). Its
version is the application's with a fourth number 0, as the Store requires (`1.12.0` → `1.12.0.0`); its images are
scaled from the application icon. The identity comes from Partner Center (*Product identity*), through
`MSIX_IDENTITY_NAME` (`Package/Identity/Name`), `MSIX_PUBLISHER` (`Package/Identity/Publisher`, `CN=…`) and
`MSIX_PUBLISHER_DISPLAY_NAME`; without them it gets placeholders (`AKJ7.CANExplorer`, `CN=AKJ7`).

A copy installed from the Store runs inside its package (detected with `GetCurrentPackageFullName`): it never looks
for updates on GitHub, as the Store installs them ([Updates](../user-guide/updates.md#microsoft-store)).

The release workflow builds the package with the Windows installers, then signs a copy with a throwaway certificate
of the same publisher, installs it and runs `canexplorer --check-interfaces` through the alias; that copy is never
uploaded. The package itself is stored as the artifact `canexplorer-msix-<version>`. For stable `v*` tags, the job
*Submit to the Microsoft Store* hands it to Partner Center with the
[Microsoft Store CLI](https://learn.microsoft.com/windows/apps/publish/msstore-dev-cli/overview) (`msstore publish`):
a new submission from the last published one, with this package, committed for certification. Pre-releases are not
submitted. The job is skipped until Partner Center is set up, once:

1. Reserve the name in Partner Center and publish the first version by hand: upload the package of a release
   (from its `canexplorer-msix-<version>` artifact), fill in the Store listing and the age rating. The CLI only
   updates an app that is already live.
2. Repository variables (*Settings → Secrets and variables → Actions → Variables*), from Partner Center → *Product
   identity*: `MSIX_IDENTITY_NAME`, `MSIX_PUBLISHER`, `MSIX_PUBLISHER_DISPLAY_NAME`, and `MSSTORE_PRODUCT_ID` (the
   Store ID, such as `9NXXXXXXXXXX`).
3. An application in Microsoft Entra ID, added in Partner Center under *User management → Microsoft Entra
   applications* with the *Manager* role, and its credentials as repository secrets: `AZURE_AD_TENANT_ID`,
   `SELLER_ID`, `AZURE_AD_APPLICATION_CLIENT_ID` and `AZURE_AD_APPLICATION_SECRET`.

Automated submissions work for free apps only. Each one still goes through the Store's certification before it is
published; `msstore publish` replaces a draft submission pending in Partner Center.

## Icons

The application icon (`.ico` on Windows, `.icns` on macOS, `.png` on Linux) is set on the bundle and on the
window; on Linux, `--install-desktop-entry` installs a desktop menu entry with the icon (see
[Installation](../getting-started/installation.md#desktop-menu-entry-linux)). The icons, the logo in the
application and the logo and favicon of this documentation are generated from the vector logo
`docs/assets/logo.svg` by rendering it at each size. After changing the logo, run

```bash
QT_QPA_PLATFORM=offscreen uv run python tools/make_icons.py
```

It writes `packaging/icons/`, `can_explorer/gui/qt/CanExplorer/images/logo.png`, the desktop entry icons in
`can_explorer/resources/icons/` and `docs/assets/logo-transparent.png`, `icon.png`, `favicon.png` and
`logo-banner.png`.

## Continuous integration

| Workflow | Runs | Does |
|---|---|---|
| `build.yaml` | Pushes and pull requests to `develop` | Ruff (lint and format check); tests on Linux, Windows and macOS with Python 3.10 and 3.14 |
| `release.yaml` | Pushes and merges to `master`; `v*` tags; manually; pull requests changing the packaging | Builds the bundles and installers for Windows, Linux and macOS (PyInstaller, or Nuitka when started manually), checks that every interface loads in each bundle, installs each one to check that it starts, and stores them as workflow artifacts for 90 days. For `master` it publishes them to GitHub Packages (see below); for tags it publishes a GitHub release with the installers, the zip archives and `SHA256SUMS.txt` (a pre-release for tags such as `v1.0.0-rc1`) |
| `docs.yaml` | Pushes and pull requests to `develop` | Builds the documentation strictly; publishes it to GitHub Pages from `develop` |

### Installers in GitHub Packages

Every push or merge to `master` publishes the installers, the zip archives and `SHA256SUMS.txt` to GitHub Packages,
as the OCI artifact `ghcr.io/akj7/canexplorer-installers` (GitHub Packages has no registry for plain files; the
container registry stores them, and they are listed under the repository's *Packages*). Its tags:

| Tag | Points to |
|---|---|
| `latest` | The latest build of `master` |
| `<version>`, e.g. `1.0.0` | The latest build of `master` with that version in `pyproject.toml` |
| `sha-<commit>`, e.g. `sha-3d4a3b2` | The build of that commit |

Download them with [ORAS](https://oras.land/docs/installation):

```bash
oras pull ghcr.io/akj7/canexplorer-installers:latest     # Into the current directory
sha256sum -c SHA256SUMS.txt                              # Check the files
```

The package is created private on the first publish; to let anyone download it, set its visibility to public in
the package settings on GitHub (*Packages → canexplorer-installers → Package settings*). Private packages need a
login first: `oras login ghcr.io -u <user>` with a personal access token with `read:packages`.

### Releasing a version

1. Set the version in `pyproject.toml` (`uv version 1.3.0`), move the *Unreleased* entries of `CHANGELOG.md` under a
   heading for it and commit.
2. Tag the commit and push the tag: `git tag v1.3.0 && git push origin v1.3.0`.
3. The release workflow checks that the tag matches the version, builds and tests the installers on the three
   platforms and publishes the release with them.

Manual runs (*Actions → release → Run workflow*) build the installers of any branch without a release; download
them from the run's artifacts.
