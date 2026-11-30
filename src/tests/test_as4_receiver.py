"""
Tests for the AS4 receiver.

Messages are built with our own sender, so these are round trips: sender ->
handle_as4_request -> receipt -> sender's receipt check. The xmlsec1 binary
used for encryption by the sender is replaced by an equivalent Python
implementation so the tests run without it, and one test uses the real binary.
"""
import base64
import datetime
import gzip
import hashlib
import os
import shutil
from collections import namedtuple
from pathlib import Path
from unittest.mock import patch

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.x509.oid import NameOID
from lxml import etree

from peppol_py import AS4Error, SendPeppolError, handle_as4_request
from peppol_py.as4_receiver import (
    DS_NS, EB_NS, find_element_by_id, parse_multipart_related, verify_reference_digest,
    canonicalize_for_reference, verify_signature_value, get_signing_certificate,
)
from peppol_py.as4_sender import get_headers_and_body_for_posting_as4_document, post_edelivery_as4_document
from peppol_py.sender import get_document_type_from_ubl, wrap_ubl_in_peppol_standard_business_document_header

TESTS_DIR = Path(__file__).parent
SAMPLE_INVOICE = TESTS_DIR / 'data' / 'invoice.xml'

PROCESS_TYPE = 'urn:fdc:peppol.eu:2017:poacc:billing:01:1.0'
SENDER_ID = '0096:PDK000592'
RECEIVER_ID = '9922:NGTBCNTRLP1001'
TIMESTAMP = '2025-01-15T12:00:00+00:00'
INSTANCE_IDENTIFIER = '90f14eff-3705-4869-ad3c-caae270a234e'
EB = f'{{{EB_NS}}}'

AccessPoint = namedtuple('AccessPoint', 'cn keyfile certfile cert')


def make_access_point(directory, common_name, password=None):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder()
            .subject_name(name).issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=1))
            .sign(key, hashes.SHA256()))

    encryption = serialization.BestAvailableEncryption(password.encode()) if password else serialization.NoEncryption()
    keyfile = directory / f'{common_name}-key.pem'
    keyfile.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, encryption))
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)
    certfile = directory / f'{common_name}-cert.pem'
    certfile.write_bytes(cert_pem)
    return AccessPoint(common_name, str(keyfile), str(certfile), cert_pem)


@pytest.fixture(scope='module')
def sender(tmp_path_factory):
    return make_access_point(tmp_path_factory.mktemp('sender'), 'PDK000592')


@pytest.fixture(scope='module')
def receiver(tmp_path_factory):
    return make_access_point(tmp_path_factory.mktemp('receiver'), 'PNO000063')


