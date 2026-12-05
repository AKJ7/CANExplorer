"""A signed security report of a session, as evidence for ISO/SAE 21434 or UN R155 work: what the security manager
was used for (the audit log, with its chain check), the security events seen on the buses, and the results of
security tests. It is CANExplorer's own documented format, signed by the user's key; it is evidence that these
records came from this tool and were not changed afterwards, not a certification or a conformity statement.

The document (JSON):

    {"format": "canexplorer-security-report", "version": 1,
     "report": {"generated": "<ISO time>", "tool": "CANExplorer <version>", "title": "…", "note": "…",
                "period": {"since": "<ISO time or ''>", "until": "<ISO time>"},
                "audit": {"chain": "<audit.Verification.describe()>", "intact": true, "records": [<audit records>]},
                "events": [<security event rows>], "tests": [<test results>]},
     "signature": {"scheme": "ecdsa-sha256", "value": "<base64>", "certificate": "<PEM>", "signer": "<entry>"}}

The signature covers the canonical form of `report`: JSON with sorted keys, no whitespace, UTF-8. `verify` checks
it as image signatures are checked (core/security/image_signing.py): with trusted certificates, the signing
certificate must be one of them or issued by one, and valid. Audit records and security events carry no secret
values by design (the audit log never records keys); the report adds none.
"""

import base64
import datetime
import html
import json
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from cryptography import x509
from cryptography.hazmat.primitives import serialization

from can_explorer.core.security import audit

FORMAT = 'canexplorer-security-report'
VERSION = 1


class ReportError(ValueError):
    pass


