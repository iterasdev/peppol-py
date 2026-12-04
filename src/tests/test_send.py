"""
Unit tests for send_peppol_document and its helpers.

These tests mock the network and crypto layers so they run without real
certificates or a live Peppol network.
"""
import urllib.error
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest
from certvalidator.errors import PathBuildingError, PathValidationError, RevokedError
from lxml import etree

from peppol_py import send_peppol_document, SendPeppolError
from peppol_py.exception import make_sendpeppol_error
from peppol_py.sender import (
    check_receiver_certificate,
    get_document_type_from_ubl,
    wrap_ubl_in_peppol_standard_business_document_header,
)
from tests.test_as4_receiver import make_access_point

TESTS_DIR = Path(__file__).parent
SAMPLE_INVOICE = TESTS_DIR / 'data' / 'invoice.xml'

INVOICE_DOCUMENT_TYPE = (
    'urn:oasis:names:specification:ubl:schema:xsd:Invoice-2'
    '::Invoice##urn:cen.eu:en16931:2017#compliant'
    '#urn:fdc:peppol.eu:2017:poacc:billing:3.0::2.1'
)
INVOICE_PROCESS_TYPE = 'urn:fdc:peppol.eu:2017:poacc:billing:01:1.0'

FAKE_RECEIVER_CERT = b'-----BEGIN CERTIFICATE-----\nFAKE\n-----END CERTIFICATE-----'


# --- helpers -----------------------------------------------------------------

def test_document_type_from_ubl():
    root = etree.fromstring(SAMPLE_INVOICE.read_bytes())
    assert get_document_type_from_ubl(root, document_type_version='2.1') == INVOICE_DOCUMENT_TYPE


def test_wrap_in_sbdh():
    root = etree.fromstring(SAMPLE_INVOICE.read_bytes())
    timestamp = '2025-01-15T12:00:00+00:00'
    doc_type = get_document_type_from_ubl(root, document_type_version='2.1')

    content_bytes, sbdh_xml = wrap_ubl_in_peppol_standard_business_document_header(
        root, timestamp, doc_type, INVOICE_PROCESS_TYPE,
        '0096:PDK000592', 'GB', '9922:NGTBCNTRLP1001',
    )

    assert isinstance(content_bytes, bytes)
    parsed = etree.fromstring(content_bytes)
    assert parsed.findtext('.//{*}Sender/{*}Identifier') == '0096:PDK000592'
    assert parsed.findtext('.//{*}Receiver/{*}Identifier') == '9922:NGTBCNTRLP1001'
    assert parsed.findtext('.//{*}DocumentIdentification/{*}TypeVersion') == '2.1'
    assert parsed.findtext('.//{*}DocumentIdentification/{*}Type') == 'Invoice'

    country_scope = next(
        s for s in parsed.findall('.//{*}Scope')
        if s.findtext('{*}Type') == 'COUNTRY_C1'
    )
    assert country_scope.findtext('{*}InstanceIdentifier') == 'GB'


def test_wrap_in_sbdh_generates_uuid_instance_identifier():
    root = etree.fromstring(SAMPLE_INVOICE.read_bytes())
    timestamp = '2025-01-15T12:00:00+00:00'
    doc_type = get_document_type_from_ubl(root, document_type_version='2.1')

    content_bytes, _ = wrap_ubl_in_peppol_standard_business_document_header(
        root, timestamp, doc_type, INVOICE_PROCESS_TYPE,
        '0096:PDK000592', 'GB', '9922:NGTBCNTRLP1001',
    )

    parsed = etree.fromstring(content_bytes)
    instance_id = parsed.findtext('.//{*}DocumentIdentification/{*}InstanceIdentifier')
    assert str(uuid.UUID(instance_id)) == instance_id


def wrap_invoice(sender_country='DK', document=None):
    root = document if document is not None else etree.fromstring(SAMPLE_INVOICE.read_bytes())
    return wrap_ubl_in_peppol_standard_business_document_header(
        root, '2025-01-15T12:00:00+00:00', INVOICE_DOCUMENT_TYPE, INVOICE_PROCESS_TYPE,
        '0096:PDK000592', sender_country, '9922:NGTBCNTRLP1001',
    )


