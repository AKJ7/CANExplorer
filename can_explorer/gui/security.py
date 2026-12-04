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
from typing import Any, Dict, List, Optional

from PyQt6.QtCore import QObject, QSettings, QUrl, pyqtProperty, pyqtSignal, pyqtSlot

from can_explorer.core.security import audit, keychain, keystore, oauth, security_profiles, test_pki
from can_explorer.core.diagnostics import oem_tokens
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
}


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
        integrity = '' if params.get('integrity') == 'none' else f' + {params.get("integrity")}'
        return f'SPI {params.get("spi")} · {params.get("encryption")}{integrity}'
    if info.purpose == keystore.MACSEC:
        return f'SCI {params.get("sci") or "any"} · {params.get("cipher")}'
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
        self._freshness_script = ''
        self._trip_reset: Optional[TripResetConfig] = None  # The AUTOSAR trip/reset freshness counters, when chosen
        self._load_freshness()
        self._decoders: 'weakref.WeakSet[FrameDecoder]' = weakref.WeakSet()
        self._error = ''
        try:
            if self.store.unlock_from_environment():
                logger.info('Unlocked the key store with CANEXPLORER_KEYSTORE_PASSWORD')
        except KeyStoreError as e:
            logger.warning(f'Key store: {e}')
        self.audit_log = AuditLog(audit.log_path_for(self.store.path), self._audit_key)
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

    @pyqtSlot(str, str, str, str, str, str, result=str)
    def add_ipsec_sa(
        self, name: str, spi: str, encryption: str, encryption_key: str, integrity: str, integrity_key: str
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
            )

        return self._run(add, 'add entry', entry=name)

    @pyqtSlot(str, str, str, result=str)
    def add_macsec_sa(self, name: str, sak: str, sci: str) -> str:
        def add():
            sci_value = None
            if sci.strip():
                try:
                    sci_value = int(sci.strip().replace(':', '').replace('-', ''), 16)
                except ValueError:
                    raise KeyStoreError(
                        'The SCI is 16 hex digits: the MAC address and port, e.g. 0011223344550001'
                    ) from None
            self.store.add_macsec_sa(name, parse_hex(sak, 'SAK'), sci_value)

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
        except (ValueError, TypeError, SecOcError) as e:
            logger.warning(f'Ignoring the saved SecOC freshness settings: {e}')

    def _save_freshness(self) -> None:
        if self._settings is None:
            return
        if self._trip_reset is not None:
            data = {'mode': 'trip-reset', 'trip_reset': dataclasses.asdict(self._trip_reset)}
        elif self._freshness_script:
            data = {'mode': 'script', 'script': self._freshness_script}
        else:
            data = {'mode': 'counter'}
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
        """'counter', 'script' or 'trip-reset'."""
        return 'trip-reset' if self._trip_reset is not None else 'script' if self._freshness_script else 'counter'

    @pyqtProperty('QVariantMap', notify=changed)
    def trip_reset(self) -> Dict[str, Any]:
        return dataclasses.asdict(self._trip_reset if self._trip_reset is not None else TripResetConfig())

    @pyqtSlot('QVariantMap', result=str)
    def set_trip_reset(self, options: Dict[str, Any]) -> str:
        """Use the AUTOSAR trip/reset counters. Options: trip_bits, reset_bits, message_bits, flag_bits, sync_pdu,
        clear_acceptance_window. Returns an error, or ''."""
        try:
            numbers = ('trip_bits', 'reset_bits', 'message_bits', 'flag_bits', 'clear_acceptance_window')
            values: Dict[str, Any] = {key: int(options[key]) for key in numbers if str(options.get(key, '')) != ''}
            values['sync_pdu'] = str(options.get('sync_pdu') or '').strip()
            config = TripResetConfig(**values)
        except (ValueError, TypeError, SecOcError) as e:
            return str(e)
        self._trip_reset, self._freshness_script = config, ''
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
        self._freshness_script, self._trip_reset = path, None
        self._apply_freshness()
        return ''

    def _freshness(self) -> FreshnessManager:
        from_profile = self.profiles.freshness()
        if from_profile is not None:
            return from_profile
        if self._trip_reset is not None:
            return TripResetFreshness(self._trip_reset)
        if self._freshness_script:
            try:
                return load_freshness_script(self._freshness_script)
            except SecOcError as e:
                logger.warning(f'SecOC: {e}; using the counter freshness')
        return CounterFreshness()

    def attach(self, decoder: FrameDecoder) -> None:
        """Check the secured PDUs a connection's frames carry (each connection keeps its own freshness state)."""
        decoder.secoc = SecOcVerifier(self.secoc_keys, self._freshness())
        self._decoders.add(decoder)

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
        return security_profiles.KeyServerProfile(info.name, params['url'], token, context)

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
        return [loaded.as_dict() for loaded in self.profiles.profiles]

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
        """A key server behind OAuth 2.0. Options: url, trusted, auth ('client-credentials' or 'device'), token_url,
        client_id, client_secret, scope, device_url. Returns an error, or ''."""

        def add():
            self.store.add_key_server(
                name,
                str(options.get('url') or ''),
                trusted=str(options.get('trusted') or ''),
                auth=str(options.get('auth') or ''),
                token_url=str(options.get('token_url') or ''),
                client_id=str(options.get('client_id') or ''),
                client_secret=str(options.get('client_secret') or ''),
                scope=str(options.get('scope') or ''),
                device_url=str(options.get('device_url') or ''),
            )

        return self._run(add, 'add entry', entry=name)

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
            token = chosen.request_token(oem_tokens.TokenRequest(vin=vin, make=make), secrets)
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

    def tls_context(self, trusted: str, client: str):
        """A DoIP TLS context, or True (TLS without verifying the entity) when no entry is chosen."""
        if not trusted and not client:
            return True
        return client_context(self.store, trusted=trusted, client=client)