def canonical(report: Mapping[str, Any]) -> bytes:
    """The bytes the signature covers."""
    return json.dumps(report, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def build(
    audit_log: Optional[audit.AuditLog] = None,
    audit_key: Optional[bytes] = None,
    events: Sequence[Mapping[str, Any]] = (),
    tests: Sequence[Mapping[str, Any]] = (),
    since: str = '',
    title: str = 'Security report',
    note: str = '',
    tool: str = '',
    now: Optional[datetime.datetime] = None,
) -> Dict[str, Any]:
    """The report (unsigned). `since` (ISO time) keeps the audit records from then on; the chain is checked over
    the whole log. `events` are security event rows (EventCollector.rows()), `tests` any JSON-serialisable test
    results (e.g. SecOC attack or 0x27/0x29 test outcomes)."""
    if not tool:
        from can_explorer.__version__ import __version__

        tool = f'CANExplorer {__version__}'
    records: List[Dict[str, Any]] = []
    chain = 'no audit log'
    intact = True
    if audit_log is not None:
        verification = audit_log.verify(audit_key)
        chain, intact = verification.describe(), verification.ok
        records = [record for record in audit_log.records() if not since or str(record.get('time', '')) >= since]
    moment = (now or _now()).isoformat(timespec='seconds')
    report = {
        'generated': moment,
        'tool': tool,
        'title': title,
        'note': note,
        'period': {'since': since, 'until': moment},
        'audit': {'chain': chain, 'intact': intact, 'records': records},
        'events': [dict(event) for event in events],
        'tests': [dict(test) for test in tests],
    }
    try:
        canonical(report)
    except (TypeError, ValueError) as e:
        raise ReportError(f'The report holds a value that is not JSON: {e}') from e
    return report


def sign(
    report: Mapping[str, Any],
    signer: Callable[[bytes, str], bytes],
    scheme: str,
    certificate: Optional[x509.Certificate] = None,
    description: str = '',
) -> Dict[str, Any]:
    """The signed document. `signer(data, scheme)` as from image_signing.signer_from (a key store certificate, a
    PKCS#11 token, a key server or an add-on)."""
    value = bytes(signer(canonical(report), scheme))
    signature: Dict[str, Any] = {
        'scheme': scheme,
        'value': base64.b64encode(value).decode('ascii'),
        'signer': description,
    }
    if certificate is not None:
        signature['certificate'] = certificate.public_bytes(serialization.Encoding.PEM).decode('ascii')
    audit.record('security report signed', signer=description, scheme=scheme, title=str(report.get('title', '')))
    return {'format': FORMAT, 'version': VERSION, 'report': dict(report), 'signature': signature}


def save(document: Mapping[str, Any], path: str | Path) -> Path:
    path = Path(path)
    if path.suffix.lower() in ('.html', '.htm'):
        path.write_text(to_html(document), encoding='utf-8')
    else:
        path.write_text(json.dumps(document, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    return path


def load(path: str | Path) -> Dict[str, Any]:
    try:
        document = json.loads(Path(path).read_text(encoding='utf-8'))
    except OSError as e:
        raise ReportError(f'Cannot read {path}: {e}') from e
    except ValueError:
        raise ReportError(f'{Path(path).name} is not a security report') from None
    if not isinstance(document, dict) or document.get('format') != FORMAT:
        raise ReportError(f'{Path(path).name} is not a security report')
    if int(document.get('version', 0)) > VERSION:
        raise ReportError(f'{Path(path).name} was written by a newer CANExplorer')
    return document


def verify(document: Mapping[str, Any], trusted: Sequence[Any] = (), now: Optional[datetime.datetime] = None):
    """Whether the document's signature covers its report (an image_signing.Verification). `trusted`: certificates
    or public keys, as for image signatures."""
    from can_explorer.core.diagnostics import uds_auth
    from can_explorer.core.security.image_signing import Verification, _public_keys, _trusted_certificate

    try:
        signature = document['signature']
        value = base64.b64decode(signature['value'], validate=True)
        scheme = str(signature['scheme'])
        data = canonical(document['report'])
        certificate = (
            x509.load_pem_x509_certificate(signature['certificate'].encode('ascii'))
            if signature.get('certificate')
            else None
        )
    except (KeyError, TypeError, ValueError) as e:
        return Verification(False, f'The report or its signature is damaged ({e})')
    now = now or _now()
    trusted_keys = _public_keys(trusted)
    subject = certificate.subject.rfc4514_string() if certificate is not None else ''
    note = ''
    if certificate is not None:
        if not certificate.not_valid_before_utc <= now <= certificate.not_valid_after_utc:
            return Verification(False, 'The signing certificate is not valid now', subject)
        if trusted_keys and not _trusted_certificate(certificate, trusted_keys):
            return Verification(False, 'The signing certificate is not trusted', subject)
        if not trusted_keys:
            note = 'the certificate was not checked against trusted certificates'
        candidates = [certificate.public_key()]
    elif trusted_keys:
        candidates = [key for key, _certificate in trusted_keys]
    else:
        return Verification(False, 'Nothing to verify with: the signature has no certificate and none is trusted')
    for key in candidates:
        try:
            if uds_auth.verify(key, value, data, scheme):
                return Verification(True, note, subject)
        except uds_auth.UdsAuthenticationError:
            continue
    return Verification(False, 'The signature does not cover this report (changed after signing?)', subject)


def to_html(document: Mapping[str, Any]) -> str:
    """A readable view of a (signed) report. The JSON document stays the evidence: the view is not signed."""
    report = document.get('report', document)
    signature = document.get('signature') or {}
    escape = html.escape

    def table(rows: Sequence[Mapping[str, Any]], columns: Sequence[str]) -> str:
        if not rows:
            return '<p>None.</p>'
        head = ''.join(f'<th>{escape(column)}</th>' for column in columns)
        body = ''.join(
            '<tr>' + ''.join(f'<td>{escape(_text(row.get(column, "")))}</td>' for column in columns) + '</tr>'
            for row in rows
        )
        return f'<table><tr>{head}</tr>{body}</table>'

    audit_part = report.get('audit', {})
    test_columns = sorted({key for test in report.get('tests', []) for key in test}) or ['result']
    signed = (
        f'Signed by {escape(str(signature.get("signer", "")))} ({escape(str(signature.get("scheme", "")))}); '
        'verify the JSON document, not this view.'
        if signature
        else 'Not signed.'
    )
    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>{escape(str(report.get('title', 'Security report')))}</title>
<style>body{{font-family:sans-serif;margin:2em}}table{{border-collapse:collapse}}td,th{{border:1px solid #999;
padding:2px 6px;text-align:left;vertical-align:top}}</style></head><body>
<h1>{escape(str(report.get('title', 'Security report')))}</h1>
<p>{escape(str(report.get('tool', '')))} · generated {escape(str(report.get('generated', '')))}
· from {escape(str(report.get('period', {}).get('since') or 'the start of the audit log'))}</p>
<p>{escape(str(report.get('note', '')))}</p>
<p>{signed} This report is evidence produced by the tool; it is not a certification.</p>
<h2>Audit log</h2><p>{escape(str(audit_part.get('chain', '')))}</p>
{table(audit_part.get('records', []), ['time', 'action', 'details', 'signed'])}
<h2>Security events</h2>
{table(report.get('events', []), ['severity', 'title', 'identifier', 'count', 'first', 'last', 'detail'])}
<h2>Security tests</h2>
{table(report.get('tests', []), test_columns)}
</body></html>
"""


def _text(value: Any) -> str:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value)