@pytest.mark.parametrize('country', [None, '', 'dk', 'DNK', 'Denmark', ' DK'])
def test_wrap_in_sbdh_rejects_country_c1_not_iso_alpha_2(country):
    """Peppol Business Message Envelope 2.0.2 section 2.5: COUNTRY_C1 MUST be provided as ISO 3166-1
    alpha-2, and other notations MUST NOT be used."""
    with pytest.raises(ValueError, match='COUNTRY_C1'):
        wrap_invoice(sender_country=country)


@pytest.mark.parametrize('country', ['DK', '1A'])
def test_wrap_in_sbdh_accepts_country_c1(country):
    wrap_invoice(sender_country=country)


def test_wrap_in_sbdh_rejects_document_already_in_an_envelope():
    """Peppol Business Message Envelope 2.0.2 section 2.2: an envelope MUST NOT contain another envelope."""
    _, sbdh = wrap_invoice()
    with pytest.raises(ValueError, match='already wrapped in an SBDH'):
        wrap_invoice(document=sbdh)


def test_send_rejects_document_already_in_an_envelope():
    _, sbdh = wrap_invoice()
    with patch('peppol_py.sender.get_service_info_for_participant_from_smp') as smp:
        with pytest.raises(SendPeppolError, match='already wrapped in an SBDH') as e:
            send_peppol_document(etree.tostring(sbdh), 'key.pem', '', 'cert.pem',
                                 sender_id='0096:PDK000592', receiver_id='9922:NGTBCNTRLP1001', sender_country='DK')
    assert e.value.code == 'invalid-document'
    assert e.value.temporary is False
    smp.assert_not_called()


def test_send_strips_whitespace_around_country_from_invoice():
    content = SAMPLE_INVOICE.read_bytes()
    root = etree.fromstring(content)
    country = root.find('./{*}AccountingSupplierParty/{*}Party/{*}PostalAddress/{*}Country/{*}IdentificationCode')
    country.text = f' {country.text}\n'
    with patch('peppol_py.sender.get_service_info_for_participant_from_smp',
               side_effect=make_sendpeppol_error('not found', 'not-found-in-smp')):
        with pytest.raises(SendPeppolError) as e:
            send_peppol_document(etree.tostring(root), 'key.pem', '', 'cert.pem')
    assert e.value.code == 'not-found-in-smp'  # got past the envelope validation


# --- send_peppol_document error handling -------------------------------------

def test_send_raises_on_smp_not_found():
    with patch(
        'peppol_py.sender.get_service_info_for_participant_from_smp',
        side_effect=make_sendpeppol_error('not found', 'not-found-in-smp'),
    ):
        with pytest.raises(SendPeppolError) as exc_info:
            send_peppol_document(
                SAMPLE_INVOICE.read_bytes(), 'key.pem', '', 'cert.pem',
            )
    assert exc_info.value.code == 'not-found-in-smp'


def test_send_raises_when_endpoint_url_missing():
    with patch(
        'peppol_py.sender.get_service_info_for_participant_from_smp',
        return_value=('peppol-transport-as4-v2_0', None, FAKE_RECEIVER_CERT),
    ):
        with pytest.raises(SendPeppolError) as exc_info:
            send_peppol_document(
                SAMPLE_INVOICE.read_bytes(), 'key.pem', '', 'cert.pem',
            )
    assert exc_info.value.code == 'not-found-in-smp'


def test_send_raises_when_receiver_cert_missing():
    with patch(
        'peppol_py.sender.get_service_info_for_participant_from_smp',
        return_value=('peppol-transport-as4-v2_0', 'https://test.example.com/as4', None),
    ):
        with pytest.raises(SendPeppolError) as exc_info:
            send_peppol_document(
                SAMPLE_INVOICE.read_bytes(), 'key.pem', '', 'cert.pem',
            )
    assert exc_info.value.code == 'not-found-in-smp'