def python_encrypt_as4_document(tamper_ciphertext=False):
    """Same output as wsse.encrypt_as4_document (xmlsec1 binary): RSA-OAEP-SHA256 / MGF1-SHA256 key transport
    and AES-128-GCM with the 12 byte IV prepended and the tag appended."""
    def encrypt(document_content, receiver_cert, xmlsec_path):
        gzipped = gzip.compress(document_content)
        gzipped_hash = base64.b64encode(hashlib.sha256(gzipped).digest()).decode()

        session_key = AESGCM.generate_key(bit_length=128)
        iv = os.urandom(12)
        ciphertext = iv + AESGCM(session_key).encrypt(iv, gzipped, None)
        if tamper_ciphertext:
            ciphertext = ciphertext[:-1] + bytes([ciphertext[-1] ^ 1])

        public_key = x509.load_pem_x509_certificate(receiver_cert).public_key()
        encrypted_key = public_key.encrypt(session_key, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
        return base64.b64encode(encrypted_key).decode(), ciphertext, gzipped_hash
    return encrypt


def make_sbdh(**overrides):
    root = etree.fromstring(SAMPLE_INVOICE.read_bytes())
    doc_type = get_document_type_from_ubl(root, document_type_version='2.1')
    args = dict(sender_id=SENDER_ID, receiver_id=RECEIVER_ID, document_type=doc_type)
    args.update(overrides)
    content, sbdh_xml = wrap_ubl_in_peppol_standard_business_document_header(
        root, TIMESTAMP, args['document_type'], PROCESS_TYPE, args['sender_id'], 'DK', args['receiver_id'],
        instance_identifier=INSTANCE_IDENTIFIER,
    )
    return content, sbdh_xml, doc_type


def build_message(sender, receiver, message_id='msg-1@example.com', sbdh=None, encrypt=None,
                  original_sender=SENDER_ID, final_recipient=RECEIVER_ID, to_party_id=None):
    content, sbdh_xml, doc_type = sbdh or make_sbdh()
    with patch('peppol_py.as4_sender.encrypt_as4_document', encrypt or python_encrypt_as4_document()):
        return get_headers_and_body_for_posting_as4_document(
            content, sbdh_xml, TIMESTAMP, doc_type, PROCESS_TYPE, original_sender, final_recipient,
            to_party_id or receiver.cn, 'xmlsec1', sender.keyfile, '', sender.cert, receiver.cert, sender.cn,
            message_id=message_id,
        )


def receive(receiver, body, headers, on_message=None, **kwargs):
    received = []
    kwargs.setdefault('validate_sender_certificate', lambda cert: None)
    response = handle_as4_request(
        body, headers, receiver.keyfile, '', receiver.certfile,
        on_message=on_message or received.append, **kwargs,
    )
    return response, received


def parse_response(response):
    assert response.status_code in (200, 400)
    assert response.headers['Content-Type'].startswith('application/soap+xml')
    return etree.fromstring(response.body)


def assert_signal_signed_by(envelope, access_point):
    """Verify the signature of a receipt or error we produced, using the receiver's own verification code."""
    signature = envelope.find(f'.//{{{DS_NS}}}Signature')
    cert_der = get_signing_certificate(envelope, signature)
    assert cert_der == x509.load_pem_x509_certificate(access_point.cert).public_bytes(serialization.Encoding.DER)

    signed_info = signature.find(f'{{{DS_NS}}}SignedInfo')
    verify_signature_value(signature, signed_info, cert_der)
    uris = []
    for reference in signed_info.findall(f'{{{DS_NS}}}Reference'):
        element = find_element_by_id(envelope, reference.get('URI')[1:])
        verify_reference_digest(reference, canonicalize_for_reference(reference, element))
        uris.append(reference.get('URI'))
    assert sorted(uris) == ['#body', '#messaging']


def error_of(response):
    envelope = parse_response(response)
    return envelope.find(f'.//{EB}SignalMessage/{EB}Error')


def incoming_references(body):
    soap = body[body.index(b'<env:Envelope'):]
    soap = soap[:soap.index(b'</env:Envelope>') + len(b'</env:Envelope>')]
    envelope = etree.fromstring(soap)
    return [r.get('URI') for r in envelope.findall(f'.//{{{DS_NS}}}SignedInfo/{{{DS_NS}}}Reference')]


# --- successful reception ------------------------------------------------------

def test_receives_document_sent_by_our_sender(sender, receiver):
    content, sbdh_xml, doc_type = make_sbdh()
    body, headers = build_message(sender, receiver, sbdh=(content, sbdh_xml, doc_type))

    response, received = receive(receiver, body, headers)

    assert response.error is None
    assert len(received) == 1
    message = received[0]
    assert message.payload == content
    assert message.message_id == 'msg-1@example.com'
    assert message.conversation_id == 'msg-1@example.com'
    assert message.timestamp == TIMESTAMP
    assert message.from_party_id == 'PDK000592'
    assert message.sender_common_name == 'PDK000592'
    assert message.to_party_id == 'PNO000063'
    assert message.original_sender == SENDER_ID
    assert message.final_recipient == RECEIVER_ID
    assert message.instance_identifier == INSTANCE_IDENTIFIER
    assert message.document_type == doc_type
    assert message.process_type == PROCESS_TYPE
    assert message.country_c1 == 'DK'
    assert message.transport_profile == 'peppol-transport-as4-v2_0'
    assert message.action == 'busdox-docid-qns::' + doc_type
    assert message.service == PROCESS_TYPE
    assert message.service_type == 'cenbii-procid-ubl'
    assert message.sender_certificate == sender.cert
    assert message.sbdh.findtext('.//{*}InstanceIdentifier') == INSTANCE_IDENTIFIER
    assert message.received_timestamp.tzinfo is not None
    assert response.message is message


def test_receipt_is_signed_and_references_incoming_message(sender, receiver):
    body, headers = build_message(sender, receiver)
    response, _ = receive(receiver, body, headers)

    envelope = parse_response(response)
    signal = envelope.find(f'.//{EB}SignalMessage')
    assert signal.findtext(f'{EB}MessageInfo/{EB}RefToMessageId') == 'msg-1@example.com'
    assert signal.findtext(f'{EB}MessageInfo/{EB}MessageId')
    assert signal.findtext(f'{EB}MessageInfo/{EB}Timestamp').endswith('Z')

    nr_references = signal.findall(f'{EB}Receipt/{{*}}NonRepudiationInformation/{{*}}MessagePartNRInformation/{{{DS_NS}}}Reference')
    assert [r.get('URI') for r in nr_references] == incoming_references(body)
    assert all(r.findtext(f'{{{DS_NS}}}DigestValue') for r in nr_references)

    assert_signal_signed_by(envelope, receiver)


def test_our_sender_accepts_our_receipt(sender, receiver):
    body, headers = build_message(sender, receiver)
    response, _ = receive(receiver, body, headers)

    fake_response = namedtuple('Response', 'status_code content')(response.status_code, response.body)
    with patch('peppol_py.as4_sender.requests.post', return_value=fake_response):
        post_edelivery_as4_document('https://ap.example.com/as4', body, headers, timeout=1, user_agent='test')


def test_receives_with_password_protected_key(tmp_path, sender):
    receiver = make_access_point(tmp_path, 'PNO000064', password='secret')
    body, headers = build_message(sender, receiver)
    received = []
    response = handle_as4_request(body, headers, receiver.keyfile, 'secret', receiver.certfile,
                                  on_message=received.append, validate_sender_certificate=lambda cert: None)
    assert response.error is None
    assert len(received) == 1


def test_header_lookup_is_case_insensitive(sender, receiver):
    body, headers = build_message(sender, receiver)
    headers = {k.lower(): v for k, v in headers.items()}
    response, received = receive(receiver, body, headers)
    assert response.error is None and len(received) == 1


@pytest.mark.skipif(shutil.which('xmlsec1') is None, reason='xmlsec1 binary not available')
def test_receives_document_encrypted_with_real_xmlsec(sender, receiver):
    from peppol_py.wsse import encrypt_as4_document
    content, sbdh_xml, doc_type = make_sbdh()
    body, headers = build_message(sender, receiver, sbdh=(content, sbdh_xml, doc_type), encrypt=encrypt_as4_document)

    response, received = receive(receiver, body, headers)
    assert response.error is None
    assert received[0].payload == content


# --- duplicates ------------------------------------------------------------------

def test_duplicate_gets_receipt_without_redelivery(sender, receiver):
    body, headers = build_message(sender, receiver, message_id='dup@example.com')
    seen = []

    response, received = receive(receiver, body, headers, is_duplicate=lambda message_id: seen.append(message_id) or True)

    assert seen == ['dup@example.com']
    assert received == []
    assert response.duplicate is True and response.error is None
    assert parse_response(response).find(f'.//{EB}Receipt') is not None


def test_not_duplicate_is_delivered(sender, receiver):
    body, headers = build_message(sender, receiver)
    response, received = receive(receiver, body, headers, is_duplicate=lambda message_id: False)
    assert len(received) == 1 and response.duplicate is False


def test_duplicate_check_happens_after_signature_verification(sender, receiver):
    body, headers = build_message(sender, receiver)
    body = body.replace(b'msg-1@example.com', b'msg-2@example.com')
    seen = []
    response, _ = receive(receiver, body, headers, is_duplicate=seen.append)
    assert seen == []
    assert response.error.error_code == 'EBMS:0101'


# --- rejections from the application ---------------------------------------------

def test_application_can_reject_as_not_serviced(sender, receiver):
    body, headers = build_message(sender, receiver)

    def on_message(message):
        raise AS4Error.not_serviced()

    response, _ = receive(receiver, body, headers, on_message=on_message)

    error = error_of(response)
    assert error.get('errorCode') == 'EBMS:0004'
    assert error.get('severity') == 'failure'
    assert error.get('refToMessageInError') == 'msg-1@example.com'
    assert error.findtext(f'{EB}ErrorDetail') == 'PEPPOL:NOT_SERVICED'
    assert response.message is not None
    assert_signal_signed_by(parse_response(response), receiver)


def test_our_sender_reports_not_serviced_error(sender, receiver):
    body, headers = build_message(sender, receiver)

    def on_message(message):
        raise AS4Error.not_serviced()

    response, _ = receive(receiver, body, headers, on_message=on_message)
    fake_response = namedtuple('Response', 'status_code content')(response.status_code, response.body)
    with patch('peppol_py.as4_sender.requests.post', return_value=fake_response):
        with pytest.raises(SendPeppolError) as exc_info:
            post_edelivery_as4_document('https://ap.example.com/as4', body, headers, timeout=1, user_agent='test')
    assert exc_info.value.endpoint['error_msg'] == 'PEPPOL:NOT_SERVICED'


def test_unexpected_application_error_is_delivery_failure(sender, receiver):
    body, headers = build_message(sender, receiver)

    def on_message(message):
        raise RuntimeError('database password is hunter2')

    response, _ = receive(receiver, body, headers, on_message=on_message)
    assert response.error.error_code == 'EBMS:0202'
    error = error_of(response)
    assert error.get('shortDescription') == 'DeliveryFailure'
    assert error.get('category') == 'Communication'
    # eDelivery AS4: no receipt when the message could not be processed
    assert parse_response(response).find(f'.//{EB}Receipt') is None
    assert b'hunter2' not in response.body
    assert response.status_code == 200


def test_ebms_errors_use_http_200(sender, receiver):
    body, headers = build_message(sender, receiver, encrypt=python_encrypt_as4_document(tamper_ciphertext=True))
    response, _ = receive(receiver, body, headers)
    assert response.error.error_code == 'EBMS:0102'
    assert response.status_code == 200


def test_unknown_error_code_is_rejected():
    with pytest.raises(ValueError):
        AS4Error('EBMS:9999', 'nope')


# --- security ----------------------------------------------------------------------

def test_rejects_tampered_messaging_header(sender, receiver):
    body, headers = build_message(sender, receiver)
    body = body.replace(b'name="originalSender" type="iso6523-actorid-upis">0096:PDK000592',
                        b'name="originalSender" type="iso6523-actorid-upis">0096:PDK000593')
    response, received = receive(receiver, body, headers)
    assert received == []
    assert response.error.error_code == 'EBMS:0101'


def test_rejects_tampered_payload(sender, receiver):
    body, headers = build_message(sender, receiver, encrypt=python_encrypt_as4_document(tamper_ciphertext=True))
    response, received = receive(receiver, body, headers)
    assert received == []
    assert response.error.error_code == 'EBMS:0102'


def test_rejects_message_encrypted_for_another_access_point(tmp_path, sender, receiver):
    other = make_access_point(tmp_path, 'PNO000063')  # same CN, different key
    body, headers = build_message(sender, other)
    response, received = receive(receiver, body, headers)
    assert received == []
    assert response.error.error_code == 'EBMS:0102'


def test_rejects_unsigned_message(sender, receiver):
    body, headers = build_message(sender, receiver)
    start = body.index(b'<ds:Signature')
    end = body.index(b'</ds:Signature>') + len(b'</ds:Signature>')
    response, received = receive(receiver, body[:start] + body[end:], headers)
    assert received == []
    assert response.error.error_code == 'EBMS:0103'


def test_rejects_untrusted_sender_certificate(sender, receiver):
    body, headers = build_message(sender, receiver)

    def reject(cert):
        raise ValueError('not issued by the Peppol AP CA')

    response, received = receive(receiver, body, headers, validate_sender_certificate=reject)
    assert received == []
    assert response.error.error_code == 'EBMS:0101'
    assert 'Peppol AP CA' in response.error.description


def test_validates_sender_certificate_against_peppol_pki_by_default(sender, receiver):
    body, headers = build_message(sender, receiver)
    with patch('peppol_py.as4_receiver.validate_certificate', side_effect=ValueError('untrusted')) as validate:
        response = handle_as4_request(body, headers, receiver.keyfile, '', receiver.certfile,
                                      on_message=lambda m: None, test_environment=False)
    validate.assert_called_once_with(sender.cert, False)
    assert response.error.error_code == 'EBMS:0101'


def test_rejects_from_party_not_matching_signing_certificate(tmp_path, receiver):
    impostor = make_access_point(tmp_path, 'PDK000999')
    body, headers = build_message(impostor, receiver)
    body = body.replace(b'>PDK000999</ns2:PartyId>', b'>PDK000592</ns2:PartyId>')
    response, received = receive(receiver, body, headers)
    assert received == []
    assert response.error.error_code == 'EBMS:0101'


def test_rejects_message_for_another_access_point(sender, receiver):
    body, headers = build_message(sender, receiver, to_party_id='PNO000999')
    response, received = receive(receiver, body, headers)
    assert received == []
    assert response.error.error_code == 'EBMS:0003'


def test_rejects_signature_wrapping(sender, receiver):
    """A second element with the signed id must not let an attacker swap in an unsigned Messaging."""
    body, headers = build_message(sender, receiver)
    body = body.replace(b'<wsse:Security', b'<wrapper xmlns:wsu="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd" wsu:Id="messaging"/><wsse:Security', 1)
    response, received = receive(receiver, body, headers)
    assert received == []
    assert response.error.error_code == 'EBMS:0101'


def test_rejects_gzip_bomb(sender, receiver):
    body, headers = build_message(sender, receiver)
    response, received = receive(receiver, body, headers, max_payload_size=100)
    assert received == []
    assert response.error.error_code == 'EBMS:0303'


# --- SBDH consistency --------------------------------------------------------------

def test_rejects_sbdh_receiver_not_matching_final_recipient(sender, receiver):
    body, headers = build_message(sender, receiver, sbdh=make_sbdh(receiver_id='9922:SOMEONEELSE'))
    response, received = receive(receiver, body, headers)
    assert received == []
    assert response.error.error_code == 'EBMS:0003'
    assert 'finalRecipient' in response.error.description


def test_rejects_sbdh_sender_not_matching_original_sender(sender, receiver):
    body, headers = build_message(sender, receiver, sbdh=make_sbdh(sender_id='0096:PDK000999'))
    response, _ = receive(receiver, body, headers)
    assert response.error.error_code == 'EBMS:0003'
    assert 'originalSender' in response.error.description


def test_participant_ids_are_compared_case_insensitively(sender, receiver):
    body, headers = build_message(sender, receiver, sbdh=make_sbdh(receiver_id=RECEIVER_ID.lower()))
    response, received = receive(receiver, body, headers)
    assert response.error is None and len(received) == 1


def test_missing_country_c1_is_accepted(sender, receiver):
    # A missing COUNTRY_C1 is a content problem, and an erroneous MLS must not be rejected on the AS4 layer
    _, sbdh_xml, doc_type = make_sbdh()
    for scope in sbdh_xml.findall('.//{*}Scope'):
        if scope.findtext('{*}Type') == 'COUNTRY_C1':
            scope.getparent().remove(scope)
    body, headers = build_message(sender, receiver, sbdh=(etree.tostring(sbdh_xml), sbdh_xml, doc_type))
    response, received = receive(receiver, body, headers)
    assert response.error is None
    assert received[0].country_c1 is None


def test_rejects_sbdh_document_type_not_matching_action(sender, receiver):
    content, sbdh_xml, doc_type = make_sbdh(document_type='urn:other:doctype::2.1')
    body, headers = build_message(sender, receiver, sbdh=(content, sbdh_xml, make_sbdh()[2]))
    response, _ = receive(receiver, body, headers)
    assert response.error.error_code == 'EBMS:0003'
    assert 'Action' in response.error.description


# --- ebMS test messages ------------------------------------------------------------

TEST_SERVICE = 'http://docs.oasis-open.org/ebxml-msg/ebms/v3.0/ns/core/200704/service'
TEST_ACTION = 'http://docs.oasis-open.org/ebxml-msg/ebms/v3.0/ns/core/200704/test'


def build_test_message(sender, receiver, service=TEST_SERVICE, action=TEST_ACTION, without_payload=False):
    """Build a message with our sender, changing the CollaborationInfo before it is signed."""
    from peppol_py import as4_sender

    def envelope_with_test_service(*args, **kwargs):
        attachment_id, envelope, messaging, body = as4_sender_generate_as4_envelope(*args, **kwargs)
        collaboration_info = messaging.find(f'.//{EB}CollaborationInfo')
        service_element = collaboration_info.find(f'{EB}Service')
        service_element.text = service
        service_element.attrib.pop('type', None)
        collaboration_info.find(f'{EB}Action').text = action
        if without_payload:
            payload_info = messaging.find(f'.//{EB}PayloadInfo')
            payload_info.getparent().remove(payload_info)
        return attachment_id, envelope, messaging, body

    as4_sender_generate_as4_envelope = as4_sender.generate_as4_envelope
    with patch('peppol_py.as4_sender.generate_as4_envelope', envelope_with_test_service):
        return build_message(sender, receiver, message_id='ping@example.com')


def test_test_message_gets_receipt_without_delivery(sender, receiver):
    body, headers = build_test_message(sender, receiver)
    duplicate_checks = []

    response, received = receive(receiver, body, headers, is_duplicate=lambda m: duplicate_checks.append(m) or False)

    assert received == [] and duplicate_checks == []
    assert response.error is None and response.message is None
    assert response.test_message is True
    envelope = parse_response(response)
    assert envelope.findtext(f'.//{EB}RefToMessageId') == 'ping@example.com'
    assert envelope.find(f'.//{EB}Receipt') is not None
    assert_signal_signed_by(envelope, receiver)


def test_test_message_without_payload_gets_receipt(sender, receiver):
    body, headers = build_test_message(sender, receiver, without_payload=True)
    response, received = receive(receiver, body, headers)
    assert received == [] and response.error is None and response.test_message is True


def test_test_message_is_still_verified(sender, receiver):
    body, headers = build_test_message(sender, receiver)

    def reject(cert):
        raise ValueError('not issued by the Peppol AP CA')

    response, _ = receive(receiver, body, headers, validate_sender_certificate=reject)
    assert response.error.error_code == 'EBMS:0101'
    assert response.test_message is False


def test_test_message_with_tampered_messaging_header_is_rejected(sender, receiver):
    body, headers = build_test_message(sender, receiver)
    body = body.replace(b'ping@example.com', b'pong@example.com', 1)
    response, _ = receive(receiver, body, headers)
    assert response.error.error_code == 'EBMS:0101'


def test_test_action_requires_test_service(sender, receiver):
    # Only the combination is a test message (ebMS Core 5.2.2.9), anything else is processed normally
    body, headers = build_test_message(sender, receiver, service=PROCESS_TYPE)
    response, received = receive(receiver, body, headers)
    assert response.test_message is False
    assert received == [] and response.error.error_code == 'EBMS:0003'


# --- malformed requests --------------------------------------------------------------

# Requests that cannot be parsed get HTTP 400, like phase4 does

def test_rejects_non_multipart_request(receiver):
    response, _ = receive(receiver, b'<x/>', {'Content-Type': 'application/soap+xml'})
    assert response.error.error_code == 'EBMS:0009'
    assert response.status_code == 400
    assert error_of(response).get('refToMessageInError') is None


def test_rejects_missing_content_type(receiver):
    response, _ = receive(receiver, b'', {})
    assert response.error.error_code == 'EBMS:0009'
    assert response.status_code == 400


def test_rejects_invalid_soap(receiver):
    body = b'--b\r\nContent-Type: application/soap+xml\r\n\r\nnot xml\r\n--b--\r\n'
    response, _ = receive(receiver, body, {'Content-Type': 'multipart/related; boundary=b'})
    assert response.error.error_code == 'EBMS:0009'
    assert response.status_code == 400


def test_rejects_non_soap_12_envelope(receiver):
    body = b'--b\r\nContent-Type: application/soap+xml\r\n\r\n<Envelope/>\r\n--b--\r\n'
    response, _ = receive(receiver, body, {'Content-Type': 'multipart/related; boundary=b'})
    assert response.status_code == 400


def test_missing_messaging_header_is_http_200(receiver):
    envelope = b'<env:Envelope xmlns:env="http://www.w3.org/2003/05/soap-envelope"><env:Header/><env:Body/></env:Envelope>'
    body = b'--b\r\nContent-Type: application/soap+xml\r\n\r\n' + envelope + b'\r\n--b--\r\n'
    response, _ = receive(receiver, body, {'Content-Type': 'multipart/related; boundary=b'})
    assert response.error.error_code == 'EBMS:0009'
    assert response.status_code == 200


# --- MIME parsing ----------------------------------------------------------------------

def test_mime_parser_keeps_binary_attachment_intact():
    """phase4 and others send the attachment with Content-Transfer-Encoding binary."""
    attachment = bytes(range(256)) + b'\r\n--notboundary\r\n\n\r' + os.urandom(1000)
    body = (b'--MIMEBoundary_x\r\n'
            b'Content-Type: application/soap+xml\r\nContent-ID: <root@example.com>\r\n\r\n'
            b'<env/>\r\n'
            b'--MIMEBoundary_x\r\n'
            b'Content-Type: application/octet-stream\r\nContent-Transfer-Encoding: binary\r\n'
            b'Content-ID: <att@example.com>\r\n\r\n'
            + attachment +
            b'\r\n--MIMEBoundary_x--\r\n')

    parts, start = parse_multipart_related(body, 'multipart/related; type="application/soap+xml"; boundary="MIMEBoundary_x"; start="<root@example.com>"')

    assert start == '<root@example.com>'
    assert parts == [('root@example.com', b'<env/>'), ('att@example.com', attachment)]


def test_mime_parser_decodes_base64_attachment():
    payload = os.urandom(300)
    encoded = base64.encodebytes(payload)
    body = (b'--b\r\nContent-ID: <a>\r\n\r\n<env/>\r\n'
            b'--b\r\nContent-Transfer-Encoding: base64\r\nContent-ID: <b>\r\n\r\n' + encoded + b'\r\n--b--')
    parts, _ = parse_multipart_related(body, 'multipart/related; boundary=b')
    assert parts[1] == ('b', payload)


# --- sender handling of responses ------------------------------------------------------

PHASE4_DUPLICATE_RESPONSE = b"""<?xml version="1.0" encoding="UTF-8"?>
<S12:Envelope xmlns:S12="http://www.w3.org/2003/05/soap-envelope"
              xmlns:eb="http://docs.oasis-open.org/ebxml-msg/ebms/v3.0/ns/core/200704/">
  <S12:Header>
    <eb:Messaging S12:mustUnderstand="true">
      <eb:SignalMessage>
        <eb:MessageInfo><eb:Timestamp>2025-01-15T12:00:01Z</eb:Timestamp><eb:MessageId>sig@phase4</eb:MessageId>
          <eb:RefToMessageId>msg-1@example.com</eb:RefToMessageId></eb:MessageInfo>
        <eb:Error category="Content" errorCode="EBMS:4001" origin="ebMS" refToMessageInError="msg-1@example.com"
                  severity="failure" shortDescription="DuplicateDetected">
          <eb:ErrorDetail>Another message with the same ID was already received!</eb:ErrorDetail>
        </eb:Error>
      </eb:SignalMessage>
    </eb:Messaging>
  </S12:Header>
  <S12:Body/>
</S12:Envelope>"""


def post_with_response(status_code, content):
    fake_response = namedtuple('Response', 'status_code content')(status_code, content)
    with patch('peppol_py.as4_sender.requests.post', return_value=fake_response):
        return post_edelivery_as4_document('https://ap.example.com/as4', b'body', {}, timeout=1, user_agent='test')


def test_sender_treats_phase4_duplicate_error_as_delivered():
    assert post_with_response(200, PHASE4_DUPLICATE_RESPONSE) is True


def test_sender_returns_false_for_normal_receipt(sender, receiver):
    body, headers = build_message(sender, receiver)
    response, _ = receive(receiver, body, headers)
    assert post_with_response(response.status_code, response.body) is False


def test_sender_still_raises_on_other_errors():
    other_error = PHASE4_DUPLICATE_RESPONSE.replace(b'EBMS:4001', b'EBMS:0004')
    with pytest.raises(SendPeppolError) as exc_info:
        post_with_response(200, other_error)
    assert exc_info.value.code == 'server-error'


def test_sender_reports_http_400_error_from_our_receiver(receiver):
    response, _ = receive(receiver, b'<x/>', {'Content-Type': 'application/soap+xml'})
    with pytest.raises(SendPeppolError) as exc_info:
        post_with_response(response.status_code, response.body)
    assert exc_info.value.endpoint['status_code'] == 400
    assert 'multipart/related' in exc_info.value.endpoint['error_msg']
