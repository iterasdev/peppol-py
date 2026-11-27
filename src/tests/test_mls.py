"""
Tests for parsing and validating incoming MLS messages.
"""
from pathlib import Path
from unittest.mock import patch

import pytest
from lxml import etree

from peppol_py import (
    MLS_DOCUMENT_TYPE, MLS_PROCESS_TYPE, handle_as4_request, is_mls, parse_mls, parse_received_mls,
)
from peppol_py.as4_sender import get_headers_and_body_for_posting_as4_document
from peppol_py.sender import wrap_ubl_in_peppol_standard_business_document_header
from tests.test_as4_receiver import make_access_point, python_encrypt_as4_document

TESTS_DIR = Path(__file__).parent
MLS_POSITIVE = TESTS_DIR / 'data' / 'mls_positive.xml'
MLS_REJECTION = TESTS_DIR / 'data' / 'mls_rejection.xml'
ORIGINAL_INSTANCE_IDENTIFIER = '90f14eff-3705-4869-ad3c-caae270a234e'
CBC = 'urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2'
NS = {'cbc': CBC, 'cac': 'urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2'}


def modified(path, xpath, value=None, remove=False, attribute=None):
    root = etree.fromstring(path.read_bytes())
    element = root.xpath(xpath, namespaces=NS)[0]
    if remove:
        element.getparent().remove(element)
    elif attribute:
        element.set(attribute, value)
    else:
        element.text = value
    return etree.tostring(root)


def error_codes(mls):
    return {e['code'] for e in mls.errors}


# --- parsing -----------------------------------------------------------------------

def test_parse_positive_mls():
    mls = parse_mls(MLS_POSITIVE.read_bytes())

    assert mls.errors == []
    assert mls.valid
    assert mls.id == 'c5b1a2a4-9a5e-4f7b-8f1e-0c1d2e3f4a5b'
    assert mls.issue_date == '2025-02-05'
    assert mls.issue_time == '23:07:22Z'
    assert mls.sender_id == '000063'
    assert mls.receiver_id == '000592'
    assert mls.response_code == 'AB'
    assert mls.is_positive and not mls.is_rejection
    assert mls.description is None
    assert mls.referenced_instance_identifier == ORIGINAL_INSTANCE_IDENTIFIER
    assert mls.issues == []


def test_parse_rejection_with_issues():
    mls = parse_mls(MLS_REJECTION.read_bytes())

    assert mls.errors == []
    assert mls.is_rejection and not mls.is_positive
    assert mls.description == 'Rejected due to validation errors'
    assert mls.receiver_id == '000592-MLS.customer1'
    assert [(i.location, i.status_reason_code) for i in mls.issues] == [
        ('/Invoice/cbc:IssueDate', 'BV'),
        ('/Invoice/cbc:IssueDate', 'BW'),
        ('NA', 'FD'),
    ]
    assert mls.issues[0].description.startswith('[BR-03]')


def test_parse_mls_wrapped_in_sbdh():
    root = etree.fromstring(MLS_POSITIVE.read_bytes())
    _, sbdh = wrap_ubl_in_peppol_standard_business_document_header(
        root, '2025-02-05T23:07:22+00:00', MLS_DOCUMENT_TYPE, MLS_PROCESS_TYPE, '0242:000063', 'NO', '0242:000592')
    mls = parse_mls(etree.tostring(sbdh))
    assert mls.valid
    assert mls.referenced_instance_identifier == ORIGINAL_INSTANCE_IDENTIFIER


def test_parse_accepts_element():
    mls = parse_mls(etree.fromstring(MLS_POSITIVE.read_bytes()))
    assert mls.valid and mls.response_code == 'AB'


def test_parse_without_validation_skips_schematron():
    with patch('peppol_py.mls.validate_peppol_document') as validate:
        mls = parse_mls(MLS_POSITIVE.read_bytes(), validate=False)
    validate.assert_not_called()
    assert mls.response_code == 'AB'


# --- never raises on bad content (SPOG on MLS 6.3.3) ----------------------------------