def test_send_dryrun_returns_body_headers_stats(tmp_path):
    cert_file = tmp_path / 'cert.pem'
    cert_file.write_bytes(b'FAKE')

    fake_body = b'fake-multipart-body'
    fake_headers = {'Content-Type': 'multipart/related; boundary=abc'}

    with patch(
        'peppol_py.sender.get_service_info_for_participant_from_smp',
        return_value=('peppol-transport-as4-v2_0', 'https://test.example.com/as4', FAKE_RECEIVER_CERT),
    ), patch('peppol_py.sender.validate_certificate'), \
       patch('peppol_py.sender.get_common_name_from_certificate', return_value='PNO000063'), \
       patch(
           'peppol_py.sender.get_headers_and_body_for_posting_as4_document',
           return_value=(fake_body, fake_headers),
       ):
        result = send_peppol_document(
            SAMPLE_INVOICE.read_bytes(),
            'key.pem', '', str(cert_file),
            document_type_version='2.1',
            dryrun=True,
        )

    body, headers, stats = result
    assert body == fake_body
    assert headers == fake_headers
    assert stats['receiver_common_name'] == 'PNO000063'
    assert stats['document_type'] == INVOICE_DOCUMENT_TYPE
    assert stats['process_type'] == INVOICE_PROCESS_TYPE
    assert stats['transport_profile'] == 'peppol-transport-as4-v2_0'
    assert stats['sender_country'] == 'GB'
    assert 'timestamp' in stats


SUPPLIER_PARTY_ID = './{*}AccountingSupplierParty/{*}Party/{*}PartyIdentification/{*}ID'


@pytest.mark.parametrize('scheme, party_id, expected', [
    (None, 'PDK000592', 'PDK000592'),
    ('0184', 'DK12345678', '0184:DK12345678'),
    (None, None, None),
])
def test_send_stats_sender_end_user(tmp_path, scheme, party_id, expected):
    root = etree.fromstring(SAMPLE_INVOICE.read_bytes())
    element = root.find(SUPPLIER_PARTY_ID)
    if party_id is None:
        element.getparent().remove(element)
    else:
        element.text = party_id
        if scheme:
            element.set('schemeID', scheme)

    cert_file = tmp_path / 'cert.pem'
    cert_file.write_bytes(b'FAKE')
    with patch('peppol_py.sender.get_service_info_for_participant_from_smp',
               return_value=('peppol-transport-as4-v2_0', 'https://test.example.com/as4', FAKE_RECEIVER_CERT)), \
         patch('peppol_py.sender.check_receiver_certificate', return_value='PNO000063'), \
         patch('peppol_py.sender.get_common_name_from_certificate', return_value='PDK000592'), \
         patch('peppol_py.sender.get_headers_and_body_for_posting_as4_document', return_value=(b'body', {})):
        _, _, stats = send_peppol_document(etree.tostring(root), 'key.pem', '', str(cert_file), dryrun=True)

    assert stats['sender_end_user'] == expected


@pytest.mark.parametrize('duplicate', [False, True])
def test_send_stats_report_duplicate(tmp_path, duplicate):
    cert_file = tmp_path / 'cert.pem'
    cert_file.write_bytes(b'FAKE')
    with patch('peppol_py.sender.get_service_info_for_participant_from_smp',
               return_value=('peppol-transport-as4-v2_0', 'https://test.example.com/as4', FAKE_RECEIVER_CERT)), \
         patch('peppol_py.sender.check_receiver_certificate', return_value='PNO000063'), \
         patch('peppol_py.sender.get_common_name_from_certificate', return_value='PDK000592'), \
         patch('peppol_py.sender.get_headers_and_body_for_posting_as4_document', return_value=(b'body', {})), \
         patch('peppol_py.sender.post_edelivery_as4_document', return_value=duplicate):
        stats = send_peppol_document(SAMPLE_INVOICE.read_bytes(), 'key.pem', '', str(cert_file))

    assert stats['duplicate'] is duplicate


def test_send_temporary_server_error_propagates(tmp_path):
    cert_file = tmp_path / 'cert.pem'
    cert_file.write_bytes(b'FAKE')

    def fail_sending(*args, **kwargs):
        raise make_sendpeppol_error(
            'Endpoint error', 'server-error', temporary=True,
            url='https://test.example.com/as4',
            endpoint={'status_code': 500, 'error_xml': '<Error/>', 'error_msg': 'Internal error'},
        )

    with patch(
        'peppol_py.sender.get_service_info_for_participant_from_smp',
        return_value=('peppol-transport-as4-v2_0', 'https://test.example.com/as4', FAKE_RECEIVER_CERT),
    ), patch('peppol_py.sender.validate_certificate'), \
       patch('peppol_py.sender.get_common_name_from_certificate', return_value='PNO000063'), \
       patch(
           'peppol_py.sender.get_headers_and_body_for_posting_as4_document',
           return_value=(b'body', {}),
       ), patch('peppol_py.sender.post_edelivery_as4_document', fail_sending):
        with pytest.raises(SendPeppolError) as exc_info:
            send_peppol_document(
                SAMPLE_INVOICE.read_bytes(),
                'key.pem', '', str(cert_file),
            )

    assert exc_info.value.code == 'server-error'
    assert exc_info.value.temporary is True
    assert exc_info.value.endpoint['status_code'] == 500


