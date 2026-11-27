"""
Tests for the sender-side MLS support: SBDH InstanceIdentifier and AS4
MessageId being returned so an incoming MLS can be matched to the sent
document, and the optional MLS_TYPE / MLS_TO SBDH scopes.
"""
import email
import shutil
import subprocess
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest
from lxml import etree

from peppol_py import send_peppol_document
from peppol_py.as4 import generate_as4_envelope, generate_as4_message_id
from peppol_py.as4_sender import get_headers_and_body_for_posting_as4_document
from peppol_py.sender import (
    get_document_type_from_ubl,
    wrap_ubl_in_peppol_standard_business_document_header,
)

TESTS_DIR = Path(__file__).parent
SAMPLE_INVOICE = TESTS_DIR / 'data' / 'invoice.xml'

INVOICE_PROCESS_TYPE = 'urn:fdc:peppol.eu:2017:poacc:billing:01:1.0'
TIMESTAMP = '2025-01-15T12:00:00+00:00'
FAKE_RECEIVER_CERT = b'-----BEGIN CERTIFICATE-----\nFAKE\n-----END CERTIFICATE-----'
EBMS_NS = '{http://docs.oasis-open.org/ebxml-msg/ebms/v3.0/ns/core/200704/}'


def wrap(**kwargs):
    root = etree.fromstring(SAMPLE_INVOICE.read_bytes())
    doc_type = get_document_type_from_ubl(root, document_type_version='2.1')
    content, _ = wrap_ubl_in_peppol_standard_business_document_header(
        root, TIMESTAMP, doc_type, INVOICE_PROCESS_TYPE,
        '0096:PDK000592', 'GB', '9922:NGTBCNTRLP1001', **kwargs,
    )
    return etree.fromstring(content)


def scopes_by_type(sbdh):
    return {s.findtext('{*}Type'): s for s in sbdh.findall('.//{*}BusinessScope/{*}Scope')}


def is_uuid(value):
    return str(uuid.UUID(value)) == value


# --- SBDH ----------------------------------------------------------------------

def test_sbdh_uses_given_instance_identifier():
    sbdh = wrap(instance_identifier='90f14eff-3705-4869-ad3c-caae270a234e')
    assert sbdh.findtext('.//{*}DocumentIdentification/{*}InstanceIdentifier') == '90f14eff-3705-4869-ad3c-caae270a234e'


def test_sbdh_generates_unique_instance_identifiers():
    first = wrap().findtext('.//{*}DocumentIdentification/{*}InstanceIdentifier')
    second = wrap().findtext('.//{*}DocumentIdentification/{*}InstanceIdentifier')
    assert is_uuid(first) and is_uuid(second)
    assert first != second


def test_sbdh_has_no_mls_scopes_by_default():
    scopes = scopes_by_type(wrap())
    assert set(scopes) == {'DOCUMENTID', 'PROCESSID', 'COUNTRY_C1'}


@pytest.mark.parametrize('mls_type', ['ALWAYS_SEND', 'FAILURE_ONLY'])
def test_sbdh_mls_type_scope(mls_type):
    scope = scopes_by_type(wrap(mls_type=mls_type))['MLS_TYPE']
    assert scope.findtext('{*}InstanceIdentifier') == mls_type
    # The MLS spec example has no Identifier element for MLS_TYPE
    assert scope.find('{*}Identifier') is None


def test_sbdh_mls_to_scope():
    scope = scopes_by_type(wrap(mls_to='0242:000123'))['MLS_TO']
    assert scope.findtext('{*}InstanceIdentifier') == '0242:000123'
    assert scope.findtext('{*}Identifier') == 'iso6523-actorid-upis'


def test_sbdh_mls_scopes_come_after_standard_scopes():
    sbdh = wrap(mls_type='ALWAYS_SEND', mls_to='0242:000123')
    types = [s.findtext('{*}Type') for s in sbdh.findall('.//{*}BusinessScope/{*}Scope')]
    assert types == ['DOCUMENTID', 'PROCESSID', 'COUNTRY_C1', 'MLS_TO', 'MLS_TYPE']


@pytest.mark.parametrize('mls_type', ['always_send', 'NEVER', ''])
def test_sbdh_rejects_invalid_mls_type(mls_type):
    with pytest.raises(ValueError, match='mls_type'):
        wrap(mls_type=mls_type)


