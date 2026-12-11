"""The security manager: the key store, and the SecOC, TLS and IPsec/MACsec users of its keys.

One per application (`connectionManager.security`). It hands out what the other tools need — a SecOC verifier per
connection, a packet decryptor for the Ethernet capture, a TLS context for DoIP — and tells them when the keys
change (`keys_changed`), e.g. on unlocking. Secrets never leave Python: QML sees entry metadata only.
"""

import asyncio
import dataclasses
import json
import ssl
import weakref
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from PyQt6.QtCore import QObject, QSettings, QUrl, pyqtProperty, pyqtSignal, pyqtSlot

from can_explorer.core.security import (
    audit,
    keychain,
    keystore,
    oauth,
    freshness,
    offline_tickets,
    security_addon,
    security_policy,
    security_profiles,
    test_pki,
)
from can_explorer.core.app import plugins
from can_explorer.core.diagnostics import oem_tokens
from can_explorer.core.security import key_server_io
from can_explorer.core.security.audit import AuditLog
from can_explorer.core.databases.decoding import FrameDecoder
from can_explorer.core.security.keystore import KeyStore, KeyStoreError, parse_hex
from can_explorer.core.security.packet_decryption import PacketDecryptor
from can_explorer.core.security.pkcs11 import Pkcs11Profile
from can_explorer.core.security.secoc_check import (
    ALGORITHMS,
    ChainedSecOcKeys,
    CounterFreshness,
    FreshnessManager,
    KeyStoreSecOcKeys,
    SecOcError,
    SecOcVerifier,
    TripResetConfig,
    TripResetFreshness,
    load_freshness_script,
)
from can_explorer.core.security.tls import client_context
from can_explorer.sys.log_handler import get_logger

logger = get_logger(__name__)

PURPOSE_NAMES = {
    keystore.SECOC: 'SecOC key',
    keystore.TLS_CLIENT: 'TLS client certificate',
    keystore.TLS_CA: 'Trusted TLS certificates',
    keystore.CRL: 'Revocation list',
    keystore.IPSEC: 'IPsec ESP association',
    keystore.MACSEC: 'MACsec association',
    keystore.SEED_KEY: 'Seed/key algorithm',
    keystore.AUTH_KEY: 'UDS authentication key',
    keystore.SECURED_DATA_KEY: 'UDS secured data key',
    keystore.PKCS11: 'PKCS#11 token key',
    keystore.KEY_SERVER: 'Key server',
    keystore.OEM_TOKEN: 'OEM credentials',
    keystore.OFFLINE_TICKET: 'Offline ticket',
    keystore.SHE_KEY: 'SHE key',
    keystore.ADDON_SIGNER: 'Add-on signer',
}


def parse_masters(text: str) -> Dict[str, List[str]]:
    """'SyncA: Pdu1, Pdu2; SyncB: Pdu3' (or one master per line) -> {sync PDU: [PDUs]}."""
    masters: Dict[str, List[str]] = {}
    for part in text.replace('\n', ';').split(';'):
        if not part.strip():
            continue
        sync_pdu, separator, pdus = part.partition(':')
        if not separator or not sync_pdu.strip():
            raise SecOcError(f'{part.strip()!r}: write the synchronisation PDU, a colon and its PDUs')
        masters[sync_pdu.strip()] = [pdu.strip() for pdu in pdus.split(',') if pdu.strip()]
    return masters


def format_masters(masters: Dict[str, List[str]]) -> str:
    return '; '.join(f'{sync_pdu}: {", ".join(pdus)}' for sync_pdu, pdus in masters.items())


def _local_path(url: QUrl | str) -> Path:
    if isinstance(url, QUrl):
        return Path(url.toLocalFile() if url.isLocalFile() else url.toString())
    return Path(url)


def _details(info: keystore.KeyInfo) -> str:
    params = info.params
    if info.purpose == keystore.SECOC:
        algorithm = params.get('algorithm') or 'algorithm from the ARXML'
        return f'for {params.get("scope", "*")} · {algorithm}'
    if info.purpose in (keystore.TLS_CLIENT, keystore.TLS_CA):
        count = int(params.get('count', '1'))
        extra = f' (+{count - 1} more)' if count > 1 else ''
        state = 'expired' if keystore.expired(info) else 'expires'
        return f'{params.get("subject", "")}{extra} · {state} {params.get("expires", "")[:10]}'
    if info.purpose == keystore.IPSEC:
        protocol = params.get('protocol', 'esp')
        if protocol == 'ah':
            text = f'AH SPI {params.get("spi")} · {params.get("integrity")}'
        else:
            integrity = '' if params.get('integrity') == 'none' else f' + {params.get("integrity")}'
            icv = f' ({params["icv"]}-byte ICV)' if params.get('icv') else ''
            text = f'SPI {params.get("spi")} · {params.get("encryption")}{icv}{integrity}'
        return text + (' · ESN' if params.get('esn') == 'yes' else '')
    if info.purpose == keystore.MACSEC:
        ssci = f' · SSCI {params["ssci"]}' if params.get('ssci') else ''
        return f'SCI {params.get("sci") or "any"} · {params.get("cipher")}{ssci}'
    if info.purpose == keystore.CRL:
        next_update = params.get('next_update', '')[:10]
        return f'{params.get("issuer", "")} · {params.get("revoked", "0")} revoked' + (
            f' · next update {next_update}' if next_update else ''
        )
    if info.purpose == keystore.KEY_SERVER:
        trusted = params.get('trusted')
        auth = {'client-credentials': ' · OAuth client', 'device': ' · OAuth sign-in'}.get(params.get('auth', ''), '')
        return params.get('url', '') + auth + (f' · checked against {trusted}' if trusted else '')
    if info.purpose == keystore.PKCS11:
        return f'{params.get("key", "")} on {params.get("token", "")}'
    if info.purpose == keystore.AUTH_KEY:
        return f'challenge-response · {params.get("mac", "")}'
    if info.purpose == keystore.SECURED_DATA_KEY:
        return f'secured data transmission (0x84) · {params.get("mac", "")}'
    if info.purpose == keystore.SEED_KEY:
        return f'compute_key from {params.get("file") or "a script"}'
    if info.purpose == keystore.SHE_KEY:
        uid = params.get('uid') or 'any UID'
        return f'slot {params.get("slot", "")} · {uid} · counter {params.get("counter", "0")}'
    if info.purpose == keystore.ADDON_SIGNER:
        return 'trusted to sign security add-ons'
    if info.purpose == keystore.OFFLINE_TICKET:
        uses = f' · {params.get("uses", "0")} of {params["max_uses"]} uses' if params.get('max_uses') else ''
        return f'from {params.get("server", "")} · valid until {params.get("valid_until", "")[:16]}{uses}'
    if info.purpose == keystore.OEM_TOKEN:
        oem = params.get('oem')
        return f'provider {params.get("provider", "")}' + (f' · {oem}' if oem else '')
    return ''