# --- invalid documents and arguments -------------------------------------------

def changed_invoice(path, attribute=None, text=None):
    """The sample invoice with the element at path removed, or its attribute removed, or its text replaced."""
    root = etree.fromstring(SAMPLE_INVOICE.read_bytes())
    element = root.find(path)
    if text is not None:
        element.text = text
    elif attribute:
        del element.attrib[attribute]
    else:
        element.getparent().remove(element)
    return etree.tostring(root)


SUPPLIER_ENDPOINT = './{*}AccountingSupplierParty/{*}Party/{*}EndpointID'
SUPPLIER_COUNTRY = './{*}AccountingSupplierParty/{*}Party/{*}PostalAddress/{*}Country/{*}IdentificationCode'


@pytest.mark.parametrize('document', [
    b'<Invoice>',
    changed_invoice(SUPPLIER_ENDPOINT),
    changed_invoice(SUPPLIER_ENDPOINT, attribute='schemeID'),
    changed_invoice(SUPPLIER_COUNTRY, text='Denmark'),
    changed_invoice('./{*}ProfileID'),
], ids=['not-well-formed', 'no-endpoint', 'no-scheme', 'invalid-country', 'no-profile-id'])
def test_send_reports_invalid_document(document):
    with patch('peppol_py.sender.get_service_info_for_participant_from_smp') as smp:
        with pytest.raises(SendPeppolError) as exc_info:
            send_peppol_document(document, 'key.pem', '', 'cert.pem')
    assert (exc_info.value.code, exc_info.value.temporary) == ('invalid-document', False)
    smp.assert_not_called()


@pytest.mark.parametrize('kwargs', [{'sender_country': 'Denmark'}, {'mls_type': 'SOMETIMES'}])
def test_send_raises_value_error_for_invalid_arguments(kwargs):
    with pytest.raises(ValueError):
        send_peppol_document(SAMPLE_INVOICE.read_bytes(), 'key.pem', '', 'cert.pem', **kwargs)


# --- receiver certificate ------------------------------------------------------

@pytest.mark.parametrize('error, code, temporary', [
    (urllib.error.URLError('connection refused'), 'server-error', True),
    (PathValidationError('The path could not be validated because the end-entity certificate revocation '
                         'checks failed: OCSP response is too old'), 'server-error', True),
    (RevokedError('The end-entity certificate was revoked'), 'invalid-receiver-certificate', False),
    (PathValidationError('The end-entity certificate expired 2026-01-01'), 'invalid-receiver-certificate', False),
    (PathBuildingError('Unable to build a validation path'), 'invalid-receiver-certificate', False),
], ids=['ocsp-unreachable', 'stale-ocsp-response', 'revoked', 'expired', 'untrusted'])
def test_receiver_certificate_errors(error, code, temporary):
    with patch('peppol_py.sender.validate_certificate', side_effect=error):
        with pytest.raises(SendPeppolError) as exc_info:
            check_receiver_certificate(FAKE_RECEIVER_CERT, True)
    assert (exc_info.value.code, exc_info.value.temporary) == (code, temporary)


def test_send_rejects_receiver_certificate_not_issued_by_peppol(tmp_path):
    # Not mocked: certvalidator finds no path to the Peppol truststore, without any network access
    sender = make_access_point(tmp_path, 'PDK000592')
    receiver = make_access_point(tmp_path, 'PNO000063')
    with patch('peppol_py.sender.get_service_info_for_participant_from_smp',
               return_value=('peppol-transport-as4-v2_0', 'https://as4.example.com', receiver.cert)), \
         patch('peppol_py.sender.post_edelivery_as4_document') as post:
        with pytest.raises(SendPeppolError) as exc_info:
            send_peppol_document(SAMPLE_INVOICE.read_bytes(), sender.keyfile, '', sender.certfile)
    assert (exc_info.value.code, exc_info.value.temporary) == ('invalid-receiver-certificate', False)
    post.assert_not_called()