@pytest.mark.parametrize('content', [b'not xml', b'', b'<Invoice xmlns="urn:x"/>'])
def test_parse_garbage_returns_errors_instead_of_raising(content):
    mls = parse_mls(content)
    assert not mls.valid
    assert mls.response_code is None


def test_parse_missing_document_response_reports_errors():
    mls = parse_mls(modified(MLS_POSITIVE, '/*/cac:DocumentResponse', remove=True))
    assert {'MLS-DOCREF', 'SCH-MLS-17'} <= error_codes(mls)


def test_parse_missing_required_xsd_elements():
    mls = parse_mls(modified(MLS_POSITIVE, '/*/cbc:ID', remove=True))
    assert 'MLS-ID' in error_codes(mls)


# --- schematron ------------------------------------------------------------------------

@pytest.mark.parametrize('xpath, value, attribute, expected', [
    ('/*/cbc:CustomizationID', 'urn:peppol:edec:mlr:1.0', None, 'SCH-MLS-01'),
    ('/*/cbc:ProfileID', 'urn:other', None, 'SCH-MLS-02'),
    ('/*/cbc:IssueDate', '2025-02-05Z', None, 'SCH-MLS-04'),
    ('/*/cbc:IssueTime', '23:07:22', None, 'SCH-MLS-06'),
    ('/*/cac:SenderParty/cbc:EndpointID', 'PNO000063', None, 'SCH-MLS-09'),
    ('/*/cac:SenderParty/cbc:EndpointID', '0208', 'schemeID', 'SCH-MLS-11'),
    ('/*/cac:ReceiverParty/cbc:EndpointID', '0088', 'schemeID', 'SCH-MLS-16'),
    ('/*/cac:DocumentResponse/cac:Response/cbc:ResponseCode', 'OK', None, 'SCH-MLS-19'),
    ('/*/cac:DocumentResponse/cac:DocumentReference/cbc:ID', '', None, 'SCH-MLS-26'),
])
def test_schematron_rejects_invalid_positive_mls(xpath, value, attribute, expected):
    mls = parse_mls(modified(MLS_POSITIVE, xpath, value, attribute=attribute))
    assert expected in error_codes(mls)
    assert not mls.valid


def test_schematron_requires_description_on_rejection():
    mls = parse_mls(modified(MLS_REJECTION, '/*/cac:DocumentResponse/cac:Response/cbc:Description', remove=True))
    assert 'SCH-MLS-20' in error_codes(mls)


def test_schematron_requires_failure_issue_on_rejection():
    content = MLS_REJECTION.read_bytes().replace(b'>BV<', b'>BW<').replace(b'>FD<', b'>BW<')
    assert 'SCH-MLS-24' in error_codes(parse_mls(content))


def test_schematron_forbids_failures_in_positive_mls():
    content = MLS_REJECTION.read_bytes().replace(b'<cbc:ResponseCode>RE<', b'<cbc:ResponseCode>AP<')
    assert 'SCH-MLS-25' in error_codes(parse_mls(content))


def test_schematron_allows_warnings_in_positive_mls():
    content = (MLS_REJECTION.read_bytes().replace(b'<cbc:ResponseCode>RE<', b'<cbc:ResponseCode>AP<')
               .replace(b'>BV<', b'>BW<').replace(b'>FD<', b'>BW<'))
    mls = parse_mls(content)
    assert mls.valid, mls.errors
    assert mls.is_positive


def test_schematron_rejects_unknown_status_reason():
    content = MLS_REJECTION.read_bytes().replace(b'>FD<', b'>XX<')
    assert 'SCH-MLS-31' in error_codes(parse_mls(content))


def test_spid_is_matched_case_insensitively():
    content = MLS_REJECTION.read_bytes().replace(b'000592-MLS.customer1', b'000592-mls.customer1')
    assert parse_mls(content).valid


# --- received over AS4 -------------------------------------------------------------------

@pytest.fixture(scope='module')
def c2(tmp_path_factory):
    """Us: the original sender, now receiving the MLS."""
    return make_access_point(tmp_path_factory.mktemp('c2'), 'PDK000592')


