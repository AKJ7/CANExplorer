"""The signed security report: audit log, security events and test results, signed and verified."""

import datetime
import json

import pytest
from cryptography.hazmat.primitives.asymmetric import ec

from can_explorer.core.diagnostics import uds_auth
from can_explorer.core.security import audit, compliance_report
from can_explorer.core.security.keystore import KeyStore
from tests.unit.core.diagnostics.test_uds_auth import issue

NOW = datetime.datetime(2026, 12, 5, 12, 0, tzinfo=datetime.timezone.utc)


@pytest.fixture
def setup(tmp_path):
    store = KeyStore(tmp_path / 'keys.json', scrypt_cost=16)
    store.create('pw')
    log = audit.AuditLog(tmp_path / 'audit.jsonl', key=store.audit_key)
    log.record('unlock')
    log.record('secoc attack frames sent', pdu='EngineData', attack='replay', count=3)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca = issue('Assessor CA', ca_key, ca=True)
    signer_key = ec.generate_private_key(ec.SECP256R1())
    certificate = issue('Test engineer', signer_key, ca, ca_key)
    store.add_secoc_key('Secret', bytes.fromhex('00112233445566778899AABBCCDDEEFF'))
    return {'store': store, 'log': log, 'ca': ca, 'key': signer_key, 'certificate': certificate}


def signed_report(setup, **kwargs):
    report = compliance_report.build(
        setup['log'],
        setup['store'].audit_key(),
        events=[{'severity': 'high', 'title': 'SecOC MAC error', 'identifier': '123', 'count': 2}],
        tests=[{'test': 'SecOC replay', 'pdu': 'EngineData', 'result': 'rejected by the ECU'}],
        title='Bench 3 penetration test',
        tool='CANExplorer test',
        now=NOW,
        **kwargs,
    )
    key = setup['key']
    return compliance_report.sign(
        report, lambda data, scheme: uds_auth.sign(key, data, scheme), 'ecdsa-sha256', setup['certificate'], 'Tester'
    )


def test_a_signed_report_verifies_and_shows_changes(setup, tmp_path):
    document = signed_report(setup)
    report = document['report']
    assert report['audit']['intact'] and report['audit']['chain'] == '2 records, chain intact'
    assert [record['action'] for record in report['audit']['records']] == ['unlock', 'secoc attack frames sent']
    assert report['period'] == {'since': '', 'until': '2026-12-05T12:00:00+00:00'}
    path = compliance_report.save(document, tmp_path / 'report.json')
    loaded = compliance_report.load(path)
    result = compliance_report.verify(loaded, [setup['ca']])
    assert result.ok and result.subject == 'CN=Test engineer'
    assert compliance_report.verify(loaded).reason == 'the certificate was not checked against trusted certificates'
    loaded['report']['tests'][0]['result'] = 'accepted by the ECU'
    assert compliance_report.verify(loaded, [setup['ca']]).reason.startswith('The signature does not cover')
    stranger = issue('Someone', ec.generate_private_key(ec.SECP256R1()), ca=True)
    assert compliance_report.verify(document, [stranger]).reason == 'The signing certificate is not trusted'


def test_the_report_carries_no_secret_and_notes_an_altered_log(setup, tmp_path):
    text = json.dumps(signed_report(setup))
    assert '00112233445566778899' not in text.upper().replace(' ', '')
    lines = setup['log'].path.read_text().splitlines()
    record = json.loads(lines[1])
    record['details']['count'] = 1
    setup['log'].path.write_text(lines[0] + '\n' + json.dumps(record, sort_keys=True) + '\n')
    altered = compliance_report.build(setup['log'], setup['store'].audit_key(), now=NOW)
    assert not altered['audit']['intact'] and 'record 2 was changed' in altered['audit']['chain']
    since = compliance_report.build(setup['log'], setup['store'].audit_key(), since='2999-01-01', now=NOW)
    assert since['audit']['records'] == []


def test_html_view_and_damaged_files(setup, tmp_path):
    view = compliance_report.save(signed_report(setup), tmp_path / 'report.html').read_text()
    assert '<h1>Bench 3 penetration test</h1>' in view and 'not a certification' in view
    assert 'rejected by the ECU' in view and 'Signed by Tester (ecdsa-sha256)' in view
    (tmp_path / 'other.json').write_text('{"format": "something"}')
    with pytest.raises(compliance_report.ReportError, match='not a security report'):
        compliance_report.load(tmp_path / 'other.json')
    damaged = signed_report(setup)
    damaged['signature']['value'] = '***'
    assert compliance_report.verify(damaged).reason.startswith('The report or its signature is damaged')
    with pytest.raises(compliance_report.ReportError, match='not JSON'):
        compliance_report.build(tests=[{'value': object()}])