# Valid examples from SPOG on MLS 1.0.0 section 4.1.1, plus case-insensitivity (MLS 1.1.0)
@pytest.mark.parametrize('mls_to', [
    '0242:987654', '0242:987654-MLS', '0242:987654-MLS.anything1', '0242:987654-MLS.svc99',
    '0242:987654-mls', '0242:987654-MLS.Japan.123',
])
def test_sbdh_accepts_valid_mls_to(mls_to):
    scope = scopes_by_type(wrap(mls_to=mls_to))['MLS_TO']
    assert scope.findtext('{*}InstanceIdentifier') == mls_to


@pytest.mark.parametrize('mls_to', [
    '0208:012345678',           # SPOG: scheme other than 0242 is forbidden
    '0242:987654-TEST',         # SPOG: Use Case ID other than MLS is forbidden
    '987654',                   # scheme missing
    '0242:98765',               # Main ID must be exactly 6 digits
    '0242:9876543',
    '0242:PDK987654',           # Seat ID, not Main ID
    '0242:987654-MLS.ab',       # suffix must be 3-24 characters
    '0242:987654-MLS.' + 'a' * 25,
    '0242:987654-MLS.has space',
    '0242:',
    '',
])
def test_sbdh_rejects_invalid_mls_to(mls_to):
    with pytest.raises(ValueError, match='mls_to'):
        wrap(mls_to=mls_to)


# --- AS4 envelope --------------------------------------------------------------

def envelope_args():
    return (TIMESTAMP, 'doctype', INVOICE_PROCESS_TYPE, '0096:PDK000592', '9922:NGTBCNTRLP1001', 'PNO000063', 'PDK000592')


def test_as4_envelope_uses_given_message_id():
    _, envelope, _, _ = generate_as4_envelope(*envelope_args(), message_id='abc@example.com')
    assert envelope.findtext(f'.//{EBMS_NS}MessageInfo/{EBMS_NS}MessageId') == 'abc@example.com'
    assert envelope.findtext(f'.//{EBMS_NS}ConversationId') == 'abc@example.com'
    assert envelope.findtext(f'.//{EBMS_NS}MessageInfo/{EBMS_NS}Timestamp') == TIMESTAMP


def test_as4_envelope_generates_message_id_by_default():
    _, envelope, _, _ = generate_as4_envelope(*envelope_args())
    message_id = envelope.findtext(f'.//{EBMS_NS}MessageInfo/{EBMS_NS}MessageId')
    local_part, _, domain = message_id.partition('@')
    assert is_uuid(local_part) and domain


def test_generate_as4_message_id_is_unique():
    assert generate_as4_message_id() != generate_as4_message_id()


# --- send_peppol_document ------------------------------------------------------

def dryrun_send(tmp_path, common_name='PDK000592', **kwargs):
    """Run send_peppol_document in dryrun mode with network and crypto mocked.
    Returns stats and the arguments passed to the AS4 message builder."""
    cert_file = tmp_path / 'cert.pem'
    cert_file.write_bytes(b'FAKE')

    with patch(
        'peppol_py.sender.get_service_info_for_participant_from_smp',
        return_value=('peppol-transport-as4-v2_0', 'https://test.example.com/as4', FAKE_RECEIVER_CERT),
    ), patch('peppol_py.sender.validate_certificate'), \
       patch('peppol_py.sender.get_common_name_from_certificate', return_value=common_name), \
       patch(
           'peppol_py.sender.get_headers_and_body_for_posting_as4_document',
           return_value=(b'body', {}),
       ) as as4_builder:
        _, _, stats = send_peppol_document(
            SAMPLE_INVOICE.read_bytes(), 'xmlsec1', 'key.pem', '', str(cert_file),
            document_type_version='2.1', dryrun=True, **kwargs,
        )

    return stats, as4_builder.call_args


def test_send_returns_ids_needed_to_match_mls(tmp_path):
    stats, as4_call = dryrun_send(tmp_path)

    assert is_uuid(stats['sbdh_instance_identifier'])
    assert stats['as4_message_id']

    # The returned ids are the ones actually used in the SBDH and the AS4 message
    sbdh_xml = as4_call.args[1]
    assert sbdh_xml.findtext('.//{*}DocumentIdentification/{*}InstanceIdentifier') == stats['sbdh_instance_identifier']
    assert as4_call.kwargs['message_id'] == stats['as4_message_id']
    # M1 is the AS4 MessageInfo/Timestamp, which is the returned timestamp
    assert as4_call.args[2] == stats['timestamp']