@pytest.fixture(scope='module')
def c3(tmp_path_factory):
    """The Access Point that received our document and sends the MLS."""
    return make_access_point(tmp_path_factory.mktemp('c3'), 'PNO000063')


def send_mls(c3, c2, mls_path=MLS_POSITIVE, sbdh_sender='0242:000063', sbdh_receiver='0242:000592',
             document_type=MLS_DOCUMENT_TYPE, process_type=MLS_PROCESS_TYPE, mls_content=None):
    root = etree.fromstring(mls_content or mls_path.read_bytes())
    content, sbdh = wrap_ubl_in_peppol_standard_business_document_header(
        root, '2025-02-05T23:07:22+00:00', document_type, process_type, sbdh_sender, 'NO', sbdh_receiver)
    with patch('peppol_py.as4_sender.encrypt_as4_document', python_encrypt_as4_document()):
        body, headers = get_headers_and_body_for_posting_as4_document(
            content, sbdh, '2025-02-05T23:07:22+00:00', document_type, process_type, sbdh_sender, sbdh_receiver,
            c2.cn, 'xmlsec1', c3.keyfile, '', c3.cert, c2.cert, c3.cn, message_id='mls-1@c3.example.com')

    received = []
    response = handle_as4_request(body, headers, c2.keyfile, '', c2.certfile, on_message=received.append,
                                  validate_sender_certificate=lambda cert: None)
    return response, received


def test_receive_mls_end_to_end(c2, c3):
    response, received = send_mls(c3, c2)

    assert response.error is None
    assert is_mls(received[0])

    mls = parse_received_mls(received[0], our_common_name='PDK000592')
    assert mls.valid, mls.errors
    assert mls.referenced_instance_identifier == ORIGINAL_INSTANCE_IDENTIFIER
    assert mls.response_code == 'AB'
    assert mls.as4_message_id == 'mls-1@c3.example.com'
    assert mls.received_timestamp == received[0].received_timestamp


def test_erroneous_mls_still_gets_an_as4_receipt(c2, c3):
    """SPOG on MLS 6.3.3: erroneous MLS messages MUST NOT be rejected on the AS4 layer."""
    content = MLS_REJECTION.read_bytes().replace(b'<cbc:Description>Rejected due to validation errors</cbc:Description>', b'')
    response, received = send_mls(c3, c2, mls_content=content)

    assert response.error is None
    assert b'Receipt' in response.body
    mls = parse_received_mls(received[0], our_common_name='PDK000592')
    assert 'SCH-MLS-20' in error_codes(mls)


def test_mls_sender_must_be_the_sending_access_point(c2, c3):
    content = MLS_POSITIVE.read_bytes().replace(b'>000063<', b'>000077<')
    _, received = send_mls(c3, c2, mls_content=content)
    mls = parse_received_mls(received[0])
    assert 'OP-MLS-21' in error_codes(mls)


def test_mls_receiver_must_start_with_our_main_id(c2, c3):
    content = MLS_POSITIVE.read_bytes().replace(b'>000592<', b'>000111<')
    _, received = send_mls(c3, c2, mls_content=content, sbdh_receiver='0242:000111')
    mls = parse_received_mls(received[0], our_common_name='PDK000592')
    assert 'OP-MLS-22' in error_codes(mls)


def test_receiver_check_skipped_without_our_common_name(c2, c3):
    content = MLS_POSITIVE.read_bytes().replace(b'>000592<', b'>000111<')
    _, received = send_mls(c3, c2, mls_content=content, sbdh_receiver='0242:000111')
    assert 'OP-MLS-22' not in error_codes(parse_received_mls(received[0]))


def test_mls_sbdh_parties_must_be_spis_ids(c2, c3):
    _, received = send_mls(c3, c2, sbdh_sender='0088:5798000000001')
    mls = parse_received_mls(received[0])
    assert 'MLS-SBDH' in error_codes(mls)


def test_non_mls_document_is_flagged(c2, c3):
    _, received = send_mls(c3, c2, document_type='urn:other::Doc##x::1.0', process_type='urn:other:process')
    assert not is_mls(received[0])
    assert 'MLS-DOCTYPE' in error_codes(parse_received_mls(received[0]))