class SecurityController(QObject):
    changed = pyqtSignal()  # The store's state or entries
    keys_changed = pyqtSignal()  # What the keys decrypt or verify may have changed: re-check, re-decode
    notice = pyqtSignal(str)  # Something to tell the user, e.g. a certificate about to expire

    def __init__(
        self,
        store: Optional[KeyStore] = None,
        settings: Optional[QSettings] = None,
        parent: Optional[QObject] = None,
    ):
        super().__init__(parent)
        self._settings = settings
        self.store = store if store is not None else KeyStore()
        keystore.set_default_store(self.store)  # Seed/key algorithms are looked up here (core/uds.load_key_source)
        self._announced: set = set()  # Expiry notices given, (entry, expired)
        self.profiles = security_profiles.ProfileRegistry()
        security_profiles.set_registry(self.profiles)  # Key sources 'profile:<name>' are looked up here
        # SecOC keys: the security profiles first (e.g. a key server), then the key store
        self.secoc_keys = ChainedSecOcKeys(self.profiles, KeyStoreSecOcKeys(self.store))
        self.tickets = offline_tickets.TicketWallet(self.store)
        self._offline: Dict[str, Any] = {}  # The offline preparation in progress or done, for QML
        self._freshness_script = ''
        self._trip_reset: Optional[TripResetConfig] = None  # The AUTOSAR trip/reset freshness counters, when chosen
        self._masters: Dict[str, List[str]] = {}  # Multi-master method: sync PDU -> the PDUs that master manages
        self._complete: Optional[freshness.CompleteFreshnessConfig] = None  # Complete FV (Annex A §11.5), when chosen
        self._assignments: Dict[str, str] = {}  # PDU -> the name of its own freshness manager
        self.freshness_registry = freshness.REGISTRY
        self._load_freshness()
        self._decoders: 'weakref.WeakSet[FrameDecoder]' = weakref.WeakSet()
        self._error = ''
        try:
            if self.store.unlock_from_environment():
                logger.info('Unlocked the key store with CANEXPLORER_KEYSTORE_PASSWORD')
        except KeyStoreError as e:
            logger.warning(f'Key store: {e}')
        self.audit_log = AuditLog(audit.log_path_for(self.store.path), self._audit_key)
        # The security event rows for signed reports; the connection manager supplies those of its views
        self.report_events: Callable[[], List[Dict[str, Any]]] = lambda: []
        audit.set_log(self.audit_log)
        self._unlock_from_keychain()
        self.keys_changed.connect(self.secoc_keys.invalidate)
        self._token_sources: Dict[
            str, Any
        ] = {}  # Key server name -> (settings, oauth.TokenSource), kept across refreshes
        self._sign_in: Dict[str, Any] = {}  # The device sign-in in progress, for QML
        self.keys_changed.connect(self._refresh_key_servers)
        for loaded in security_profiles.entry_point_profiles():
            self.profiles.add(loaded)
        self._oem_tokens = oem_tokens.ProviderRegistry()
        oem_tokens.set_registry(self._oem_tokens)  # OEM token providers are looked up here
        self._oem_tokens.load_entry_points()
        self.addons: List[security_addon.LoadedAddon] = []
        self.refused_addons: List[security_addon.Refused] = []
        self._load_addons()
        # Plugins may carry security add-ons (PluginContext.add_security_addon): reload when they come or go
        plugins.SECURITY_ADDONS.on_change(self._plugin_addons_changed)
        for path in self._saved_profile_files():
            self._load_profile_file(path)
        self._refresh_key_servers()

    def _keys_changed(self) -> None:
        self.changed.emit()
        self.keys_changed.emit()
        self.check_expiry()

    def check_expiry(self) -> List[str]:
        """Announce (`notice`) certificates that expired or expire within EXPIRY_WARNING_DAYS, once each."""
        try:
            entries = self.store.entries()
        except KeyStoreError:
            return []
        messages = []
        for info in entries:
            days = keystore.expires_in_days(info)
            if days is None or days > keystore.EXPIRY_WARNING_DAYS:
                continue
            state = (info.name, days < 0)
            if state in self._announced:
                continue
            self._announced.add(state)
            kind = PURPOSE_NAMES.get(info.purpose, info.purpose)
            if days < 0:
                text = f'{kind} {info.name!r} has expired ({info.params.get("expires", "")[:10]})'
            else:
                text = (
                    f'{kind} {info.name!r} expires in {max(0, int(days))} days ({info.params.get("expires", "")[:10]})'
                )
            messages.append(text)
            self.notice.emit(text)
        for ticket in self.tickets.expiring():
            state = (ticket['entry'], 'ticket')
            if state in self._announced:
                continue
            self._announced.add(state)
            text = f'The offline ticket of {ticket["server"]} expires {ticket["valid_until"][:16]} (UTC)'
            messages.append(text)
            self.notice.emit(text)
        return messages

    def _run(self, action, audit_action: str = '', **details) -> str:
        """Run a store action, and record it in the audit log; returns its error, or ''."""
        try:
            action()
        except (KeyStoreError, OSError, ValueError) as e:
            if audit_action:
                audit.record(f'{audit_action} failed', error=str(e), **details)
            return str(e)
        if audit_action:
            audit.record(audit_action, **details)
        self._keys_changed()
        return ''

    # State

    @pyqtProperty(str, constant=True)
    def path(self) -> str:
        return str(self.store.path)

    @pyqtProperty(bool, notify=changed)
    def exists(self) -> bool:
        return self.store.exists

    @pyqtProperty(bool, notify=changed)
    def unlocked(self) -> bool:
        return self.store.unlocked

    @pyqtProperty('QVariantList', notify=changed)
    def entries(self) -> List[Dict[str, Any]]:
        """Entry metadata for the list (no secrets): name, purpose, kind (readable), details, expired."""
        try:
            entries = self.store.entries()
        except KeyStoreError as e:
            return [{'name': '', 'purpose': '', 'kind': '', 'details': str(e), 'expired': False}]
        return [
            {
                'name': info.name,
                'purpose': info.purpose,
                'kind': PURPOSE_NAMES.get(info.purpose, info.purpose),
                'details': _details(info),
                'expired': keystore.expired(info),
            }
            for info in sorted(entries, key=lambda info: (keystore.PURPOSES.index(info.purpose), info.name.lower()))
        ]

    @pyqtProperty('QStringList', constant=True)
    def secoc_algorithms(self) -> List[str]:
        return list(ALGORITHMS)

    @pyqtProperty('QStringList', constant=True)
    def auth_key_macs(self) -> List[str]:
        return list(keystore.AUTH_KEY_MACS)

    @pyqtProperty('QStringList', constant=True)
    def esp_encryptions(self) -> List[str]:
        return list(keystore.ESP_ENCRYPTIONS)

    @pyqtProperty('QStringList', constant=True)
    def esp_integrities(self) -> List[str]:
        return list(keystore.ESP_INTEGRITIES)

    # Password

    @pyqtSlot(str, str, result=str)
    def create(self, password: str, repeated: str) -> str:
        if password != repeated:
            return 'The passwords differ'
        return self._run(lambda: self.store.create(password), 'create key store')

    @pyqtSlot(str, result=str)
    def unlock(self, password: str) -> str:
        return self._run(lambda: self.store.unlock(password), 'unlock')

    @pyqtSlot(str, bool, result=str)
    def unlock_and_remember(self, password: str, remember: bool) -> str:
        """Unlock, and keep the password in the OS keychain (or forget a kept one) so later starts unlock."""
        error = self.unlock(password)
        if error:
            return error
        try:
            if remember:
                keychain.remember(self.store.path, password)
                audit.record('password kept in the keychain')
            else:
                keychain.forget(self.store.path)
        except keychain.KeychainError as e:
            return str(e)
        self.changed.emit()
        return ''

    def _unlock_from_keychain(self) -> None:
        if self.store.unlocked or not self.store.exists:
            return
        password = keychain.recall(self.store.path)
        if password is None:
            return
        try:
            self.store.unlock(password)
            logger.info('Unlocked the key store with the password kept in the keychain')
            audit.record('unlock with the keychain')
        except KeyStoreError as e:  # Changed elsewhere: forget the stale password
            logger.warning(f'The password kept in the keychain does not unlock the key store: {e}')
            keychain.forget(self.store.path)

    def _audit_key(self) -> Optional[bytes]:
        try:
            return self.store.audit_key()
        except KeyStoreError:
            return None

    @pyqtProperty('QVariantList', notify=changed)
    def audit_records(self) -> List[Dict[str, Any]]:
        """The latest audit records, newest first: time, action and details as text."""
        rows = []
        for record in reversed(self.audit_log.records(limit=200)):
            details = ', '.join(f'{key}={value}' for key, value in record.get('details', {}).items())
            rows.append(
                {
                    'time': record.get('time', ''),
                    'action': record.get('action', ''),
                    'details': details,
                    'signed': bool(record.get('signed')),
                }
            )
        return rows

    @pyqtSlot()
    def refresh(self):
        """Re-read what changes outside the controller (the audit log grows as keys are used)."""
        self.changed.emit()

    @pyqtSlot(result=str)
    def verify_audit(self) -> str:
        return self.audit_log.verify(self._audit_key()).describe()

    @pyqtSlot(QUrl, result=str)
    def export_audit(self, url: QUrl) -> str:
        path = _local_path(url)
        try:
            path.write_bytes(self.audit_log.path.read_bytes() if self.audit_log.path.is_file() else b'')
        except OSError as e:
            return f'Could not write {path.name}: {e}'
        return f'Exported the audit log to {path.name}'

    @pyqtProperty('QStringList', constant=True)
    def report_schemes(self) -> List[str]:
        """Signature schemes for signed reports (and images): ML-DSA where the runtime has it."""
        from can_explorer.core.security import image_signing

        return list(image_signing.SCHEMES)

    @pyqtSlot(QUrl, str, str, result=str)
    def export_report(self, url: QUrl, signer: str, scheme: str) -> str:
        """Write a signed security report (core/security/compliance_report.py): the audit log, the security events
        of every connection and the Ethernet view, signed with `signer` (a client certificate entry or
        'profile:<name>'). A readable .html view is written next to the JSON document. Returns a status text."""
        from can_explorer.core.security import compliance_report, image_signing

        path = _local_path(url)
        if path.suffix.lower() != '.json':
            path = path.with_suffix('.json')
        try:
            sign, certificate, description = image_signing.signer_from(self.store, signer)
            report = compliance_report.build(self.audit_log, self._audit_key(), events=self.report_events())
            document = compliance_report.sign(report, sign, scheme, certificate, description)
            compliance_report.save(document, path)
            compliance_report.save(document, path.with_suffix('.html'))
        except (image_signing.ImageSigningError, compliance_report.ReportError, KeyStoreError, OSError) as e:
            return f'Could not write the report: {e}'
        except Exception as e:  # noqa: BLE001 - a signer (token, key server, add-on) failing in its own way
            return f'Could not sign the report: {e}'
        return f'Wrote the signed report {path.name} and its view {path.with_suffix(".html").name}'

    @pyqtProperty(bool, constant=True)
    def keychain_available(self) -> bool:
        return keychain.available()

    @pyqtProperty(bool, notify=changed)
    def remembered(self) -> bool:
        """Whether the OS keychain keeps the password of this key store."""
        return keychain.recall(self.store.path) is not None

    @pyqtSlot()
    def forget_password(self):
        keychain.forget(self.store.path)
        audit.record('password removed from the keychain')
        self.changed.emit()

    @pyqtSlot()
    def lock(self):
        audit.record('locked')
        self.store.lock()
        self._keys_changed()

    @pyqtSlot(str, str, str, result=str)
    def change_password(self, old: str, new: str, repeated: str) -> str:
        if new != repeated:
            return 'The new passwords differ'
        remembered = keychain.recall(self.store.path) is not None
        error = self._run(lambda: self.store.change_password(old, new), 'change password')
        if not error and remembered:
            try:
                keychain.remember(self.store.path, new)  # Keep the kept password current
            except keychain.KeychainError as e:
                return str(e)
        return error

    # Moving entries between computers

    @pyqtSlot(QUrl, 'QStringList', str, str, result=str)
    def export_entries(self, url: QUrl, names: List[str], passphrase: str, repeated: str) -> str:
        """Export entries to a bundle file encrypted with its own passphrase. Returns an error, or ''."""
        if passphrase != repeated:
            return 'The passphrases differ'
        try:
            self.store.export_bundle(_local_path(url), list(names), passphrase)
        except (KeyStoreError, OSError) as e:
            return str(e)
        audit.record('entries exported', entries=list(names), file=str(_local_path(url)))
        return ''

    @pyqtSlot(QUrl, str, bool, result='QVariantMap')
    def import_entries(self, url: QUrl, passphrase: str, replace: bool) -> Dict[str, Any]:
        """Import the entries of a bundle: {error, imported, skipped} (names)."""
        try:
            imported, skipped = self.store.import_bundle(_local_path(url), passphrase, replace)
        except (KeyStoreError, OSError) as e:
            return {'error': str(e), 'imported': [], 'skipped': []}
        audit.record('entries imported', entries=imported, kept=skipped, file=str(_local_path(url)))
        self._keys_changed()
        return {'error': '', 'imported': imported, 'skipped': skipped}

    # Test certificates

    @pyqtProperty('QStringList', constant=True)
    def test_key_types(self) -> List[str]:
        return list(test_pki.KEY_TYPES)

    @pyqtSlot('QVariantMap', result=str)
    def create_test_pki(self, options: Dict[str, Any]) -> str:
        """Options: prefix, key_type, days, addresses (comma separated), directory (URL, optional). Returns an error."""
        try:
            directory = options.get('directory')
            directory_path = _local_path(directory) if directory and str(QUrl(directory).toString()) else None
            addresses = [part.strip() for part in str(options.get('addresses') or '').split(',') if part.strip()]
            test_pki.create_test_pki(
                self.store,
                str(options.get('prefix') or 'Test'),
                str(options.get('key_type') or 'ec-p256'),
                int(options.get('days') or 365),
                addresses,
                directory_path,
            )
        except (test_pki.TestPkiError, KeyStoreError, OSError, ValueError) as e:
            return str(e)
        audit.record('test certificates created', prefix=str(options.get('prefix') or 'Test'))
        self._keys_changed()
        return ''

    # Entries

    @pyqtSlot(str, result=str)
    def remove(self, name: str) -> str:
        return self._run(lambda: self.store.remove(name), 'remove entry', entry=name)

    @pyqtSlot(str, str, str, str, result=str)
    def add_secoc_key(self, name: str, key_hex: str, scope: str, algorithm: str) -> str:
        return self._run(
            lambda: self.store.add_secoc_key(name, parse_hex(key_hex), scope, algorithm), 'add entry', entry=name
        )

    @pyqtSlot(str, QUrl, QUrl, str, result=str)
    def add_tls_client(self, name: str, certificate: QUrl, private_key: QUrl, key_password: str) -> str:
        """A certificate with its private key: PEM files, or one PKCS#12 file (.p12/.pfx, the key password being its
        password) as `certificate` with an empty `private_key`."""
        if _local_path(certificate).suffix.lower() in ('.p12', '.pfx') or private_key.isEmpty():
            return self._run(
                lambda: self.store.add_tls_client_pkcs12(name, _local_path(certificate).read_bytes(), key_password),
                'add entry',
                entry=name,
            )

        def add():
            self.store.add_tls_client(
                name,
                _local_path(certificate).read_bytes(),
                _local_path(private_key).read_bytes(),
                key_password.encode('utf-8') if key_password else None,
            )

        return self._run(add, 'add entry', entry=name)

    @pyqtSlot(str, QUrl, result=str)
    def add_crl(self, name: str, crl: QUrl) -> str:
        return self._run(lambda: self.store.add_crl(name, _local_path(crl).read_bytes()), 'add entry', entry=name)

    @pyqtSlot(str, QUrl, result=str)
    def add_tls_ca(self, name: str, certificates: QUrl) -> str:
        return self._run(
            lambda: self.store.add_tls_ca(name, _local_path(certificates).read_bytes()), 'add entry', entry=name
        )

    @pyqtSlot(str, str, str, str, str, str, str, bool, int, result=str)
    def add_ipsec_sa(
        self,
        name: str,
        spi: str,
        encryption: str,
        encryption_key: str,
        integrity: str,
        integrity_key: str,
        protocol: str = 'esp',
        esn: bool = False,
        icv_length: int = 16,
    ) -> str:
        def add():
            try:
                spi_value = int(spi.strip(), 16)
            except ValueError:
                raise KeyStoreError('The SPI is hexadecimal, e.g. 0x00001000') from None
            self.store.add_ipsec_sa(
                name,
                spi_value,
                encryption,
                parse_hex(encryption_key, 'encryption key'),
                integrity,
                parse_hex(integrity_key, 'integrity key'),
                protocol=protocol,
                esn=esn,
                icv_length=icv_length,
            )

        return self._run(add, 'add entry', entry=name)

    @pyqtSlot(str, str, str, str, str, result=str)
    def add_macsec_sa(self, name: str, sak: str, sci: str, ssci: str = '', salt: str = '') -> str:
        def add():
            sci_value = None
            if sci.strip():
                try:
                    sci_value = int(sci.strip().replace(':', '').replace('-', ''), 16)
                except ValueError:
                    raise KeyStoreError(
                        'The SCI is 16 hex digits: the MAC address and port, e.g. 0011223344550001'
                    ) from None
            ssci_value = None
            if ssci.strip():
                try:
                    ssci_value = int(ssci.strip(), 16)
                except ValueError:
                    raise KeyStoreError('The SSCI is 8 hex digits, e.g. 00000001') from None
            self.store.add_macsec_sa(
                name, parse_hex(sak, 'SAK'), sci_value, ssci=ssci_value, salt=parse_hex(salt, 'salt')
            )

        return self._run(add, 'add entry', entry=name)

    @pyqtSlot(str, result=str)
    def crack_seed_key(self, pairs_text: str) -> str:
        """Parse hex pairs and run the crack analysis. Returns JSON results."""
        import json as _json

        from can_explorer.core.security.seedkey_crack import crack

        lines = [line.strip() for line in pairs_text.strip().splitlines() if line.strip()]
        pairs = []
        for line in lines:
            if ':' not in line:
                return _json.dumps({'error': f'Invalid line (expected seed:key in hex): {line}'})
            seed_hex, _, key_hex = line.partition(':')
            try:
                seed = bytes.fromhex(seed_hex.strip())
                key = bytes.fromhex(key_hex.strip())
            except ValueError as e:
                return _json.dumps({'error': f'Invalid hex: {e}'})
            pairs.append((seed, key))

        if len(pairs) < 3:
            return _json.dumps({'error': 'Need at least 3 seed:key pairs'})

        report = crack(pairs)
        return _json.dumps(
            {
                'level': report.level,
                'pairs': len(report.pairs),
                'matches': [
                    {
                        'algorithm': m.algorithm,
                        'description': m.description,
                        'parameters': {k: v for k, v in m.parameters.items() if not callable(v)},
                        'pairs_confirmed': m.pairs_confirmed,
                    }
                    for m in report.matches
                ],
                'summary': report.describe(),
            }
        )

    @pyqtSlot(str, QUrl, result=str)
    def add_seed_key(self, name: str, script: QUrl) -> str:
        path = _local_path(script)
        return self._run(lambda: self.store.add_seed_key(name, path.read_bytes(), path.name), 'add entry', entry=name)

    @pyqtSlot(str, str, str, result=str)
    def add_auth_key(self, name: str, key_hex: str, mac: str) -> str:
        return self._run(lambda: self.store.add_auth_key(name, parse_hex(key_hex), mac), 'add entry', entry=name)

    @pyqtSlot(str, str, int, str, str, result=str)
    def add_she_key(self, name: str, key_hex: str, slot: int, uid: str, flags: str) -> str:
        """A key for a SHE memory slot, written into ECUs with the memory update protocol (core/security/she.py)."""

        def add():
            try:
                flag_value = int(flags.strip() or '0', 0)
            except ValueError:
                raise KeyStoreError('The flags are a number, e.g. 0x02') from None
            self.store.add_she_key(name, parse_hex(key_hex), slot, uid, flag_value)

        return self._run(add, 'add entry', entry=name)

    @pyqtSlot(str, str, str, result=str)
    def add_secured_data_key(self, name: str, key_hex: str, mac: str) -> str:
        return self._run(
            lambda: self.store.add_secured_data_key(name, parse_hex(key_hex), mac), 'add entry', entry=name
        )

    # SecOC

    FRESHNESS_KEY = 'security/freshness'

    def _load_freshness(self) -> None:
        if self._settings is None:
            return
        try:
            data = json.loads(str(self._settings.value(self.FRESHNESS_KEY, '{}')))
            if data.get('mode') == 'script' and data.get('script'):
                self._freshness_script = str(data['script'])
            elif data.get('mode') == 'trip-reset':
                self._trip_reset = TripResetConfig(**data.get('trip_reset', {}))
                self._masters = {str(k): [str(p) for p in v] for k, v in dict(data.get('masters') or {}).items()}
            elif data.get('mode') == 'complete':
                self._complete = freshness.CompleteFreshnessConfig(**data.get('complete', {}))
            self._assignments = {str(k): str(v) for k, v in dict(data.get('assignments') or {}).items()}
        except (ValueError, TypeError, SecOcError) as e:
            logger.warning(f'Ignoring the saved SecOC freshness settings: {e}')

    def _save_freshness(self) -> None:
        if self._settings is None:
            return
        if self._trip_reset is not None:
            data = {'mode': 'trip-reset', 'trip_reset': dataclasses.asdict(self._trip_reset), 'masters': self._masters}
        elif self._complete is not None:
            data = {'mode': 'complete', 'complete': dataclasses.asdict(self._complete)}
        elif self._freshness_script:
            data = {'mode': 'script', 'script': self._freshness_script}
        else:
            data = {'mode': 'counter'}
        data['assignments'] = self._assignments
        self._settings.setValue(self.FRESHNESS_KEY, json.dumps(data))

    def _apply_freshness(self) -> None:
        audit.record('secoc freshness changed', mode=self.freshness_mode)
        self._save_freshness()
        for decoder in list(self._decoders):
            if decoder.secoc is not None:
                decoder.secoc.freshness = self._freshness()
                decoder.secoc.reset()
        self._keys_changed()

    @pyqtProperty(str, notify=changed)
    def freshness_mode(self) -> str:
        """'counter', 'script', 'trip-reset' or 'complete'."""
        if self._trip_reset is not None:
            return 'trip-reset'
        if self._complete is not None:
            return 'complete'
        return 'script' if self._freshness_script else 'counter'

    @pyqtProperty('QVariantMap', notify=changed)
    def trip_reset(self) -> Dict[str, Any]:
        return dataclasses.asdict(self._trip_reset if self._trip_reset is not None else TripResetConfig())

    @pyqtSlot('QVariantMap', result=str)
    def set_trip_reset(self, options: Dict[str, Any]) -> str:
        """Use the AUTOSAR trip/reset counters. Options: trip_bits, reset_bits, message_bits, flag_bits, sync_pdu,
        clear_acceptance_window, and masters ('SyncA: Pdu1, Pdu2; SyncB: Pdu3' for the multi FV management master
        method, empty for one master). Returns an error, or ''."""
        try:
            numbers = ('trip_bits', 'reset_bits', 'message_bits', 'flag_bits', 'clear_acceptance_window')
            values: Dict[str, Any] = {key: int(options[key]) for key in numbers if str(options.get(key, '')) != ''}
            values['sync_pdu'] = str(options.get('sync_pdu') or '').strip()
            config = TripResetConfig(**values)
            masters = parse_masters(str(options.get('masters') or ''))
            if masters:
                freshness.MultiMasterTripResetFreshness(config, masters)  # Refuse a PDU with two masters now
        except (ValueError, TypeError, SecOcError) as e:
            return str(e)
        self._trip_reset, self._freshness_script, self._complete, self._masters = config, '', None, masters
        self._apply_freshness()
        return ''

    @pyqtProperty(str, notify=changed)
    def trip_reset_masters(self) -> str:
        return format_masters(self._masters)

    @pyqtProperty('QVariantMap', notify=changed)
    def complete_freshness(self) -> Dict[str, Any]:
        return dataclasses.asdict(self._complete if self._complete is not None else freshness.CompleteFreshnessConfig())

    @pyqtSlot('QVariantMap', result=str)
    def set_complete_freshness(self, options: Dict[str, Any]) -> str:
        """Use the complete freshness value (trip | message counter, AUTOSAR SecOC Annex A §11.5). Options: trip_bits,
        message_bits, clear_acceptance_window, out_of_sequence ('', 'list' or 'window'), list_size,
        tolerance_window. Returns an error, or ''."""
        try:
            numbers = ('trip_bits', 'message_bits', 'clear_acceptance_window', 'list_size', 'tolerance_window')
            values: Dict[str, Any] = {key: int(options[key]) for key in numbers if str(options.get(key, '')) != ''}
            values['out_of_sequence'] = str(options.get('out_of_sequence') or '')
            config = freshness.CompleteFreshnessConfig(**values)
        except (ValueError, TypeError, SecOcError) as e:
            return str(e)
        self._complete, self._trip_reset, self._freshness_script, self._masters = config, None, '', {}
        self._apply_freshness()
        return ''

    @pyqtProperty('QStringList', notify=changed)
    def freshness_managers(self) -> List[str]:
        """The names a PDU can be given its own freshness manager by."""
        return (
            ['trip-reset', 'complete']
            + (['script'] if self._freshness_script else [])
            + (self.freshness_registry.names())
        )

    @pyqtProperty(str, notify=changed)
    def freshness_assignments(self) -> str:
        return '\n'.join(f'{pdu} = {name}' for pdu, name in self._assignments.items())

    @pyqtSlot(str, result=str)
    def set_freshness_assignments(self, text: str) -> str:
        """Give PDUs their own freshness manager: lines 'PDU = name' (a name of freshness_managers). Returns an
        error, or ''."""
        assignments: Dict[str, str] = {}
        for number, line in enumerate(text.splitlines(), 1):
            if not line.strip():
                continue
            pdu, separator, name = line.partition('=')
            if not separator or not pdu.strip() or not name.strip():
                return f'Line {number}: write PDU = manager'
            if name.strip() not in self.freshness_managers:
                return f'Line {number}: no freshness manager named {name.strip()!r}'
            assignments[pdu.strip()] = name.strip()
        self._assignments = assignments
        self._apply_freshness()
        return ''

    @pyqtProperty(str, notify=changed)
    def freshness_script(self) -> str:
        return self._freshness_script

    @pyqtSlot(QUrl, result=str)
    def set_freshness_script(self, url: QUrl) -> str:
        """Use a freshness value manager from a Python file (an empty URL: the built-in counter)."""
        path = str(_local_path(url)) if not url.isEmpty() else ''
        if path:
            try:
                load_freshness_script(path)  # Fail here, not on every connection
            except SecOcError as e:
                return str(e)
        self._freshness_script, self._trip_reset, self._complete, self._masters = path, None, None, {}
        self._apply_freshness()
        return ''

    def _named_freshness(self, name: str) -> FreshnessManager:
        if name == 'trip-reset':
            config = self._trip_reset or TripResetConfig()
            if self._masters:
                return freshness.MultiMasterTripResetFreshness(config, self._masters)
            return TripResetFreshness(config)
        if name == 'complete':
            return freshness.CompleteFreshness(self._complete or freshness.CompleteFreshnessConfig())
        if name == 'script':
            return load_freshness_script(self._freshness_script)
        return self.freshness_registry.create(name)

    def _freshness(self) -> FreshnessManager:
        """The connection's freshness manager: a profile's, else the chosen mode; PDUs with their own manager
        (freshness_assignments) are routed to it. Managers named twice are one instance (shared counters)."""
        made: Dict[str, FreshnessManager] = {}

        def named(name: str) -> FreshnessManager:
            if name not in made:
                made[name] = self._named_freshness(name)
            return made[name]

        base = self.profiles.freshness()
        if base is None:
            try:
                base = named(self.freshness_mode) if self.freshness_mode != 'counter' else CounterFreshness()
            except SecOcError as e:
                logger.warning(f'SecOC: {e}; using the counter freshness')
                base = CounterFreshness()
        if not self._assignments:
            return base
        assignments = {}
        for pdu, name in self._assignments.items():
            try:
                assignments[pdu] = named(name)
            except SecOcError as e:
                logger.warning(f'SecOC freshness of {pdu}: {e}')
        return freshness.PerPduFreshness(base, assignments)

    def attach(self, decoder: FrameDecoder) -> None:
        """Check the secured PDUs a connection's frames carry (each connection keeps its own freshness state)."""
        decoder.secoc = SecOcVerifier(self.secoc_keys, self._freshness())
        self._decoders.add(decoder)
        self.profiles.prefetch()  # Key servers' SecOC keys in the background: frames never wait for the network

    # Security add-ons

    REQUIRE_SIGNED_KEY = 'security/require_signed_addons'

    @property
    def _require_signed(self) -> bool:
        if self._settings is None:
            return False
        return str(self._settings.value(self.REQUIRE_SIGNED_KEY, 'false')).lower() in ('true', '1')

    def _load_addons(self, entry_points=None) -> None:
        """(Re)load the installed add-ons: their profiles, token providers and freshness managers."""
        for item in self.addons:
            self.profiles.remove(item.name)
            self._oem_tokens.remove(item.name)
            self.freshness_registry.remove_source(f'add-on {item.name}')
        signers = security_addon.trusted_signers(self.store)
        self.addons, self.refused_addons = security_addon.load_addons(
            entry_points, signers=signers, require_signature=self._require_signed
        )
        self.addons += security_addon.plugin_addons(require_signature=self._require_signed)
        security_addon.install(self.addons, self.profiles, self._oem_tokens, self.freshness_registry)

    def _plugin_addons_changed(self) -> None:
        self._load_addons()
        self._keys_changed()

    @pyqtProperty('QVariantList', notify=changed)
    def security_addons(self) -> List[Dict[str, Any]]:
        """The installed add-ons (metadata, provenance, signature state) and those refused, with the reason."""
        return [dict(item.as_dict(), refused='') for item in self.addons] + [
            dict(item.as_dict(), name=item.entry_point, refused=item.reason) for item in self.refused_addons
        ]

    @pyqtProperty(bool, notify=changed)
    def require_signed_addons(self) -> bool:
        return self._require_signed

    @pyqtSlot(bool)
    def set_require_signed_addons(self, required: bool) -> None:
        """Load only add-ons signed by a trusted add-on signer (takes effect now)."""
        if self._settings is not None:
            self._settings.setValue(self.REQUIRE_SIGNED_KEY, 'true' if required else 'false')
        audit.record('signed add-ons required' if required else 'unsigned add-ons allowed')
        self._load_addons()
        self._keys_changed()

    @pyqtSlot(str, QUrl, result=str)
    def add_addon_signer(self, name: str, url: QUrl) -> str:
        """Trust a key (PEM public key or certificate) to sign security add-ons. Returns an error, or ''."""
        try:
            data = _local_path(url).read_bytes()
        except OSError as e:
            return str(e)
        error = self._run(lambda: self.store.add_addon_signer(name, data), 'add entry', entry=name)
        if not error:
            self._load_addons()
        return error

    # Security profiles

    PROFILES_KEY = 'security/profile_files'

    def _saved_profile_files(self) -> List[str]:
        if self._settings is None:
            return []
        try:
            return [str(path) for path in json.loads(str(self._settings.value(self.PROFILES_KEY, '[]')))]
        except ValueError:
            return []

    def _save_profile_files(self) -> None:
        if self._settings is not None:
            files = [loaded.source for loaded in self.profiles.profiles if Path(loaded.source).suffix == '.py']
            self._settings.setValue(self.PROFILES_KEY, json.dumps(files))

    def _load_profile_file(self, path: str) -> str:
        try:
            profile = security_profiles.load_profile_file(path)
        except security_profiles.SecurityProfileError as e:
            logger.warning(f'Security profile: {e}')
            return str(e)
        self.profiles.add(security_profiles.LoadedProfile(profile, str(path)))
        return ''

    def _refresh_key_servers(self) -> None:
        """One profile per key server and PKCS#11 entry of the key store, while it is unlocked (their tokens, client
        secrets and PINs are secrets)."""
        for loaded in list(self.profiles.profiles):
            if loaded.source.startswith(('key server ', 'pkcs11 ')):
                self.profiles.remove(loaded.name)
        if not self.store.unlocked:
            self._token_sources.clear()
            return
        for info in self.store.entries(keystore.KEY_SERVER):
            try:
                profile = self._key_server_profile(info)
            except (KeyStoreError, security_profiles.SecurityProfileError, ssl.SSLError, oauth.OAuthError) as e:
                logger.warning(f'Key server {info.name}: {e}')
                continue
            self.profiles.profiles.append(security_profiles.LoadedProfile(profile, f'key server {info.name}'))
        for info in self.store.entries(keystore.PKCS11):
            try:
                pin = self.store.secrets(info.name).get('pin', b'').decode('utf-8')
            except KeyStoreError as e:
                logger.warning(f'PKCS#11 key {info.name}: {e}')
                continue
            params = info.params
            profile = Pkcs11Profile(info.name, params['module'], params['token'], params['key'], pin)
            self.profiles.profiles.append(security_profiles.LoadedProfile(profile, f'pkcs11 {info.name}'))
        self.profiles.prefetch()

    def _key_server_profile(self, info: keystore.KeyInfo):
        params, secrets = info.params, self.store.secrets(info.name)
        trusted = params.get('trusted', '')
        context = client_context(self.store, trusted=trusted, keylog='') if trusted else None
        auth = params.get('auth', 'token')
        if auth == 'token':
            token = secrets.get('token', b'').decode('utf-8')
        else:
            settings = (
                auth,
                params.get('token_url'),
                params.get('client_id'),
                params.get('scope'),
                params.get('device_url'),
            )
            kept = self._token_sources.get(info.name)
            if kept is not None and kept[0] == settings:
                token = kept[1]
            else:
                config = oauth.OAuthConfig(
                    auth,
                    params.get('token_url', ''),
                    params.get('client_id', ''),
                    secrets.get('client_secret', b'').decode('utf-8'),
                    params.get('scope', ''),
                    params.get('device_url', ''),
                )
                token = oauth.TokenSource(
                    config,
                    secrets.get('refresh_token', b'').decode('utf-8'),
                    on_refresh_token=lambda value, name=info.name: self._keep_refresh_token(name, value),
                    context=context,
                )
                self._token_sources[info.name] = (settings, token)
        return security_profiles.KeyServerProfile(
            info.name,
            params['url'],
            token,
            context,
            tickets=self.tickets,
            **security_profiles.key_server_options(params),
        )

    def _keep_refresh_token(self, name: str, token: str) -> None:
        """Keep a key server's (rotated) refresh token encrypted, without reloading the profiles."""
        try:
            self.store.update_secrets(name, refresh_token=token.encode('utf-8'))
        except KeyStoreError as e:
            logger.warning(f'Key server {name}: the refresh token could not be kept: {e}')

    # OAuth device sign-in of a key server

    @pyqtProperty('QVariantMap', notify=changed)
    def sign_in(self) -> Dict[str, Any]:
        """The device sign-in in progress: server, user_code, verification_uri, status ('waiting', 'done', or
        an error), or {}."""
        return dict(self._sign_in)

    @pyqtSlot(str, result=str)
    def start_sign_in(self, name: str) -> str:
        """Start the OAuth device sign-in of a key server: the user enters the code shown at the address shown,
        while this polls the identity provider. Returns an error, or ''."""
        kept = self._token_sources.get(name)
        if kept is None or kept[1].config.grant != oauth.DEVICE:
            return f'{name} is not a key server with device sign-in (or the key store is locked)'
        source = kept[1]
        loop = asyncio.get_event_loop()

        async def run():
            try:
                authorization = await loop.run_in_executor(None, source.start_device_authorization)
            except oauth.OAuthError as e:
                self._sign_in = {'server': name, 'status': str(e)}
                self.changed.emit()
                return
            self._sign_in = {
                'server': name,
                'user_code': authorization.user_code,
                'verification_uri': authorization.verification_uri,
                'verification_uri_complete': authorization.verification_uri_complete,
                'status': 'waiting',
            }
            self.changed.emit()
            while self._sign_in.get('server') == name and self._sign_in.get('status') == 'waiting':
                await asyncio.sleep(authorization.interval)
                if self._sign_in.get('server') != name or self._sign_in.get('status') != 'waiting':
                    return  # Cancelled
                try:
                    done = await loop.run_in_executor(None, source.poll_device_authorization, authorization)
                except oauth.OAuthError as e:
                    self._sign_in['status'] = str(e)
                    self.changed.emit()
                    return
                if done:
                    self._sign_in['status'] = 'done'
                    audit.record('signed in to a key server', server=name)
                    self.changed.emit()
                    self.keys_changed.emit()  # Its seed/key and signatures are available now

        asyncio.ensure_future(run())
        return ''

    @pyqtSlot()
    def cancel_sign_in(self):
        self._sign_in = {}
        self.changed.emit()

    @pyqtSlot(str)
    def sign_out(self, name: str):
        kept = self._token_sources.get(name)
        if kept is not None:
            kept[1].sign_out()
            audit.record('signed out of a key server', server=name)
            self._keys_changed()

    @pyqtProperty('QVariantList', notify=changed)
    def security_profiles(self) -> List[Dict[str, Any]]:
        """The profiles in the order they are asked; key servers with their state, offline tickets and actions."""
        listed = []
        tickets = self.tickets.listing() if self.store.exists else []
        for loaded in self.profiles.ordered():
            entry = loaded.as_dict()
            profile = loaded.profile
            if isinstance(profile, security_profiles.KeyServerProfile):
                valid = [t['valid_until'] for t in tickets if t['server'] == profile.name and t['valid']]
                entry.update(
                    key_server=True,
                    state=profile.state,
                    offline_until=max(valid) if valid else '',
                    actions=profile.actions,
                )
            listed.append(entry)
        return listed

    @pyqtProperty('QVariantList', notify=changed)
    def offline_tickets(self) -> List[Dict[str, Any]]:
        """The offline tickets' metadata (never their material)."""
        try:
            return self.tickets.listing()
        except KeyStoreError:
            return []

    @pyqtProperty('QVariantMap', notify=changed)
    def offline(self) -> Dict[str, Any]:
        """The offline preparation in progress or just done: server, status ('fetching', 'done' or an error)."""
        return dict(self._offline)

    @pyqtSlot(str, 'QVariantMap', result=str)
    def prepare_offline(self, name: str, options: Dict[str, Any]) -> str:
        """Fetch an offline ticket from a key server for a scope (options: vin, ecu, pdus, capabilities — comma
        separated — and valid_for, an ISO 8601 duration such as P3D), in the background. Returns an error, or ''."""
        try:
            profile = self.profiles.get(name)
        except security_profiles.SecurityProfileError as e:
            return str(e)
        if not isinstance(profile, security_profiles.KeyServerProfile):
            return f'{name} is not a key server'
        valid_for = str(options.get('valid_for') or offline_tickets.DEFAULT_VALIDITY)
        try:
            offline_tickets.parse_duration(valid_for)
        except offline_tickets.TicketError as e:
            return str(e)
        scope = offline_tickets.request_scope(
            *(str(options.get(key) or '') for key in ('vin', 'ecu', 'pdus', 'capabilities'))
        )
        self._offline = {'server': name, 'status': 'fetching'}
        self.changed.emit()

        async def run():
            future = key_server_io.submit(self.tickets.prepare, profile, scope, valid_for)
            try:
                ticket = await asyncio.wrap_future(future)
            except (offline_tickets.TicketError, security_profiles.SecurityProfileError, KeyStoreError) as e:
                self._offline = {'server': name, 'status': str(e)}
                self.changed.emit()
                return
            self._offline = {'server': name, 'status': 'done', 'valid_until': ticket.metadata()['valid_until']}
            self._keys_changed()

        asyncio.ensure_future(run())
        return ''

    @pyqtSlot()
    def dismiss_offline(self):
        self._offline = {}
        self.changed.emit()

    @pyqtSlot(str, result=str)
    def remove_ticket(self, entry: str) -> str:
        return self._run(lambda: self.tickets.remove(entry))

    @pyqtProperty('QVariantList', notify=changed)
    def policy(self) -> List[Dict[str, Any]]:
        """The mapped actions and whether the signed-in user may run them now."""
        actions = sorted(
            {action for mapping in security_policy.mapped_actions(self.profiles).values() for action in mapping}
        )
        rows = []
        for action in actions:
            permitted, reason = security_policy.allowed(action, registry=self.profiles)
            rows.append({'action': action, 'allowed': permitted, 'reason': reason})
        return rows

    @pyqtSlot(QUrl, result=str)
    def load_profile(self, url: QUrl) -> str:
        """Load a security profile from a Python file (executed: trusted files only). Returns an error, or ''."""
        error = self._load_profile_file(str(_local_path(url)))
        if not error:
            self._save_profile_files()
            self._keys_changed()
        return error

    @pyqtSlot(str)
    def remove_profile(self, name: str):
        self.profiles.remove(name)
        audit.record('security profile removed', profile=name)
        self._save_profile_files()
        self._keys_changed()

    @pyqtSlot(str, str, str, str, result=str)
    def add_key_server(self, name: str, url: str, token: str, trusted: str) -> str:
        return self._run(lambda: self.store.add_key_server(name, url, token, trusted), 'add entry', entry=name)

    @pyqtSlot(str, 'QVariantMap', result=str)
    def add_oauth_key_server(self, name: str, options: Dict[str, Any]) -> str:
        """A key server. Options: url, trusted, auth ('token', 'client-credentials' or 'device'), token (for
        'token'), token_url, client_id, client_secret, scope, device_url; timeout, retries, actions (JSON) and
        roles_claim. Returns an error, or ''."""

        def add():
            self.store.add_key_server(
                name,
                str(options.get('url') or ''),
                token=str(options.get('token') or ''),
                trusted=str(options.get('trusted') or ''),
                auth=str(options.get('auth') or ''),
                token_url=str(options.get('token_url') or ''),
                client_id=str(options.get('client_id') or ''),
                client_secret=str(options.get('client_secret') or ''),
                scope=str(options.get('scope') or ''),
                device_url=str(options.get('device_url') or ''),
                timeout=float(options.get('timeout') or 5.0),
                retries=int(options.get('retries') if options.get('retries') not in (None, '') else 2),
                actions=str(options.get('actions') or ''),
                roles_claim=str(options.get('roles_claim') or ''),
            )

        return self._run(add, 'add entry', entry=name)

    @pyqtSlot(str, 'QVariantMap', result=str)
    def update_key_server(self, name: str, options: Dict[str, Any]) -> str:
        """Change a key server's timeout, retries, action map (JSON) and roles claim. Returns an error, or ''."""

        def update():
            self.store.update_key_server(
                name,
                timeout=float(options.get('timeout') or 5.0),
                retries=int(options.get('retries') if options.get('retries') not in (None, '') else 2),
                actions=str(options.get('actions') or ''),
                roles_claim=str(options.get('roles_claim') or ''),
            )

        return self._run(update, 'key server settings changed', entry=name)

    @pyqtProperty('QVariantMap', notify=changed)
    def key_server_settings(self) -> Dict[str, Any]:
        """{key server name: its timeout, retries, actions (JSON) and roles claim}, for editing."""
        try:
            entries = self.store.entries(keystore.KEY_SERVER)
        except KeyStoreError:
            return {}
        return {
            info.name: {
                'timeout': info.params.get('timeout', '5'),
                'retries': info.params.get('retries', '2'),
                'actions': info.params.get('actions', ''),
                'roles_claim': info.params.get('roles_claim', ''),
                'ticket_signer': bool(info.params.get('ticket_signer')),
            }
            for info in entries
        }

    @pyqtSlot(str, str, str, str, str, str, result=str)
    def add_oem_credentials(
        self, name: str, provider: str, oem: str, username: str, password: str, access_token: str
    ) -> str:
        """A shop's login for an OEM right-to-repair portal, used to obtain diagnostic access through a vehicle
        security gateway. Either a username and password, or a bearer access token."""
        return self._run(
            lambda: self.store.add_oem_credentials(name, provider, oem, username, password, access_token),
            'add entry',
            entry=name,
        )

    @pyqtProperty('QStringList', notify=changed)
    def oem_token_providers(self) -> List[str]:
        """The names of the registered OEM right-to-repair token providers (from installed plug-ins)."""
        return self._oem_tokens.names()

    @pyqtSlot(str, str, str, str, result='QVariantMap')
    def request_oem_token(self, provider: str, credentials: str, vin: str, make: str) -> Dict[str, Any]:
        """Request a diagnostic access token for a vehicle from an OEM portal through a registered provider, using
        the stored credentials. Returns the token's metadata (never its value), or an 'error'."""
        if not self.store.unlocked:
            return {'error': 'Unlock the key store first'}
        try:
            chosen = self._oem_tokens.get(provider)
            secrets = self.store.secrets(credentials)
            token = oem_tokens.request_gateway_token(chosen, oem_tokens.TokenRequest(vin=vin, make=make), secrets)
        except (oem_tokens.OemTokenError, KeyStoreError) as e:
            return {'error': str(e)}
        audit.record('oem token requested', provider=provider, vin=vin or '')
        unlock = chosen.gateway_unlock(token)
        return {
            'oem': token.oem,
            'kind': token.kind,
            'scope': token.scope,
            'expires_at': token.expires_at,
            'expired': token.expired(),
            'gateway_unlock': '' if unlock is None else (unlock.description or f'service 0x{unlock.service:02X}'),
        }

    @pyqtSlot(str, str, str, str, str, result=str)
    def add_pkcs11_key(self, name: str, module: str, token: str, key: str, pin: str) -> str:
        return self._run(lambda: self.store.add_pkcs11_key(name, module, token, key, pin), 'add entry', entry=name)

    @pyqtProperty('QStringList', constant=True)
    def key_server_auths(self) -> List[str]:
        return list(keystore.KEY_SERVER_AUTH)

    # Ethernet and DoIP

    def packet_decryptor(self) -> PacketDecryptor:
        return PacketDecryptor.from_keystore(self.store)

    def tls_context(self, trusted: str, client: str, check_hostname: bool = True, trusted_pem: bytes = b''):
        """A DoIP TLS context, or True (TLS without verifying the entity) when nothing is chosen. `client` names a
        TLS client certificate or a PKCS#11 key entry."""
        if not trusted and not client and not trusted_pem:
            return True
        info = self.store.entries_by_name().get(client) if client else None
        pkcs11 = client if info is not None and info.purpose == keystore.PKCS11 else ''
        return client_context(
            self.store,
            trusted=trusted,
            client='' if pkcs11 else client,
            check_hostname=check_hostname,
            trusted_pem=trusted_pem,
            pkcs11=pkcs11,
        )

    def client_certificate_pem(self, client: str) -> bytes:
        """The certificate of a TLS client certificate entry (b'' for another kind of entry)."""
        info = self.store.entries_by_name().get(client)
        if info is None or info.purpose != keystore.TLS_CLIENT:
            return b''
        return info.params['certificate'].encode('ascii')