def test_send_ids_are_unique_per_send(tmp_path):
    first, _ = dryrun_send(tmp_path)
    second, _ = dryrun_send(tmp_path)
    assert first['sbdh_instance_identifier'] != second['sbdh_instance_identifier']
    assert first['as4_message_id'] != second['as4_message_id']


def test_send_adds_mls_scopes(tmp_path):
    _, as4_call = dryrun_send(tmp_path, mls_type='ALWAYS_SEND', mls_to='0242:000592-MLS.customer1')

    scopes = scopes_by_type(as4_call.args[1])
    assert scopes['MLS_TYPE'].findtext('{*}InstanceIdentifier') == 'ALWAYS_SEND'
    assert scopes['MLS_TO'].findtext('{*}InstanceIdentifier') == '0242:000592-MLS.customer1'


def test_send_rejects_mls_to_of_another_service_provider(tmp_path):
    # C3 ignores an MLS_TO whose Main ID differs from the sending certificate (SPOG on MLS 5.1)
    with pytest.raises(ValueError, match='Main ID 000592'):
        dryrun_send(tmp_path, common_name='PDK000592', mls_to='0242:000077-MLS')


def test_send_skips_main_id_check_for_non_seat_id_common_name(tmp_path):
    _, as4_call = dryrun_send(tmp_path, common_name='some-test-cert', mls_to='0242:000077')
    assert scopes_by_type(as4_call.args[1])['MLS_TO'].findtext('{*}InstanceIdentifier') == '0242:000077'


def test_send_without_mls_options_adds_no_mls_scopes(tmp_path):
    _, as4_call = dryrun_send(tmp_path)
    scopes = scopes_by_type(as4_call.args[1])
    assert 'MLS_TYPE' not in scopes and 'MLS_TO' not in scopes


def test_send_rejects_invalid_mls_options_before_any_network_call():
    with patch('peppol_py.sender.get_service_info_for_participant_from_smp') as smp_lookup:
        with pytest.raises(ValueError):
            send_peppol_document(
                SAMPLE_INVOICE.read_bytes(), 'xmlsec1', 'key.pem', '', 'cert.pem',
                mls_to='0242:987654-TEST',
            )
    smp_lookup.assert_not_called()


# --- real signing and encryption ----------------------------------------------

@pytest.fixture
def self_signed_cert(tmp_path):
    if shutil.which('openssl') is None:
        pytest.skip('openssl not available')
    key, cert = tmp_path / 'key.pem', tmp_path / 'cert.pem'
    subprocess.run(
        ['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
         '-subj', '/CN=PDK000592', '-keyout', str(key), '-out', str(cert)],
        check=True, capture_output=True,
    )
    return key, cert


@pytest.mark.skipif(shutil.which('xmlsec1') is None, reason='xmlsec1 binary not available')
def test_message_id_ends_up_in_signed_as4_message(self_signed_cert):
    """Build a real signed and encrypted AS4 message and check the ids are in it."""
    key, cert = self_signed_cert
    cert_bytes = cert.read_bytes()

    sbdh = wrap(instance_identifier='90f14eff-3705-4869-ad3c-caae270a234e', mls_type='ALWAYS_SEND')
    body, headers = get_headers_and_body_for_posting_as4_document(
        etree.tostring(sbdh), sbdh, TIMESTAMP, 'doctype', INVOICE_PROCESS_TYPE,
        '0096:PDK000592', '9922:NGTBCNTRLP1001', 'PNO000063',
        'xmlsec1', str(key), '', cert_bytes, cert_bytes, 'PDK000592',
        message_id='test-message-id@example.com',
    )

    mime = email.message_from_bytes(
        b''.join(f'{k}: {v}\r\n'.encode() for k, v in headers.items()) + b'\r\n' + body
    )
    soap_part = next(part for part in mime.walk() if part.get_content_type() == 'application/soap+xml')
    envelope = etree.fromstring(soap_part.get_payload(decode=True))

    assert envelope.findtext(f'.//{EBMS_NS}MessageInfo/{EBMS_NS}MessageId') == 'test-message-id@example.com'
    assert envelope.findtext(f'.//{EBMS_NS}MessageInfo/{EBMS_NS}Timestamp') == TIMESTAMP
    # Messaging header is covered by the signature
    references = [r.get('URI') for r in envelope.findall('.//{http://www.w3.org/2000/09/xmldsig#}Reference')]
    assert '#messaging' in references
