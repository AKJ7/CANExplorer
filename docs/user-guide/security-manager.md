# Security manager

The **Security Manager** (menu → **Security Manager…**, or the command palette) keeps the keys and certificates
that the secured parts of a vehicle network need, in one password-protected key store:

| Entry | Used for |
|---|---|
| SecOC key | Checking AUTOSAR SecOC secured PDUs in the [trace](#secoc-in-the-trace), and [securing the ones sent](#sending-secured-pdus) |
| TLS client certificate | Presenting a client certificate to a [DoIP](doip.md) entity (mutual TLS), and UDS [Authentication](diagnostics.md#authentication-0x29) by certificate exchange; from PEM files or a PKCS#12 file (`.p12`, `.pfx`) |
| Trusted TLS certificates | Verifying a DoIP entity's certificate, and an ECU's certificate in bidirectional UDS Authentication |
| Revocation list | Refusing [revoked certificates](#revocation-lists) in DoIP TLS and UDS Authentication |
| IPsec ESP association | Decrypting IPsec ESP packets in an [Ethernet capture](ethernet.md) |
| MACsec association | Decrypting MACsec (IEEE 802.1AE) frames in an Ethernet capture |
| Seed/key algorithm | UDS [security access](#seedkey-algorithms) in the Diagnostics, Flashing and GMLAN views |
| UDS authentication key | UDS [Authentication by challenge-response](diagnostics.md#challenge-response) with a key shared with the ECUs |
| UDS secured data key | UDS [SecuredDataTransmission (0x84)](diagnostics.md#secured-data-transmission-0x84) with a key shared with the ECUs ([reference scheme](diagnostics.md#the-reference-scheme): HMAC-SHA-256 or AES-CMAC) |
| PKCS#11 token key | A [smart card, USB token or HSM](#pkcs11-tokens) holding the tester's certificate and key, for UDS Authentication |
| Key server | A [remote provider](#key-servers) of SecOC keys, seed/key, certificates and signatures, with a token or [OAuth 2.0 sign-in](#signing-in-with-oauth-20) |
| OEM credentials | A shop's login for an [OEM right-to-repair portal](#oem-right-to-repair-tokens), used to obtain diagnostic access through a vehicle's security gateway |

Keys and algorithms can also come from [security profiles](#security-profiles-and-key-servers): manufacturer plug-ins
and key servers, so the secrets need not be on this computer.

![The Security Manager: an unlocked key store with test certificates, a SecOC key, a UDS authentication key and a key server, and two security profiles](../assets/screenshots/security-manager.png)

Certificates that expired or expire within 30 days are announced in the notifications (🔔) when CANExplorer starts
and when they are added.

## The key store

The first time, choose a password and **Create Key Store**. After that, **Unlock** it with the password when you
need the keys; they stay in use until you **Lock** it or quit. The list of entries (names, what they are for,
SPIs, certificate subjects and expiry dates) is shown even while the store is locked; the keys themselves are not
readable without the password, and never appear in logs, the system report or the [MCP interface](mcp.md).

The store is one file per user, `keystore.json` in the application's settings folder (`~/.config/CANExplorer` on
Linux, `%APPDATA%\CANExplorer` on Windows, `~/Library/Application Support/CANExplorer` on macOS); the dialog shows
its path. The `CANEXPLORER_KEYSTORE` environment variable chooses another file, and for headless runs
(`can-test`, scripts) `CANEXPLORER_KEYSTORE_PASSWORD` unlocks it at start.

How it is protected: a key is derived from the password with scrypt, and each entry's secrets are encrypted with
AES-256-GCM under it. Each entry's name, purpose and settings are bound into its encryption, so an entry edited in
the file (e.g. a SecOC key widened to all PDUs) no longer decrypts. The file is readable by its owner only.
Forgotten passwords cannot be recovered: delete the file and create a new store.

**Change Password…** re-encrypts every entry under a new password.

**Remember** (next to **Unlock**) keeps the password in the operating system's keychain — Windows Credential
Manager, the macOS Keychain or the Secret Service of the Linux desktop — so the key store unlocks when CANExplorer
starts. **Forget Password** removes it from the keychain again; a kept password that no longer unlocks the store
(changed elsewhere) is forgotten. The option is missing where no keychain is available. Anyone who can use your
login can then use the keys, as with any password the keychain keeps.

### Moving entries to another computer

Tick entries in the list and **Export…** them to a *key bundle* (`.ckb`): a file encrypted with a passphrase of its
own (scrypt and AES-256-GCM, like the store), to give a colleague or another bench. **Import…** adds the entries of
a bundle, keeping existing entries with the same name unless **Replace existing** is ticked. The bundle holds the
keys themselves, so keep the passphrase apart from the file.

### Revocation lists

A *revocation list* entry (a CRL, PEM or DER) names certificates their issuer has withdrawn. CANExplorer applies it
when its issuer is one of the trusted certificates in use and its signature verifies: a DoIP entity whose
certificate it lists is refused (TLS checks the entity's own certificate against the lists of its issuer), and so is
an ECU certificate in bidirectional [UDS Authentication](diagnostics.md#authentication-0x29). Revocation lists are
public: they are readable while the store is locked. Keep them current — a list past its *next update* date still
applies, but no longer knows about recent revocations.

### Test certificates

**Create Test Certificates…** makes a small PKI for benches and simulators: a certificate authority, and a tester
and an ECU certificate signed by it (EC P-256 or P-384, Ed25519, or RSA; valid for the days you choose; the ECU
certificate names the addresses you give, for TLS host name checks). They are added as *<name> CA* (trusted
certificates), *<name> tester* and *<name> ECU* (certificates with their private keys), ready for
[DoIP over TLS](#tls-for-doip) and [UDS Authentication](diagnostics.md#authentication-0x29); the CA's key is not kept.
`can_explorer.core.security.test_pki.create_test_pki` does the same in scripts, and can write the certificates and keys as
PEM files (for a DoIP entity or another tool). These certificates are for testing, not for vehicles.

## SecOC in the trace

When a connection's database is an ARXML system description with **secured PDUs** (`SECURED-I-PDU`), the trace
checks every received frame of those PDUs with the key store's keys and adds the result to its description:

```text
[SecOC ok, FV 1042]
[SecOC MAC ERROR, FV 1043]
[SecOC FRESHNESS ERROR, FV 1040 not newer than 1042]
[SecOC: not checked (no key for SecuredStatus (Data ID 0x12) in the key store)]
```

The toolbar of the connection shows *SecOC: n of m checked*, and *n failed* in red once frames failed
verification; its tooltip lists each secured PDU with its Data ID, the key it uses (or why it is not checked) and
the counts of frames verified, MAC errors, freshness errors and frames sent secured since the connection started.
Clicking it opens the Security Manager. The [MCP interface](mcp.md) reports the same with `secoc_status`.

What is read from the ARXML: the Data ID, the length of the authentic payload, the lengths of the full and the
transmitted freshness value and of the transmitted MAC, and the names of the algorithms. The trailer is read bit by
bit, so truncated lengths that are not whole bytes work.

**Keys.** A SecOC key is used *for* `*` (every secured PDU) or for PDU names and Data IDs separated by commas,
e.g. `EngineData, 0x12`. A key named for the PDU wins over one for its Data ID, which wins over `*`.

**Algorithm.** AUTOSAR leaves the algorithm to the manufacturer; the ARXML only names it. Names containing
*CMAC* are checked as CMAC with AES (NIST SP 800-38B, the AES-128 key size being the usual one) and names
containing *HMAC* and *SHA256* as HMAC-SHA-256. For any other name, choose the algorithm on the key; a PDU whose
algorithm is neither recognised nor chosen is shown as *not checked*, never checked with a guess.

**Freshness values.** By default the freshness value is treated as a counter per Data ID. When only its low bits
are sent, the high bits are taken from the last verified frame of the PDU, incremented when the low bits wrapped.
Until a frame of a PDU has verified, its high bits are unknown and assumed to be zero, so a failure is shown as
*freshness not synchronised yet*; a counter that starts at zero verifies from the first frame. A frame whose full
freshness value is not newer than the last verified one is a *FRESHNESS ERROR* (a replay). Each connection keeps
its own freshness state, which starts over when the connection is opened (or a log replayed) again and when the
database is loaded again.

**Trip/Reset…** uses the freshness value of the AUTOSAR SecOC specification built from several counters (SWS
SecureOnboardCommunication R23-11, Annex A, §11.4, "multiple freshness counters, truncated freshness value"): a
**trip counter** and a **reset counter** kept by an FV management master and sent in a synchronisation message
(*TripResetSyncMsg*: trip counter | reset counter | authenticator), and a **message counter** per secured PDU. The
freshness value is trip counter | reset counter | message counter | reset flag (the low bits of the reset counter);
a secured PDU sends the low bits of the message counter and the reset flag. Enter the bit lengths of the counters
and the name of the database's secured PDU carrying the synchronisation message. Verified synchronisation messages
update the trip and reset counters (an older one is a *FRESHNESS ERROR*; around the trip counter's wrap, values
within the *clear acceptance window* are accepted); the frames of the other secured PDUs are verified with the
freshness values the specification constructs from them, each candidate in turn (its table 9: the received reset
flag matched to the latest reset counter ± 0, 1 or 2), and secured with its table 8 when sent. This scheme is an
application hint of the specification, not a mandatory part of AUTOSAR: check that your network uses it.

With one synchronisation message for all secured PDUs, the system has a single FV management master. In the
**multi FV management master method** (the same section, figure 20), every sender is the FV management master of
the secured PDUs it sends and sends its own synchronisation message; a receiver keeps the trip and reset counters of
each sender. Enter them under **FV masters** as `SyncMsgA: Pdu1, Pdu2; SyncMsgB: Pdu3`: each synchronisation PDU
with the PDUs whose counters it carries. A lost synchronisation message is bridged as in the single-master case (the
reset counter ± 2 candidates), and the next one resynchronises that sender only.

**Complete…** uses the other counter scheme of the same annex (§11.5, "multiple freshness counters, complete
freshness value"): **trip counter | message counter**, sent in full, so there is no synchronisation message and no
reset counter. A frame verifies when its freshness value is bigger than the previous one of that PDU (across the trip
counter's wrap, within the *clear acceptance window*, the check is skipped; at the maximum message counter the value
repeats). For networks whose frames can arrive out of order (several Ethernet paths), **Out of sequence** accepts an
older value not received yet: within the *list of received values* (the last **List size** values,
ReceivedFreshnessValueListSize, specification 1 of §11.5.3.3) or the **Tolerance window** below the newest value
(FreshnessValueToleranceWindow, specification 2). Values to send follow its table 15: the message counter continues
while the trip counter is unchanged and starts at 1 on a new trip.

**Per PDU…** gives secured PDUs a freshness manager of their own, one line each: `PDU = manager`. The managers are
`trip-reset` and `complete` (as set above), `script`, `counter` and those [security add-ons](security-addons.md)
supply; the others keep the scheme chosen above. The trace shows each manager's reading of the freshness value
after the check, e.g. `SecOC ok, FV 1310724 (trip 5 reset 0 msg 1)` (8-bit counters, 2-bit reset flag) or `(TripResetSyncMsg trip 5 reset 3)`.

Other manufacturer schemes (time-based values, other counter layouts) are proprietary, so give them as a Python
file with **Script…**:

```python
def freshness(pdu: str, data_id: int, truncated: int, tx_bits: int, full_bits: int) -> int:
    """The full freshness value of a received frame, from the bits it carries."""
    return (current_trip_counter() << tx_bits) | truncated


def accepted(pdu: str, data_id: int, value: int) -> None:  # Optional: a frame with this value verified
    ...


def next_value(pdu: str, data_id: int, full_bits: int) -> int:  # Optional: to send secured PDUs
    ...


def reset() -> None:  # Optional: the connection started again
    ...
```

The file is executed: load only files you trust. **Counters** goes back to the built-in counter.

## Sending secured PDUs

Secured PDUs sent by CANExplorer get a new freshness value and MAC in every frame, with the key store's key:

- **Transmit**: frames with the identifier of a secured PDU are secured when **SecOC** is ticked (it shows when the
  database has secured PDUs). Type the authentic payload; the trailer is computed. Untick it to send the data
  exactly as typed. Periodic sending secures each frame afresh, so it needs software timing (not *HW timed*).
- **Restbus simulation**: secured PDUs are marked *SecOC* and secured in every period; without a key they are not
  sent, and the mark says why. Their freshness and authenticator pseudo-signals are not offered for editing.
- **Test scripts**: `t.send('SecuredStatus', AliveCounter=3)` secures a secured PDU sent by name; frames given as an
  identifier and bytes are sent as given unless `secure=True`.
- **Container frames**: a container I-PDU (ARXML) that carries secured PDUs is secured the same way when sent from
  Transmit or a test script: each secured PDU inside gets its own freshness value and MAC, the other contained PDUs
  and the padding are sent as given.

The freshness values sent continue from the highest one sent or verified on the connection (or come from the
freshness script's `next_value`).

## Testing SecOC

[Test scripts](test-automation.md) check that an ECU's secured frames verify, and that it rejects frames it must
not accept:

```python
class SecOcTests(TestModule):
    @testcase
    async def frames_verify(self, t):
        await t.expect_secoc_ok('SecuredStatus')  # The next frame verifies (MAC and freshness)
        t.check(t.secoc_status('SecuredStatus')['mac_errors'] == 0, 'no MAC errors so far')

    @testcase
    async def rejects_replays(self, t):
        t.send('BrakeRequest', Pressure=10)  # A genuine secured frame first
        await t.expect_signal('BrakeStatus.Pressure', 10)
        t.send_secoc_attack('BrakeRequest', 'replay', Pressure=10)
        await t.expect_no_message('BrakeStatus', 0.5)  # How the ECU shows a rejection is up to it
```

`send_secoc_attack` sends a manipulated frame of a secured PDU:

| Attack | The frame |
|---|---|
| `replay` | The last secured frame sent, again, unchanged |
| `stale_freshness` | A valid MAC over a freshness value that was used already |
| `wrong_mac` | A fresh freshness value with the last bit of the MAC flipped |
| `payload_bitflip` | A correctly secured frame with one payload bit flipped afterwards |

`replay` and `stale_freshness` need a secured frame of the PDU sent first. What counts as a rejection (no reaction,
an error response, a DTC, an intrusion detection report) depends on the ECU, so the test checks it. Run these
tests only on ECUs and benches you are authorised to test.

### Securing PDUs in scripts

`can_explorer.core.security.secoc_check` builds secured PDUs for scripts and simulations:

```python
from can_explorer.core.databases.decoding import DbcDecoder
from can_explorer.core.security.secoc_check import SecOcVerifier, StaticSecOcKeys, secoc_config_of

database = DbcDecoder('system.arxml').database
config = secoc_config_of(database.get_message_by_name('SecuredStatus'))
verifier = SecOcVerifier(StaticSecOcKeys({'*': (bytes.fromhex('000102030405060708090A0B0C0D0E0F'), '')}))
data = verifier.secure(config, payload=b'\x05\x00')  # Payload, truncated freshness and truncated MAC
```

`KeyStoreSecOcKeys(KeyStore())` takes the keys from the (unlocked) key store instead.

## TLS for DoIP

With **TLS** ticked in the [DoIP](doip.md) tool, two lists appear:

- **Not verified** / trusted certificates: verify the entity's certificate chain against a *Trusted TLS
  certificates* entry (one or more PEM certificates, e.g. the OEM's or the test lab's CA). Without trusted
  certificates the connection is encrypted but the entity is not verified.
- **Check host name** (with trusted certificates, on by default): the entity's certificate must name the address
  connected to, the IP address or the host name, in its subject alternative names. A certificate for another entity,
  even from the trusted CA, is refused. Untick it only for test benches whose certificates do not name their
  address: the top bar then shows *TLS, entity verified, host name NOT checked*, and the audit log records it.
  Key servers with trusted certificates check the host name of their URL the same way.
- **No client certificate** / a client certificate: present a *TLS client certificate* entry when the entity asks
  for one (mutual TLS). Add it with its PEM certificate (optionally followed by its chain) and its PEM private key;
  an encrypted key file needs its password once, when it is added. A PKCS#12 file (`.p12` or `.pfx`, as browsers,
  Windows and many PKIs export them) holds both: choose it as the certificate, and its password as the file password.
  Using it needs the store unlocked. The list also offers [PKCS#11 token keys](#pkcs11-tokens), see below.

The top bar shows *TLS, entity verified* when the entity's certificate was verified. TLS 1.2 or newer is used.

**The simulated entity** serves TLS too: tick **TLS** with the simulated entity chosen. It gets a fresh CA and an
entity certificate for its address on each start, and the connection trusts that CA, so the whole path, including
the host-name check, can be tried without hardware. When a client certificate is chosen, the simulated entity asks
for it and accepts that certificate.

**A client key on a PKCS#11 token.** Python's TLS takes keys from files only, so a key that never leaves its token
needs OpenSSL 3 with the [pkcs11-provider](https://github.com/latchset/pkcs11-provider) loaded in the OpenSSL
configuration (`OPENSSL_CONF`), pointing at the same PKCS#11 module as the key store entry. CANExplorer then hands
OpenSSL a "PKCS#11 PROVIDER URI" file naming the key (`pkcs11:token=…;object=…;type=private`, with the PIN), written
readable by you only and deleted at once, and the certificate read from the token. Without the provider, which is
the case for the Python builds of the installers, connecting stops with an explanation; the key is never copied off
the token either way.

To decrypt a DoIP TLS session in a capture (e.g. in Wireshark), set the `SSLKEYLOGFILE` environment variable
before starting CANExplorer: the session secrets are appended to that file in the NSS key log format. Anyone with
the file can read those sessions.

## TLS in Ethernet captures

**TLS key log…** in the [Ethernet capture](ethernet.md) tool decrypts TLS sessions of the capture — DoIP over TLS
on port 3496, or any other — with a key log in the `SSLKEYLOGFILE` format (`CLIENT_RANDOM` lines for TLS 1.2, the
`*_TRAFFIC_SECRET` lines for TLS 1.3), as CANExplorer writes for its own DoIP sessions, and as browsers, curl and
other OpenSSL/NSS programs write. Packets that complete records show what they carried, e.g.
`[TLS decrypted] diagnostic message`, and the details pane lists the records with a preview of the plaintext.
Without a key log, TLS packets are shown as *TLS* with their record type.

Supported: TLS 1.2 and 1.3 with AES-GCM or ChaCha20-Poly1305 (the AEAD suites, which TLS 1.3 requires and DoIP
uses), and TLS 1.3 key updates. The capture must include the session's handshake (its ClientHello and ServerHello).
A session the key log has no secrets for, or that uses another suite, is reported, not guessed.

The same key log decrypts **DTLS 1.2** over UDP (RFC 6347), e.g. SOME/IP secured with DTLS: a UDP flow is taken as
DTLS from its ClientHello on, each datagram is decrypted on its own (loss and reordering do not matter), and what a
record carried is decoded, e.g. SOME/IP messages with their E2E checks, shown as `[DTLS decrypted] …`. Fragmented
handshake messages are put together. Supported: AES-GCM and ChaCha20-Poly1305, checked against sessions recorded
from OpenSSL. DTLS 1.3 records are recognised and labelled, not decrypted (see [Limitations](#limitations)).

## Seed/key algorithms

UDS security access needs the manufacturer's seed/key algorithm (see [Diagnostics](diagnostics.md#security-access)).
Add the Python file defining `compute_key(level, seed)` as a *Seed/key algorithm*: it is checked to compile and to
define `compute_key`, then kept encrypted in the key store (the algorithm and its constants are secrets). In the
Diagnostics and GMLAN views, **From Security Manager** chooses it instead of a file; the store must be unlocked when
it is used. The same button lists the security profiles that compute keys (`profile:<name>`). Scripts can load
either with `can_explorer.core.diagnostics.uds.load_key_source('keystore:<name>')` or `load_key_source('profile:<name>')`.

### Seed/key algorithm recovery

If you have captured seed/key pairs (from a trace or from the seed analysis) but not the algorithm,
`can_explorer.core.security.seedkey_crack.crack()` tests a series of hypotheses against the pairs and reports
every algorithm that predicts held-back verification pairs correctly. The [MCP interface](mcp.md) exposes
the same as the `crack_seed_key` tool.

The families tested, cheapest first:

| Family | What it checks |
|---|---|
| Identity | key = seed, reversed, or bitwise complement |
| Constant XOR | key = seed XOR a fixed value |
| Constant ADD / SUB | key = seed + or &minus; a fixed value (mod 2^n) |
| Per-byte XOR | each key byte XORed with a fixed mask byte |
| Per-byte ADD | each key byte added to a fixed mask byte (mod 256) |
| Bit rotation | key = rotate_left or rotate_right(seed, n) |
| Byte shuffle | key bytes are seed bytes in a fixed permutation |
| GF(2) linear | key = M &middot; seed &oplus; c, a bit-matrix transform (covers CRC-based and LFSR schemes) |
| Per-byte lookup | each key byte is a fixed function of the corresponding seed byte |
| AES-based KDF | key = AES-ECB, CMAC-AES, HMAC-SHA-256 or HMAC-SHA-256(level &vert;&vert; seed) with a candidate master key (see below) |
| LFSR | key bits are the continuation of an LFSR seeded by the seed bits (Berlekamp&ndash;Massey recovery) |

Pairs are split 75/25 into fit and verify sets (minimum 2 verify pairs). A match is reported only
when it predicts **every** verification pair correctly, so the tool does not guess. At least 3 pairs
are needed; the GF(2) family needs at least 8&times;*seed_length*&nbsp;+&nbsp;2.

**AES-based KDF hypotheses.** Many automotive ECUs derive the key from the seed using AES, CMAC or HMAC with a
fixed master key. Because brute-forcing a 128-bit key is infeasible, the tool tests *candidate keys* you supply
(from a key store, a leaked list, or extracted from firmware). Pass them as `candidate_keys` to `crack()` or to
the MCP tool `crack_seed_key`. When no candidates are given and the seeds are at most 16 bytes long, a small set
of well-known default and test keys (all-zeros, all-ones, 0x00..0x0F, etc.) is tried automatically. The patterns
tested for each candidate are:

- `key = AES_ECB(candidate, zero_padded(seed))`
- `key = AES_ECB(candidate, PKCS7(seed))`
- `key = AES_ECB(candidate, seed XOR candidate)`
- `key = CMAC_AES(candidate, seed)`
- `key = HMAC_SHA256(candidate, seed)`
- `key = HMAC_SHA256(candidate, level_byte || seed)`

**LFSR hypothesis.** Some ECUs use an LFSR-based scrambler: the seed bits seed the register and the key bits are
the output. The tool runs Berlekamp&ndash;Massey over GF(2) on the concatenated seed+key bit sequence of the
first pair to recover the shortest LFSR, then verifies it against all other pairs.

### Cracking in the Security Manager dialog

The **Crack seed/key** section of the Security Manager dialog lets you paste hex seed:key pairs (one per line,
e.g. `AABBCCDD:11223344`), press **Crack** and see the matched algorithms and their parameters. This is the
same analysis the `crack_seed_key` MCP tool and `can_explorer.core.security.seedkey_crack.crack()` perform.

Manufacturer seed/key algorithms are proprietary. The tool tests hypotheses from captured pairs; it
does not ship or guess algorithms and cannot recover transforms it has no hypothesis for.
A confirmed match produces a `compute_key(level, seed)` callable that can be plugged
into the Diagnostics view or into `UdsClient.security_access()`.

## Security profiles and key servers

A **security profile** supplies manufacturer-specific security from outside the key store: SecOC keys or complete
authenticators, freshness values, seed/key, and the certificates and signatures of UDS Authentication. It may hold
the secrets itself (a plug-in delivered by the manufacturer), or fetch or compute them elsewhere — a key server or a
hardware security module — so they never reach this computer. The **Security profiles** section of the Security
Manager lists the loaded profiles with what each can do.

Where they are used:

- **SecOC**: the profiles are asked for a PDU's key before the key store; the first one with an answer is used. A
  profile computing the authenticator itself verifies and secures frames without giving out the key.
- **Freshness values**: a profile's freshness value manager replaces the counters (or the trip/reset counters);
  a [security add-on](security-addons.md) can instead offer named managers to choose per PDU.
- **Seed/key**: **From Security Manager** in the Diagnostics and GMLAN views (and so flashing).
- **UDS Authentication**: a profile with a certificate appears in the **Certificate** list, signing the proof of
  ownership itself; profiles that prove challenges, or sign, appear in the **Key** list of
  [challenge-response](diagnostics.md#challenge-response). A profile with `session_provider` turns the session key
  information of an authentication into the key protecting [secured transmission](diagnostics.md#session-keys).

Using a profile's keys and signatures is recorded in the [audit log](#audit-log).

The profiles are asked in order — **key servers first** (each answering from its
[offline tickets](#offline-tickets) when it cannot be reached), then the other profiles in the order they were
loaded, then the key store — and the first answer is taken. When none answers, the error lists why each one did not
(*no answer*, an error, *unavailable* with the reason), instead of only "no profile". Next to the single profiles,
**From Security Manager** offers *Any security profile, in turn* (the key source `profile:*`) when several profiles
compute keys.

### Writing a profile

!!! note
    For anything you give to others, write a [security add-on](security-addons.md): one installable package with a
    versioned API and a conformance kit. Profile files and the `can_explorer.security_profiles` and
    `can_explorer.oem_token_providers` entry points keep working, but are deprecated for new work.

**Load Profile…** loads a Python file defining `profile` (an object) or `create_profile()` (returning one). It is
loaded again at the next start, until **Remove**. The object has a `name`, optionally a `description`, and any of
these methods; the ones it lacks are not offered:

```python
class Profile:
    name = 'OEM bench'
    description = 'Keys of the bench ECUs'

    def secoc_key(self, pdu: str, data_id: int | None):
        """(key, algorithm) for a secured PDU: algorithm 'cmac-aes', 'hmac-sha256' or '' for the ARXML's; or None."""
        return (bytes.fromhex('000102030405060708090A0B0C0D0E0F'), '') if pdu == 'SecuredStatus' else None

    def secoc_authenticator(self, pdu: str, data_id: int | None, data: bytes) -> bytes | None:
        """The full MAC over the data to authenticate (instead of secoc_key: the key stays here)."""

    def freshness(self):
        """A freshness value manager, as in core/security/secoc_check.py (e.g. TripResetFreshness), or None."""

    def compute_key(self, level: int, seed: bytes) -> bytes | None:
        """UDS security access."""

    def certificate(self):
        """The tester certificate for UDS Authentication (a cryptography x509.Certificate)."""

    def sign(self, data: bytes, scheme: str) -> bytes:
        """The proof of ownership: the signature over the ECU's challenge, e.g. scheme 'ecdsa-sha256'."""

    def prove_challenge(self, challenge: bytes, algorithm_indicator: bytes) -> bytes | None:
        """The proof for authentication by challenge-response (None: sign the challenge instead)."""

    def verify_challenge(self, challenge: bytes, proof: bytes, algorithm_indicator: bytes) -> bool | None:
        """Whether the ECU's proof over our challenge verifies (bidirectional challenge-response)."""

    def session_provider(self, context):
        """The SecuredDataTransmission provider for an authentication's session key (context: a SessionContext with
        the session key info, challenges, certificates, ephemeral keys), e.g. MacProvider(unwrapped_key, 'aes-cmac')."""

    # Optional: an action policy (see "Roles and action policy")
    actions = {'flash': ['role:flash']}

    def roles(self) -> set:
        """What the user may do, e.g. {'role:flash', 'scope:diag.write'}."""


profile = Profile()
```

A method answering `None` has no answer for that request, and the next source is tried. Errors are raised as
`can_explorer.core.security.security_profiles.SecurityProfileError` and shown as the reason. Installed packages can register
a profile factory in the entry point group `can_explorer.security_profiles`; those load at start and are not removed
from the dialog.

!!! warning
    Loading a profile executes its code with your permissions. Only load profiles you trust.

### Key servers

A **Key server** entry (in **Add**) connects to a server over HTTPS: its **URL**, the bearer **token** it expects
(kept encrypted with the other secrets) and, optionally, *trusted certificates* its HTTPS certificate is checked
against (otherwise the system's certificates are used). While the key store is unlocked, each key server is a
security profile of the same name. Seed/key, certificates, signatures and challenge-response proofs are computed by
the server at each use, so the private keys and algorithms stay with it. SecOC keys cannot wait for a server on
every frame: they are fetched once, when first needed, and kept in memory only (never written to disk) until the
store is locked or the keys change.

The server answers this REST API (JSON bodies, bytes as hex); it implements the endpoints it supports and answers
404 for the others:

| Request | Body | Answer |
|---|---|---|
| `GET /secoc/keys` | | `{"keys": [{"scope": "*", "key": "<hex>", "algorithm": ""}]}`, scopes as for [SecOC keys](#secoc-in-the-trace) |
| `POST /uds/key` | `{"level": 1, "seed": "<hex>"}` | `{"key": "<hex>"}` |
| `GET /auth/certificate` | | `{"certificate": "<PEM>"}` |
| `POST /auth/sign` | `{"data": "<hex>", "scheme": "ecdsa-sha256"}` | `{"signature": "<hex>"}` |
| `POST /auth/prove` | `{"challenge": "<hex>", "algorithm_indicator": "<hex>"}` | `{"proof": "<hex>"}` |
| `POST /auth/verify` | `{"challenge": "<hex>", "proof": "<hex>", "algorithm_indicator": "<hex>"}` | `{"valid": true}` |
| `POST /tickets` | `{"scope": {"vin": [...], "pdus": [...]}, "valid_for": "P3D"}` | `{"ticket": "<JWS>"}`, see [offline tickets](#offline-tickets) |
| `GET /tickets/signer` | | `{"certificate": "<PEM>"}`, the certificate tickets are signed with |

Each request carries `Authorization: Bearer <token>` when a token is set. A server without `/auth/prove` makes
challenge-response proofs with `/auth/sign`. Use `https://`; `http://` is accepted for local test servers only.
`can_explorer.core.security.security_profiles.KeyServerProfile(name, url, token)` is the same client for scripts.

### Signing in with OAuth 2.0

A key server behind a company's identity provider needs no static token. Choose its **Authentication** when adding
it:

- **OAuth: client credentials** (RFC 6749 §4.4), for a bench computer with an account of its own: the **token
  endpoint**, the **client ID** and the **client secret** (kept encrypted), and a **scope** if the provider wants
  one. Access tokens are fetched when needed and renewed before they expire.
- **OAuth: sign in on the web** (the device authorization grant, RFC 8628), for a person using their own account:
  the token and **device** endpoints and the client ID. **Sign In…** next to the key server in **Security profiles**
  shows a web address and a code; open the address in any browser, enter the code and sign in as the identity
  provider asks (password, multi-factor, single sign-on). The Security Manager notices when it is done. The refresh
  token it receives is kept encrypted, so later sessions need no new sign-in until the provider ends it; then the
  key server shows *not signed in* again. **Sign Out** forgets it.

Access tokens are only held in memory. When the key server refuses one (HTTP 401), a new one is fetched and the
request tried once more. Only the standard OAuth parameters are used, so any provider that implements these RFCs
works (most do: Microsoft Entra ID, Okta, Keycloak, Auth0, Google). The client authenticates with HTTP Basic when it
has a secret and with its client ID only otherwise.

### Slow or unreachable key servers

Key server requests never freeze the application: they run on a small pool of worker threads, and the diagnostics
(seed/key, certificate signatures, challenge-response proofs) wait for them without blocking the window. Each key
server has its own **Requests** settings (when adding it, or with **Settings…** next to it in **Security
profiles**):

- a **timeout** for one attempt (5 s unless changed);
- **retries** (2 unless changed) after network errors, HTTP 5xx and HTTP 429, waiting longer each time (0.5 s,
  then 1 s, …, at most 8 s, with a random addition so that many testers do not retry in step). A `Retry-After` header
  is honoured, up to 8 s;
- a **circuit breaker**: after three failed requests in a row the server is not asked for 30 s, so a dead server
  costs one timeout rather than one per request. Its row shows *unreachable* meanwhile; then one request probes it.

A refusal (HTTP 4xx other than 429) is not retried: the server is up and said no. SecOC keys are fetched ahead in
the background when a connection starts and when the keys change, so verifying frames never waits for the network.

### Offline tickets

Workshops without network, shielded test benches and test drives can still use a key server's material: **Offline…**
next to the key server fetches an **offline ticket** while online, and the ticket answers when the server cannot be
reached, until it expires. Choose what the job needs:

- **Vehicles (VIN)**, **ECUs** and **SecOC PDUs** narrow the ticket (empty: what the server allows);
- **Capabilities**: `secoc_key`, `certificate`, `sign`, `prove_challenge` (empty: all the server puts in);
- **Valid for**: 12 hours to 7 days (an ISO 8601 duration for the server, e.g. `P3D`).

A ticket can carry SecOC keys, a (short-lived) tester certificate with a delegated private key for
[Authentication](diagnostics.md#authentication-0x29) by certificate exchange, and a shared key for challenge-response.
Seed/key answers cannot be prepared ahead (the seed is random each time): security access needs the server, or a
security add-on that computes keys from what the ticket carries.

The ticket is kept encrypted in the key store (an *Offline ticket* entry) and listed with its validity; the key
server's row shows *offline until …*, and a notice warns a day before it expires. Each use is an `offline-use` record
in the [audit log](#audit-log) (ticket, capability, PDU — never the material); a ticket's SecOC key counts one use
per PDU, not one per frame. **Remove** deletes a ticket.

How a ticket is checked:

- It is a JWS (RFC 7515) with JWT claims (RFC 7519), signed by the key server with **ES256** (ECDSA P-256) or
  **EdDSA** (Ed25519). Every other algorithm — `none`, HMAC, RSA — is refused, as is any `crit` header.
- The signature is checked against the server's ticket-signing certificate, **pinned** in the key server entry when
  the first ticket is fetched (from `GET /tickets/signer`, over the server's HTTPS connection), and checked again
  each time the ticket is loaded. An altered ticket, one signed by another key, an expired one (60 s clock leeway)
  or one not valid yet is refused with the reason.
- `max_uses`, when the server sets it, is counted here. Like the VIN and ECU scope, it is a guard against
  mistakes: whoever has the key store password has the ticket's material until it expires.

A key server issues tickets with `POST /tickets`; the ticket's claims are `iss`, `sub`, `jti`, `nbf`, `exp`, the
`scope` asked for, optional `max_uses` and `roles`, and `material`:

```json
{
  "secoc_keys": [{"scope": "SecuredStatus", "key": "<hex>", "algorithm": ""}],
  "certificate": "<PEM>",
  "private_key": "<PEM>",
  "auth_key": {"key": "<hex>", "mac": "hmac-sha256"},
  "extra": {}
}
```

`can_explorer.core.security.offline_tickets.issue(private_key, claims)` signs a ticket, for a server written in
Python or a test. A server with an HSM keeps the signing key there and only needs the JWS format above.

### Roles and action policy

The back end decides who may flash, code, write or unlock; CANExplorer enforces what it says. A key server's
**Action policy** (when adding it, or with **Settings…**) maps actions to the roles or scopes that allow them:

```json
{"flash": ["role:flash"], "coding": ["role:coding"], "0x2E": ["role:engineering", "scope:diag.write"],
 "secoc-send": ["role:secoc"], "gateway-unlock": ["role:sgw"]}
```

| Action | Checked when |
|---|---|
| `flash` | a flash job starts |
| `coding` | a coding record is written |
| `secoc-send` | a secured PDU is secured for sending (transmit, restbus, scripts, attack frames) |
| `gateway-unlock` | a gateway token is requested from an [OEM portal](#oem-right-to-repair-tokens) |
| `0x2E`, `0x31`, … | any UDS request of that service, whatever sends it |

A requirement is `role:<name>`, `scope:<name>` or a bare role name; the user needs any one of them. The roles come
from the OAuth access token or ID token (the claim named in **Roles claim**, `roles` by default; a dotted name such as
`realm_access.roles` reaches into an object), the scopes from its `scope`/`scp` claim, and the `roles` of the key
server's valid offline tickets — so the policy holds offline too. Actions no profile maps are not restricted: without
an action policy nothing changes. A [security profile](#writing-a-profile) may have a policy as well, with an
`actions` attribute and a `roles()` method; when several profiles map an action, one allowing it is enough.

The Security Manager lists the mapped actions and whether you may run them now. A refused action stops with the
missing role (*flash is not allowed: OEM requires role:flash*) and is recorded in the audit log (a refusal repeated
for every frame, once a minute). This is a guard against mistakes — flashing with the wrong account, writing on the
wrong car — not a defence against a hostile local user: the token's claims are read here without checking its
signature (the key server checks it), and the code runs on the user's own computer. An opaque (non-JWT) access token
carries no readable roles; then only the tickets' roles count.

### A minimal key server

The standard library is enough for a key server on a bench; it answers SecOC keys and seed/key, and 404 for the
other endpoints. Put it behind HTTPS (a reverse proxy, or `ssl.SSLContext.wrap_socket` on its socket) before the
token crosses a network:

```python
"""A minimal key server for a bench: SecOC keys and seed/key, behind a bearer token (standard library only)."""

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = os.environ['KEY_SERVER_TOKEN']
SECOC_KEYS = [{'scope': '*', 'key': '000102030405060708090A0B0C0D0E0F', 'algorithm': 'cmac-aes'}]


def compute_key(level: int, seed: bytes) -> bytes:
    return bytes(b ^ 0xFF for b in seed)  # Your algorithm stays on the server


class KeyServer(BaseHTTPRequestHandler):
    def answer(self, code: int, body=None):
        data = json.dumps(body or {}).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def authorised(self) -> bool:
        if self.headers.get('Authorization') == f'Bearer {TOKEN}':
            return True
        self.answer(401)
        return False

    def do_GET(self):
        if not self.authorised():
            return
        if self.path == '/secoc/keys':
            return self.answer(200, {'keys': SECOC_KEYS})
        self.answer(404)  # Endpoints a server does not offer

    def do_POST(self):
        if not self.authorised():
            return
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if self.path == '/uds/key':
            key = compute_key(body['level'], bytes.fromhex(body['seed']))
            return self.answer(200, {'key': key.hex()})
        self.answer(404)


ThreadingHTTPServer(('127.0.0.1', 8443), KeyServer).serve_forever()
```

Add it in the Security Manager as a key server with the URL `http://127.0.0.1:8443` (on this computer) and the
token, and choose it with **From Security Manager** for security access.

## PKCS#11 tokens

A **PKCS#11 token key** uses a tester certificate whose private key is on a smart card, a USB token or a hardware
security module, through the vendor's PKCS#11 module (a shared library such as `opensc-pkcs11.so`, the token's
`.dll` on Windows, or SoftHSM's for tests). Enter the **module**, the **token** label, the **key** label (of the
private key and of its certificate, which share it) and the **PIN** (kept encrypted). While the store is unlocked
the token is a security profile: it appears in the **Certificate** list of the Diagnostics view's Authentication
(certificate exchange) and in the **Key** list of challenge-response, and signs the proofs of ownership itself, so
the private key never leaves the token.

| Scheme | PKCS#11 mechanism |
|---|---|
| ECDSA with SHA-256 (DER or raw r ‖ s) | `CKM_ECDSA_SHA256`; its r ‖ s output is DER-encoded for the DER scheme |
| RSASSA-PSS with SHA-256 | `CKM_SHA256_RSA_PKCS_PSS`, MGF1 with SHA-256, a 32-byte salt |
| RSASSA-PKCS1-v1_5 with SHA-256 | `CKM_SHA256_RSA_PKCS` |
| Ed25519 | `CKM_EDDSA` (PKCS#11 v3.0) |

A session is opened for each signature and closed after it, so a token can be removed and inserted again between
uses. PKCS#11 needs the python-pkcs11 package, which the installers do not contain yet: run from source with
`uv sync --extra pkcs11`.
Tokens are used for UDS Authentication and image signing, and as the client key of DoIP over TLS where OpenSSL has
the pkcs11-provider (see [TLS for DoIP](#tls-for-doip)).

## OEM right-to-repair tokens

A modern vehicle places a **security gateway** between the diagnostic connector and the internal buses, so a
third-party tool cannot reach the ECUs behind it without authenticating. The gateway is not something to work
around: the legitimate path — the one the manufacturer's own tools use, and the one right-to-repair legislation
provides for independent shops — is to obtain a short-lived access token from the OEM's right-to-repair portal and
present it. The shop authenticates to the portal with its own account, identifies the vehicle, and the portal
issues a time-limited token.

An **OEM credentials** entry — added in this dialog under **Add** like any other entry — keeps that portal login
(a username and password, or a bearer access token) encrypted in the key store, named for the **provider** that
uses it. A *token provider* is a small plug-in that knows one
OEM's portal: given the credentials and a vehicle (VIN, make), it requests a token. CANExplorer ships the portal
side as two building blocks a provider is built from — an **OAuth 2.0** provider (for portals built on OAuth, such
as those reached through a sign-in) and a plain **REST** provider (a single request that returns a token) — and
loads providers that installed packages register through the `can_explorer.oem_token_providers` entry point, so a
provider for a specific portal (for example an SGW unlock portal) can be added without changing CANExplorer.

What CANExplorer does **not** do is guess how a token is presented to a particular OEM's gateway: the exact
service and byte layout of a gateway unlock are manufacturer-specific and often paywalled, and are not fabricated
here (see the [reverse-engineering honesty note](reverse-engineering.md)). A provider that knows a specific portal
supplies that recipe itself; without one, the obtained token is handed back for you to present through whatever
documented mechanism the vehicle uses. The token's secret value never appears in logs, the system report or the
[MCP interface](mcp.md) — the MCP `oem_token_providers` and `request_oem_token` tools return only a provider list
and a token's metadata (its OEM, kind, scope and lifetime).

## Signing flash images

Flash images are signed and verified with keys the Security Manager holds: a **TLS client certificate** entry (its
private key in the key store), or `profile:<name>` — a [PKCS#11 token](#pkcs11-tokens), a key server or a security
add-on — so the private key can stay on a token or a server.

```bash
can-sign sign app.hex --key "Release signer" --scheme ecdsa-sha256      # writes app.hex.sig.json
can-sign verify app.hex --trusted "OEM CA"                              # exit status 0 when it verifies
```

The MCP tools `sign_image` (control tier) and `verify_image` (read-only) do the same. The schemes are ECDSA
P-256/SHA-256, Ed25519 and RSA-PSS/SHA-256, and the post-quantum **ML-DSA-44/65/87** (FIPS 204) where the installed
`cryptography` package provides them (version 46 and newer): extra choices for keys and certificates made for them,
never the default. What is signed is the SHA-256 digest of the image's memory contents —
the segments in ascending address order, each as address (8 bytes) | length (8 bytes) | data — so the same contents
in Intel HEX, S-record or binary give the same signature. The detached signature file (JSON) holds the scheme, the
digest, the signature and the signer's certificate. Verifying checks the digest, that the certificate is valid now
and is trusted (one of the trusted certificates, or issued directly by one), and the signature; signing is recorded
in the [audit log](#audit-log).

The [flash sequence](flashing.md#signed-images) checks the signature before erasing (`verify-local`) and sends it
to the ECU (`signature`). Where an ECU expects the signature — the routine, the DID, a container format — is
manufacturer specific; the built-in container is the detached file and the raw signature bytes, and
[security add-ons](security-addons.md) supply others (`image_container`).

## SHE key provisioning

ECUs with a SHE-compatible HSM (Secure Hardware Extension: many automotive microcontrollers) take new keys — SecOC
keys among them — through the SHE **memory update protocol**: the tester sends messages M1 (UID, key slot, the
authorising key's slot), M2 (the new key with its counter and flags, encrypted with a key derived from the
authorising key) and M3 (a CMAC over both); the ECU answers M4 and M5, which prove that it stored that key with that
counter. Built in (`core/security/she.py`) from the HIS SHE functional specification v1.1 as republished by AUTOSAR
(AUTOSAR_TR_SecureHardwareExtensions): the AES Miyaguchi-Preneel key derivation, M1–M5, and the check of the ECU's
M4/M5. The specification's test vectors (§4.13.2.4, §4.13.2.5, §4.13.2.10, §4.13.2.11) are part of the tests.

A **SHE key** entry (in **Add**) holds a key for one slot (MASTER_ECU_KEY, BOOT_MAC_KEY, KEY_1…KEY_10, RAM_KEY), the
ECU's UID (empty for the wildcard, which ECUs accept unless the slot's WILDCARD flag forbids it), the protection
flags and the last counter written. Each update uses a bigger counter — SHE refuses a counter that is not newer —
and the counter is recorded once the ECU's M4/M5 prove the update. The key that authorises it (usually the
MASTER_ECU_KEY entry) is another SHE key entry. In a script:

```python
from can_explorer.core.security import keystore, she

store = keystore.default_store()  # Unlocked
counter = await she.provision(store, 'SecOC key 1', 'Master ECU key', send=she.routine_transport(uds, 0xF100))
```

`send(m1, m2, m3)` delivers the messages and returns the ECU's (M4, M5). How an ECU receives them — a
RoutineControl, a WriteDataByIdentifier, an XCP command or a manufacturer service — is not part of SHE.
`routine_transport` is a convention (option record M1 | M2 | M3, status record M4 | M5) for ECUs or simulations
built that way; others need their manufacturer's recipe, typically from a security add-on. A provisioning key server
can make M1–M5 itself so that neither key reaches this computer: `POST /she/update` with the server's key name, the
UID, the slot, the authorising slot and the flags, answering `{"m1": …, "m5": …, "counter": …}`
(`KeyServerProfile.she_update`). Keys never appear in the audit log; updates are recorded with the entry and counter.

!!! warning
    The WRITE_PROTECTION flag makes a key permanent: the slot can never be written again and the HSM can no longer
    be reset to its factory state. Only set it when you are certain.

## Security events

The **Security events** page of a connection collects what suggests an attack or a misbehaving node, as frames
arrive:

![Security events: unknown identifiers and refused security access and authentication, repeated invalid keys marked high](../assets/screenshots/security-events.png)

| Event | When |
|---|---|
| SecOC verification failed | A secured PDU's MAC or freshness value does not verify |
| E2E check failed | The CRC of an E2E-protected signal PDU of an ARXML does not match |
| Unknown identifier | A frame the signal database does not define (only with a database) |
| Frames faster than their cycle time | A database message arrives in less than half its cycle time after the previous one — typically injected frames competing with the real sender |
| Security access or authentication refused | A (single-frame) negative response refusing security access or authentication: securityAccessDenied, invalidKey, exceedNumberOfAttempts, requiredTimeDelayNotExpired, authenticationRequired, or an Authentication NRC — repeated ones suggest someone trying keys or certificates |

Events of the same kind and identifier are counted together, with the time of the first and the last; an event
repeating 3 times within a second becomes *high* severity. Frames CANExplorer sends itself are not counted.
**Export…** writes the events as CSV or JSON, e.g. as evidence for a cybersecurity test report. This is a monitor
for benches and analysis, not an intrusion detection system: it records, it does not react.

E2E and SecOC are also checked for the PDUs inside container frames (ARXML container I-PDUs); the event names the
container's identifier and the contained PDU.

The [Ethernet capture](ethernet.md) tool has its own **Security events** (in its toolbar), from the packets of the
capture:

| Event | When |
|---|---|
| E2E check failed | A SOME/IP message with an [E2E protection](someip.md#end-to-end-protection-e2e) fails its check |
| IPsec or MACsec integrity check failed | A protected packet the key store has an association for does not verify (a wrong key, or a changed packet) |
| TLS record failed to decrypt | A record of a session the key log has secrets for does not decrypt |
| DoIP routing activation refused | A DoIP entity refuses a tester's routing activation |
| Security access or authentication refused | A UDS response over DoIP refusing security access or authentication |
| SOME/IP service not offered | A SOME/IP message of a service Service Discovery never offered (only once SD was seen) |

## Audit log

The security manager keeps an audit log of what it was used for: creating, unlocking and locking the key store,
entries added, removed, exported and imported, keys used to secure or check SecOC frames, TLS client certificates,
seed/key algorithms and authentication certificates used, security profiles loaded and the keys, seed/key and
signatures they supplied (a profile's SecOC key once per PDU), UDS authentications, security access tests, SecOC attack
frames sent, revocation lists applied, offline tickets fetched, used (`offline-use`) and removed, ticket signers
pinned, and actions the policy refused. The Security Manager shows the latest records; **Verify** checks the
log, **Export…** copies it (JSON lines).

Each record is chained to the one before with an HMAC-SHA-256 under a key kept encrypted in the key store, so a
record that was changed, removed or moved shows when the log is verified (with the store unlocked). Records written
while the store is locked — a failed unlock, for instance — cannot be signed; they are chained with SHA-256 only and
counted as *unsigned*. The log shows that its recorded history was not altered; it cannot prove that nothing was cut
off its end, nor that nothing happened that was not recorded. It is stored next to the key store
(`keystore-audit.jsonl`).

### Signed security reports

**Write report…** under the audit log writes a signed report of the session, as evidence for ISO/SAE 21434 or
UN R155 work: the audit log with the result of its chain check (and so the security tests, SecOC attack frames and
authentications it records), and the [security events](#security-events) of every connection and of the Ethernet
view. Choose the client certificate entry that signs it and the scheme. Two files are written: the JSON document,
which is the evidence, and a readable HTML view of it (not signed).

The JSON document is CANExplorer's own format: `{"format": "canexplorer-security-report", "version": 1, "report":
{…}, "signature": {"scheme", "value", "certificate", "signer"}}`; the signature covers the `report` object as
canonical JSON (sorted keys, no whitespace, UTF-8). `core/security/compliance_report.py` has `verify(document,
trusted)`, which checks the signature and, with trusted certificates, the signer's certificate as for image
signatures. The report carries no key or secret. It shows that these records came from the tool and were not
changed after signing; it is not a certification and claims no conformity.

## Algorithms

Every algorithm the security manager uses, and where (a post-quantum inventory: what to replace when the vehicle
side moves on):

| Where | Algorithms | Post-quantum |
|---|---|---|
| Key store, keychain | scrypt (key derivation), AES-256-GCM (entries), HMAC-SHA-256 (audit chain) | Symmetric: not affected in practice |
| SecOC | AES-CMAC (128/192/256), HMAC-SHA-256 | Symmetric |
| SOME/IP and signal E2E | CRC-8/16/32/64 of the AUTOSAR profiles | Not cryptographic |
| UDS 0x29 certificate exchange and challenge-response | ECDSA P-256/SHA-256 (DER or r ‖ s), Ed25519, RSA-PSS and RSA-PKCS1 v1.5 with SHA-256; HMAC/CMAC for shared keys; HKDF-SHA-256 session keys | ML-DSA-44/65/87 where available |
| Image signing, signed reports | ECDSA P-256, Ed25519, RSA-PSS (SHA-256) | ML-DSA-44/65/87 where available |
| Offline tickets | JWS ES256, EdDSA | Not yet: the JOSE names for ML-DSA are still drafts |
| SHE key update | AES-128 CMAC and Miyaguchi-Preneel KDF (SHE v1.1) | Symmetric |
| TLS for DoIP, key servers | Whatever OpenSSL negotiates, TLS 1.2+ | OpenSSL 3.5+ offers the hybrid X25519MLKEM768 group in TLS 1.3 by itself |
| Captured TLS and DTLS 1.2 | AES-GCM, ChaCha20-Poly1305; TLS 1.2 PRF, TLS 1.3 HKDF | Independent of the key exchange |
| IPsec | AES-GCM (8/12/16-byte ICV), AES-CBC, HMAC-SHA-1-96/-256-128/-384-192/-512-256 | Symmetric |
| MACsec | GCM-AES-128/256 and the XPN suites | Symmetric |
| Add-on and ticket signatures | Ed25519/ECDSA (`RECORD.jws`, tickets) | As offline tickets |

ML-KEM (FIPS 203) has no use of CANExplorer's own yet: no key exchange is done outside TLS, where OpenSSL chooses.

## Security setup in workspaces

A [workspace](workspaces.md) saves which key servers (by URL), PKCS#11
keys (by token and key label), trusted certificate sets (by fingerprint) and security add-ons (by name and version)
the project uses, never a key, token, PIN or private certificate. Opening it on another computer lists what that
user's key store lacks or has differently ("Key server 'OEM' (https://…) is not in your key store; add it and sign
in"); nothing is added automatically, since adding a key server means signing in.

## IPsec and MACsec in Ethernet captures

With IPsec or MACsec associations in an unlocked key store, the [Ethernet capture](ethernet.md) tool decrypts the
protected packets it has keys for and decodes what they carried (SOME/IP, DoIP, …): the packet list shows the
inner packet with a note such as `[ESP SPI 0x00001000 (Lab ESP) decrypted]`, and the details pane adds a
**Decrypted** branch dissecting it. A packet that cannot be decrypted says why (no association for its SPI, an
integrity check that failed — usually a wrong key). The toolbar shows how many associations are in use; unlocking
the store decrypts an already opened capture again.

**IPsec ESP** associations are selected by SPI. Supported:

| Encryption | Key | Integrity |
|---|---|---|
| `aes-gcm` (RFC 4106, 8, 12 or 16-byte ICV) | 16, 24 or 32 bytes followed by the 4-byte salt | none (built in) |
| `aes-cbc` (RFC 3602) | 16, 24 or 32 bytes | `hmac-sha256-128`, `hmac-sha384-192`, `hmac-sha512-256` (RFC 4868) or `hmac-sha1-96` (RFC 2404) |
| `null` (RFC 2410) | none | as for `aes-cbc` |

Tunnel mode (an inner IPv4 or IPv6 packet) and transport mode both work, over IPv4 and over IPv6, also behind
IPv6 extension headers (hop-by-hop, routing, destination options; the details pane lists them). On Linux,
`ip xfrm state` shows the SPIs and keys of the associations of a test setup (`aead rfc4106(gcm(aes)) 0x<key and
salt> 128` for AES-GCM with a 16-byte ICV, `… 64` or `96` for the shorter ones).

**Extended sequence numbers** (ESN, RFC 4303 §2.2.1; `flag esn` in `ip xfrm state`): tick *Extended sequence
numbers*. Only the low 32 bits of the 64-bit sequence number are sent; the high half is recovered from the order of
the packets (RFC 4303 Appendix A) and confirmed by the integrity check, which covers it, so a capture that crosses a
wrap of the low half keeps decrypting. The label shows the full number (`seq 4294967298`).

**AH** (Authentication Header, RFC 4302): tick *AH (authentication only)* and choose the integrity algorithm and
key. AH packets are verified, with the fields that change on the way (TTL or hop limit, IPv4 TOS and fragment
fields, IPv6 traffic class and flow label, IPv6 options marked as changing) left out as RFC 4302 §3.3.3.1 says, and
the AH header is removed; AH in front of ESP is undone in turn. ESN works for AH too.

**MACsec** associations take the SAK (16 bytes for GCM-AES-128, 32 for GCM-AES-256) and optionally the SCI (the
sender's MAC address and port, 16 hex digits) to use it for one secure channel only. Encrypted and integrity-only
frames are both handled. A frame without an SCI from an end station uses the sender's address and port 1; other
frames without an SCI need an association with the SCI entered.

**MACsec XPN** (the extended packet number suites GCM-AES-XPN-128/256, IEEE 802.1AEbw): tick *Extended packet
numbers* and enter the 32-bit short SCI (SSCI) and the 12-byte salt of the association, as configured with
`ip macsec … ssci … salt …`. The frame carries the low 32 bits of the 64-bit packet number; the high half is
recovered like an ESN. The IV is (SSCI | packet number) XOR salt, as IEEE 802.1AEbw specifies and Linux implements
it; no public XPN test vectors exist, so this path is tested against frames built independently, not against
vectors from the standard.

**A VLAN tag in front of the SecTAG** (an option of some PHYs and switches, "VLAN in clear", not part of 802.1AE)
is accepted: the integrity check is tried with the tag authenticated and without it, and the label says which one
held (`VLAN tag in clear, authenticated`). The decrypted frame keeps the tag.

Nothing here sets up IPsec or MACsec connections: IKE and MKA, which negotiate these keys, are the job of the
operating system or the network equipment. The keys are entered by hand. The capture does show the **MKA** (MACsec
Key Agreement, EAPOL) frames that negotiate them — the key server, the secure channel (SCI), the message number and
the parameter sets such as *Distributed SAK* — but the keys they distribute are wrapped and stay unreadable.

## Limitations

- SecOC: the authentication and freshness algorithms are manufacturer-specific; CMAC/AES and HMAC-SHA-256 are
  built in, and freshness schemes other than a counter need a script. Secured PDUs inside container frames are
  secured when sent from Transmit and test scripts, not by the restbus simulation, and hardware-timed periodic
  sending cannot secure frames. SOME/IP events and methods do not take their SecOC or E2E configuration from an
  ARXML yet (SOME/IP E2E is configured by hand): the ARXML structure is not implemented without a real sample to
  check it against.
- TLS: a client key on a PKCS#11 token needs OpenSSL with the pkcs11-provider configured, which the installers'
  Python does not have; tested only up to that point (not against a real token through the provider). Captured TLS:
  no CBC suites, early data (0-RTT), renegotiation or sessions whose handshake was not captured.
- DTLS: only DTLS 1.2 is decrypted, and only from captures (CANExplorer has no DTLS client: Python's `ssl` has no
  DTLS, and pyOpenSSL was not judged worth a new dependency for it). DTLS 1.3 (RFC 9147) records are recognised and
  labelled: their record number encryption could not be checked against an implementation (OpenSSL has no DTLS 1.3).
  No CBC suites, renegotiation (epochs above 1) or connection IDs (RFC 9146).
- IPsec: algorithms other than those listed (e.g. AES-GMAC, ChaCha20-Poly1305) are not supported; AH with IPv4
  options or behind an IPv6 routing header is not verified (their mutability rules depend on each option); fragmented
  IPsec packets are not reassembled. ESN recovery needs the capture in order around a wrap of the low half.
- MACsec: the XPN suites are checked against independently built frames only (no public test vectors); the salt and
  SSCI are entered, not derived from MKA.
- One key store per user: a [workspace](workspaces.md) names the shared setup but carries no keys (move entries with
  key bundles, or share them through a key server and its offline tickets). A key store held on a team server is not
  offered.
- OEM tokens: CANExplorer obtains and manages the portal token (the OAuth 2.0 and REST building blocks are built
  in); the vehicle-side gateway unlock is provider-supplied and not guessed, so a portal with no provider yields a
  token for you to present by a documented mechanism, not an automatic gateway unlock.
- Key servers: offline tickets cannot answer seed/key (security access needs the server or an add-on), nor check an
  ECU's proof (trusted certificates do that offline). A ticket's VIN and ECU scope is checked against the request only
  where the caller passes them. `can-mcp` on its own does not load key servers; attached to the application it uses
  the application's.
- Action policy: a guard against mistakes, not against a hostile local user; roles are read from JWT access or ID
  tokens and tickets only (no user-info endpoint).
- PKCS#11: tested against a simulated token, not yet against real cards; DoIP TLS uses a token's key only through
  the OpenSSL pkcs11-provider (see TLS above).
  OAuth: the authorization code grant (a browser redirect back to the application) is not offered; use the device
  grant.
- Trip/reset and complete freshness values: CANExplorer acts as a slave (and as a sender in the multi-master
  method); `TripResetMaster` in `core/security/freshness.py` gives a script the master's counters, but there is no
  periodic synchronisation message sender in the GUI. Trip counters are not stored across starts.
- SHE key updates: the transport to the ECU (which service carries M1–M3) is manufacturer specific; the built-in
  `routine_transport` is a convention (option record M1 | M2 | M3, status record M4 | M5), not a standard.
- Image signatures: the built-in container is a detached file and the raw signature bytes; VBF signature blocks
  and OEM containers are not built in (add-ons supply containers).
- CAN XL and CANsec: [CAN XL](can-xl.md) frames are read from Linux SocketCAN interfaces, candump logs and pcap
  captures (not yet in the main trace); frames with the SEC bit are labelled (a CANsec, CiA 613-2, or segmentation, CiA 613-3, header in front of the
  payload); those headers are not expanded or verified, since the CiA specifications are not public.
- Post-quantum: ML-DSA needs `cryptography` 46 or newer; offline tickets and the 0x29 algorithm indicators of the
  simulated ECU stay classical until the JOSE and OID assignments settle.
