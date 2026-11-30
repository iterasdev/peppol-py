"""
Receiving side (C3) of Peppol AS4.

``handle_as4_request`` takes the raw body and headers of an incoming HTTP
POST and returns the HTTP response to send back. It does not run a server
and keeps no state: duplicate detection and delivery of the received
document are callbacks into the application.

The processing follows the Peppol AS4 profile 2.0 (one-way push, BST key
reference, SBDH payload in the first attachment):

1. parse the multipart/related MIME message and the SOAP envelope
2. validate the sender certificate (Peppol AP PKI) and verify the
   WS-Security signature over Body, Messaging and the attachment
3. decrypt (RSA-OAEP key transport, AES-GCM) and gunzip the attachment
4. check the SBDH against the AS4 headers
5. hand the document to the application, then return a signed AS4
   Receipt with non-repudiation information, or a signed AS4 Error
"""

import base64
import copy
import datetime
import email.message
import email.parser
import hashlib
import logging
import quopri
import urllib.parse
import zlib
from dataclasses import dataclass, field
from typing import Callable, Mapping, Optional

import asn1crypto.pem
from cryptography import x509
from cryptography.exceptions import InvalidSignature, InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from lxml import etree

from .as4 import NS2_NS as EB_NS, NAMESPACES as AS4_NAMESPACES, generate_as4_message_id
from .constants import ENV_NS, WSSE_NS, WSU_NS
from .sender import get_common_name_from_certificate, validate_certificate
from .wsse import (
    DS_NS, ENC_NS, ENC11_NS, XML_CANONICAL_C14N, WSS_ATTACHMENT_SIGNATURE_TRANSFORM,
    sign_as4_envelope_and_body,
)
from .xmlhelpers import get_element_maker

logger = logging.getLogger(__name__)

EBBP_NS = 'http://docs.oasis-open.org/ebxml-bp/ebbp-signals-2.0'
SBDH_NS = 'http://www.unece.org/cefact/namespaces/StandardBusinessDocumentHeader'
XML_INCLUSIVE_C14N = 'http://www.w3.org/TR/2001/REC-xml-c14n-20010315'

PEPPOL_AP_PARTY_TYPE = 'urn:fdc:peppol.eu:2017:identifiers:ap'
DOCUMENT_TYPE_SCHEME = 'busdox-docid-qns'

SOAP_CONTENT_TYPE = 'application/soap+xml; charset=UTF-8'

# Larger than any Peppol document; protects against gzip bombs
PEPPOL_TRANSPORT_PROFILE = 'peppol-transport-as4-v2_0'
# ebMS 3.0 test messages (ebMS Core 5.2.2.9), which eDelivery AS4 1.14 (3.2.4) requires can be kept from the
# business application
TEST_SERVICE = 'http://docs.oasis-open.org/ebxml-msg/ebms/v3.0/ns/core/200704/service'
TEST_ACTION = 'http://docs.oasis-open.org/ebxml-msg/ebms/v3.0/ns/core/200704/test'
DEFAULT_MAX_PAYLOAD_SIZE = 200 * 1000 * 1000

DIGEST_ALGORITHMS = {
    'http://www.w3.org/2000/09/xmldsig#sha1': hashlib.sha1,
    'http://www.w3.org/2001/04/xmlenc#sha256': hashlib.sha256,
    'http://www.w3.org/2001/04/xmldsig-more#sha384': hashlib.sha384,
    'http://www.w3.org/2001/04/xmlenc#sha512': hashlib.sha512,
}

SIGNATURE_ALGORITHMS = {
    'http://www.w3.org/2001/04/xmldsig-more#rsa-sha256': hashes.SHA256,
    'http://www.w3.org/2001/04/xmldsig-more#rsa-sha384': hashes.SHA384,
    'http://www.w3.org/2001/04/xmldsig-more#rsa-sha512': hashes.SHA512,
}

OAEP_DIGESTS = {
    'http://www.w3.org/2000/09/xmldsig#sha1': hashes.SHA1,
    'http://www.w3.org/2001/04/xmlenc#sha256': hashes.SHA256,
    'http://www.w3.org/2001/04/xmldsig-more#sha384': hashes.SHA384,
    'http://www.w3.org/2001/04/xmlenc#sha512': hashes.SHA512,
}

OAEP_MGFS = {
    'http://www.w3.org/2009/xmlenc11#mgf1sha1': hashes.SHA1,
    'http://www.w3.org/2009/xmlenc11#mgf1sha224': hashes.SHA224,
    'http://www.w3.org/2009/xmlenc11#mgf1sha256': hashes.SHA256,
    'http://www.w3.org/2009/xmlenc11#mgf1sha384': hashes.SHA384,
    'http://www.w3.org/2009/xmlenc11#mgf1sha512': hashes.SHA512,
}

KEY_TRANSPORT_RSA_OAEP = 'http://www.w3.org/2009/xmlenc11#rsa-oaep'
KEY_TRANSPORT_RSA_OAEP_MGF1P = 'http://www.w3.org/2001/04/xmlenc#rsa-oaep-mgf1p'

AES_GCM_ALGORITHMS = {
    'http://www.w3.org/2009/xmlenc11#aes128-gcm',
    'http://www.w3.org/2009/xmlenc11#aes192-gcm',
    'http://www.w3.org/2009/xmlenc11#aes256-gcm',
}
AES_GCM_IV_LENGTH = 12

# ebMS 3.0 Core section 6.7
EBMS_ERRORS = {
    'EBMS:0001': ('ValueNotRecognized', 'Content', 'ebMS'),
    'EBMS:0002': ('FeatureNotSupported', 'Content', 'ebMS'),
    'EBMS:0003': ('ValueInconsistent', 'Content', 'ebMS'),
    'EBMS:0004': ('Other', 'Content', 'ebMS'),
    'EBMS:0009': ('InvalidHeader', 'Content', 'ebMS'),
    'EBMS:0101': ('FailedAuthentication', 'Processing', 'security'),
    'EBMS:0102': ('FailedDecryption', 'Processing', 'security'),
    'EBMS:0103': ('PolicyNoncompliance', 'Processing', 'security'),
    'EBMS:0202': ('DeliveryFailure', 'Communication', 'reliability'),
    'EBMS:0303': ('DecompressionFailure', 'Communication', 'ebMS'),
}

PARSER = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)


class AS4Error(Exception):
    """An ebMS error to return to the sending Access Point.

    Raise it from ``on_message`` to reject a message, e.g. ``AS4Error.not_serviced()``.
    """

    def __init__(self, error_code: str, description: str, error_detail: Optional[str] = None, http_status: int = 200):
        if error_code not in EBMS_ERRORS:
            raise ValueError(f'Unknown ebMS error code {error_code}')
        super().__init__(description)
        self.error_code = error_code
        # ebMS errors are returned with HTTP 200 like phase4 does, except for requests that cannot be
        # parsed at all (400)
        self.http_status = http_status
        self.description = description
        self.error_detail = error_detail if error_detail is not None else description
        self.short_description, self.category, self.origin = EBMS_ERRORS[error_code]

    @classmethod
    def not_serviced(cls, description='The addressed participant is not serviced by this Access Point'):
        """Peppol AS4 profile 4.4: the final recipient is not serviced for the document type and process."""
        return cls('EBMS:0004', description, 'PEPPOL:NOT_SERVICED')


@dataclass
class ReceivedAS4Message:
    """A verified and decrypted incoming Peppol message."""
    message_id: str
    timestamp: str
    """AS4 MessageInfo/Timestamp set by the sender (M1 when this is a business document)."""
    received_timestamp: datetime.datetime
    """UTC time the request reached ``handle_as4_request`` (M3 when this is an MLS)."""
    conversation_id: str
    from_party_id: str
    to_party_id: str
    service: str
    service_type: Optional[str]
    action: str
    original_sender: str
    final_recipient: str
    sender_certificate: bytes
    """PEM certificate of the sending Access Point."""
    sender_common_name: str
    payload: bytes
    """The decompressed SBDH document."""
    sbdh: etree._Element = field(repr=False)
    instance_identifier: str
    """SBDH DocumentIdentification/InstanceIdentifier, referenced by an MLS for this document."""
    document_type: str
    process_type: str
    country_c1: Optional[str]
    """SBDH COUNTRY_C1 scope: the country of C1, or of C3 when this is an MLS (SPOG on MLS 9.3). None if
    missing. Used as SenderCountry in the Transaction Statistics Report."""

    @property
    def transport_profile(self) -> str:
        """The transport profile the message was received with, for the Transaction Statistics Report."""
        return PEPPOL_TRANSPORT_PROFILE


@dataclass
class AS4Response:
    """The HTTP response to return to the sending Access Point."""
    status_code: int
    headers: dict
    body: bytes
    message: Optional[ReceivedAS4Message] = None
    """The received message, when it was verified (also set for duplicates and rejections from on_message)."""
    error: Optional[AS4Error] = None
    """The error returned to the sender, if any."""
    duplicate: bool = False
    test_message: bool = False
    """True for an ebMS test message, which got a receipt without being passed to ``on_message``."""


def handle_as4_request(
    body: bytes,
    headers: Mapping[str, str],
    keyfile: str,
    keyfile_password: str,
    certfile: str,
    on_message: Callable[[ReceivedAS4Message], None],
    is_duplicate: Optional[Callable[[str], bool]] = None,
    test_environment: bool = True,
    validate_sender_certificate: Optional[Callable[[bytes], None]] = None,
    max_payload_size: int = DEFAULT_MAX_PAYLOAD_SIZE,
) -> AS4Response:
    """
    Handle an incoming Peppol AS4 message and return the response to send back.

    ``body`` (bytes): the raw HTTP request body.

    ``headers`` (mapping): the HTTP request headers, at least ``Content-Type``.

    ``keyfile``, ``keyfile_password``, ``certfile``: our Access Point key and certificate, used to
    decrypt the message and to sign the receipt.

    ``on_message`` (callable): called with a ``ReceivedAS4Message`` once the message is verified. It
    should store the message and return quickly, since the receipt is only sent when it returns. Raise
    ``AS4Error`` to reject the message, e.g. ``AS4Error.not_serviced()``. Any other exception is
    logged and returned to the sender as ``EBMS:0202`` DeliveryFailure without a receipt.
    ``on_message`` is not called for ebMS test messages (Service and Action of ebMS Core 5.2.2.9). They are
    verified like any other message and answered with a receipt, and the response has ``test_message`` set.

    ``is_duplicate`` (callable): optional, called with the AS4 MessageId. Return True if a message with
    this id was already received; the receipt is then sent again without calling ``on_message``.
    eDelivery AS4 requires duplicate detection but leaves the retention window to the implementation.
    Keep received MessageIds at least as long as senders may retry, which is longer than phase4's
    default of 10 minutes; days rather than minutes.

    ``test_environment`` (bool): validate the sender certificate against the Peppol test PKI.

    ``validate_sender_certificate`` (callable): optional replacement for the Peppol PKI validation of the
    sender certificate (PEM bytes). Raise to reject the certificate.

    ``max_payload_size`` (int): maximum size in bytes of the decompressed document.
    """
    received_timestamp = datetime.datetime.now(datetime.timezone.utc)

    with open(certfile, 'rb') as f:
        our_cert = f.read()

    if validate_sender_certificate is None:
        def validate_sender_certificate(cert):
            validate_certificate(cert, test_environment)

    user_message_id = None
    received = None
    try:
        envelope, attachments = parse_as4_request(body, headers)
        user_message, user_message_id = find_user_message(envelope)

        received, references = verify_and_decrypt(
            envelope, user_message, attachments, our_cert, keyfile, keyfile_password,
            validate_sender_certificate, max_payload_size, received_timestamp,
        )

        if received is None:
            logger.info('AS4 test message %s, sending receipt', user_message_id)
            response = make_receipt_response(references, user_message_id, our_cert, keyfile, keyfile_password)
            response.test_message = True
            return response

        if is_duplicate is not None and is_duplicate(received.message_id):
            logger.info('Duplicate AS4 message %s, sending receipt again', received.message_id)
            return make_receipt_response(references, received.message_id, our_cert, keyfile, keyfile_password,
                                         message=received, duplicate=True)

        on_message(received)

        return make_receipt_response(references, received.message_id, our_cert, keyfile, keyfile_password, message=received)
    except AS4Error as e:
        logger.info('Rejecting AS4 message %s: %s %s', user_message_id, e.error_code, e.description)
        return make_error_response(e, user_message_id, our_cert, keyfile, keyfile_password, message=received)
    except Exception:
        logger.exception('Unexpected error handling AS4 message %s', user_message_id)
        if received is not None:
            # The message was received and verified but could not be handed to the application
            error = AS4Error('EBMS:0202', 'The message could not be delivered')
        else:
            error = AS4Error('EBMS:0004', 'Internal error processing the message')
        return make_error_response(error, user_message_id, our_cert, keyfile, keyfile_password, message=received)


### PARSING ###

def get_header(headers, name):
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    return None


def parse_as4_request(body, headers):
    """Split the multipart/related request. Returns the SOAP envelope and a dict of attachments by cid: URI."""
    content_type = get_header(headers, 'Content-Type')
    if not content_type:
        raise AS4Error('EBMS:0009', 'Missing Content-Type header', http_status=400)

    parts, start = parse_multipart_related(body, content_type)

    root_index = 0
    if start:
        root_index = next((i for i, (content_id, _) in enumerate(parts) if content_id == start.strip('<>')), 0)

    try:
        envelope = etree.fromstring(parts[root_index][1], PARSER)
    except etree.XMLSyntaxError as e:
        raise AS4Error('EBMS:0009', f'Invalid SOAP envelope: {e}', http_status=400)

    if envelope.tag != f'{{{ENV_NS}}}Envelope':
        raise AS4Error('EBMS:0009', 'Not a SOAP 1.2 envelope', http_status=400)

    attachments = {'cid:' + content_id: content
                   for i, (content_id, content) in enumerate(parts) if content_id and i != root_index}
    return envelope, attachments


def parse_multipart_related(body, content_type):
    """Parse a MIME multipart body without touching the binary content.
    Returns a list of (content id, decoded content) and the start parameter."""
    message = email.message.Message()
    message['Content-Type'] = content_type
    if message.get_content_type() != 'multipart/related':
        raise AS4Error('EBMS:0009', f'Expected multipart/related, got {message.get_content_type()}', http_status=400)

    boundary = message.get_param('boundary')
    if not boundary:
        raise AS4Error('EBMS:0009', 'Missing MIME boundary', http_status=400)

    delimiter = b'--' + boundary.encode('ascii')
    data = b'\r\n' + body
    separator = b'\r\n' + delimiter
    if separator not in data:
        # be lenient with LF line endings
        separator = b'\n' + delimiter

    chunks = data.split(separator)
    parts = []
    for chunk in chunks[1:]:
        if chunk.startswith(b'--'):
            break  # closing delimiter

        # rest of the delimiter line (transport padding)
        line_end = chunk.find(b'\n')
        if line_end < 0:
            continue
        chunk = chunk[line_end + 1:]

        if chunk.startswith(b'\r\n') or chunk.startswith(b'\n'):
            header_bytes, content = b'', chunk[chunk.find(b'\n') + 1:]
        else:
            header_end = chunk.find(b'\r\n\r\n')
            if header_end >= 0:
                header_bytes, content = chunk[:header_end], chunk[header_end + 4:]
            else:
                header_end = chunk.find(b'\n\n')
                if header_end < 0:
                    raise AS4Error('EBMS:0009', 'Invalid MIME part', http_status=400)
                header_bytes, content = chunk[:header_end], chunk[header_end + 2:]

        part_headers = email.parser.HeaderParser().parsestr(header_bytes.decode('latin-1'))
        encoding = (part_headers.get('Content-Transfer-Encoding') or '').strip().lower()
        if encoding == 'base64':
            content = base64.b64decode(content)
        elif encoding == 'quoted-printable':
            content = quopri.decodestring(content)

        content_id = (part_headers.get('Content-ID') or '').strip().strip('<>')
        parts.append((content_id, content))

    if not parts:
        raise AS4Error('EBMS:0009', 'No MIME parts found', http_status=400)

    return parts, message.get_param('start')


def find_user_message(envelope):
    messaging = envelope.find(f'{{{ENV_NS}}}Header/{{{EB_NS}}}Messaging')
    if messaging is None:
        raise AS4Error('EBMS:0009', 'Missing eb:Messaging header')

    user_messages = messaging.findall(f'{{{EB_NS}}}UserMessage')
    if len(user_messages) != 1:
        raise AS4Error('EBMS:0009', 'Expected exactly one eb:UserMessage (Peppol only supports one-way push)')

    user_message = user_messages[0]
    message_id = user_message.findtext(f'{{{EB_NS}}}MessageInfo/{{{EB_NS}}}MessageId')
    if not message_id:
        raise AS4Error('EBMS:0009', 'Missing eb:MessageId')

    return user_message, message_id.strip()


### VERIFICATION AND DECRYPTION ###

def verify_and_decrypt(envelope, user_message, attachments, our_cert, keyfile, keyfile_password,
                       validate_sender_certificate, max_payload_size, received_timestamp):
    """Returns the ``ReceivedAS4Message`` (None for an ebMS test message) and the signature references."""
    eb = f'{{{EB_NS}}}'
    header = envelope.find(f'{{{ENV_NS}}}Header')
    messaging = header.find(f'{eb}Messaging')
    soap_body = envelope.find(f'{{{ENV_NS}}}Body')

    signature = None
    security = None
    for candidate in header.findall(f'{{{WSSE_NS}}}Security'):
        signature = candidate.find(f'{{{DS_NS}}}Signature')
        if signature is not None:
            security = candidate
            break
    if signature is None:
        raise AS4Error('EBMS:0103', 'Message is not signed')

    sender_cert_der = get_signing_certificate(envelope, signature)
    sender_cert = asn1crypto.pem.armor('CERTIFICATE', sender_cert_der)

    try:
        validate_sender_certificate(sender_cert)
    except Exception as e:
        raise AS4Error('EBMS:0101', f'Sender certificate is not valid: {e}')

    sender_common_name = get_common_name_from_certificate(sender_cert)
    from_party_id = get_party_id(user_message, 'From')
    if from_party_id != sender_common_name:
        raise AS4Error('EBMS:0101', f'From PartyId {from_party_id} does not match the signing certificate {sender_common_name}')

    to_party_id = get_party_id(user_message, 'To')
    our_common_name = get_common_name_from_certificate(our_cert)
    if to_party_id != our_common_name:
        raise AS4Error('EBMS:0003', f'Message is addressed to {to_party_id}, not to this Access Point {our_common_name}')

    signed_info = signature.find(f'{{{DS_NS}}}SignedInfo')
    references = signed_info.findall(f'{{{DS_NS}}}Reference') if signed_info is not None else []
    if not references:
        raise AS4Error('EBMS:0101', 'Signature has no references')

    verify_signature_value(signature, signed_info, sender_cert_der)

    # The XML references are verified before decrypting anything
    signed_elements = []
    attachment_references = {}
    for reference in references:
        uri = reference.get('URI') or ''
        if uri.startswith('#'):
            element = find_element_by_id(envelope, uri[1:])
            verify_reference_digest(reference, canonicalize_for_reference(reference, element))
            signed_elements.append(element)
        elif uri.startswith('cid:'):
            attachment_references[normalize_cid(uri)] = reference
        else:
            raise AS4Error('EBMS:0101', f'Unsupported signature reference {uri!r}')

    if not any(e is messaging for e in signed_elements):
        raise AS4Error('EBMS:0101', 'eb:Messaging is not covered by the signature')
    if not any(e is soap_body for e in signed_elements):
        raise AS4Error('EBMS:0101', 'SOAP Body is not covered by the signature')

    service_element = user_message.find(f'{eb}CollaborationInfo/{eb}Service')
    service = (service_element.text or '').strip() if service_element is not None else ''
    action = (user_message.findtext(f'{eb}CollaborationInfo/{eb}Action') or '').strip()

    # A test message is not delivered, so its payloads (if any) are neither decrypted nor checked
    if service == TEST_SERVICE and action == TEST_ACTION:
        return None, references

    part_infos = user_message.findall(f'{eb}PayloadInfo/{eb}PartInfo')
    if len(part_infos) != 1:
        raise AS4Error('EBMS:0004', f'Expected exactly one payload, got {len(part_infos)}')
    part_info = part_infos[0]
    href = normalize_cid(part_info.get('href') or '')

    attachments = {normalize_cid(cid): content for cid, content in attachments.items()}
    if href not in attachments:
        raise AS4Error('EBMS:0009', f'Payload {href} not found in the MIME message')
    if href not in attachment_references:
        raise AS4Error('EBMS:0101', f'Payload {href} is not covered by the signature')

    decrypted = decrypt_attachment(security, href, attachments[href], keyfile, keyfile_password)

    reference = attachment_references[href]
    transforms = [t.get('Algorithm') for t in reference.findall(f'{{{DS_NS}}}Transforms/{{{DS_NS}}}Transform')]
    if transforms != [WSS_ATTACHMENT_SIGNATURE_TRANSFORM]:
        raise AS4Error('EBMS:0101', f'Unsupported attachment signature transforms {transforms}')
    verify_reference_digest(reference, decrypted)

    properties = {p.get('name'): (p.text or '').strip() for p in part_info.findall(f'{eb}PartProperties/{eb}Property')}
    compression_type = properties.get('CompressionType')
    if compression_type == 'application/gzip':
        payload = gunzip(decrypted, max_payload_size)
    elif compression_type is None:
        payload = decrypted
    else:
        raise AS4Error('EBMS:0303', f'Unsupported CompressionType {compression_type}')

    message_properties = {p.get('name'): (p.text or '').strip() for p in user_message.findall(f'{eb}MessageProperties/{eb}Property')}
    original_sender = message_properties.get('originalSender')
    final_recipient = message_properties.get('finalRecipient')
    if not original_sender or not final_recipient:
        raise AS4Error('EBMS:0009', 'Missing originalSender or finalRecipient message property')

    try:
        sbdh = etree.fromstring(payload, PARSER)
    except etree.XMLSyntaxError as e:
        raise AS4Error('EBMS:0004', f'Payload is not a valid XML document: {e}')

    instance_identifier, document_type, process_type, country_c1 = check_sbdh(sbdh, original_sender, final_recipient, action, service)

    received = ReceivedAS4Message(
        message_id=user_message.findtext(f'{eb}MessageInfo/{eb}MessageId').strip(),
        timestamp=(user_message.findtext(f'{eb}MessageInfo/{eb}Timestamp') or '').strip(),
        received_timestamp=received_timestamp,
        conversation_id=(user_message.findtext(f'{eb}CollaborationInfo/{eb}ConversationId') or '').strip(),
        from_party_id=from_party_id,
        to_party_id=to_party_id,
        service=service,
        service_type=service_element.get('type') if service_element is not None else None,
        action=action,
        original_sender=original_sender,
        final_recipient=final_recipient,
        sender_certificate=sender_cert,
        sender_common_name=sender_common_name,
        payload=payload,
        sbdh=sbdh,
        instance_identifier=instance_identifier,
        document_type=document_type,
        process_type=process_type,
        country_c1=country_c1,
    )
    return received, references


def get_party_id(user_message, direction):
    party_id = user_message.find(f'{{{EB_NS}}}PartyInfo/{{{EB_NS}}}{direction}/{{{EB_NS}}}PartyId')
    if party_id is None or not (party_id.text or '').strip():
        raise AS4Error('EBMS:0009', f'Missing {direction} PartyId')
    if party_id.get('type') != PEPPOL_AP_PARTY_TYPE:
        raise AS4Error('EBMS:0003', f'{direction} PartyId type must be {PEPPOL_AP_PARTY_TYPE}')
    return party_id.text.strip()


def get_signing_certificate(envelope, signature):
    """The Peppol AS4 profile mandates a BinarySecurityToken reference for the signing key."""
    reference = signature.find(f'{{{DS_NS}}}KeyInfo/{{{WSSE_NS}}}SecurityTokenReference/{{{WSSE_NS}}}Reference')
    if reference is None or not (reference.get('URI') or '').startswith('#'):
        raise AS4Error('EBMS:0101', 'Signature must reference a BinarySecurityToken')

    token = find_element_by_id(envelope, reference.get('URI')[1:])
    if token.tag != f'{{{WSSE_NS}}}BinarySecurityToken':
        raise AS4Error('EBMS:0101', 'Signature key reference is not a BinarySecurityToken')

    try:
        return base64.b64decode(''.join((token.text or '').split()), validate=True)
    except ValueError:
        raise AS4Error('EBMS:0101', 'Invalid BinarySecurityToken')


def find_element_by_id(envelope, element_id):
    """Find the single element with the wsu:Id (or Id). Ids must be unique, which also
    protects against signature wrapping attacks."""
    matches = [e for e in envelope.iter()
               if isinstance(e.tag, str) and (e.get(f'{{{WSU_NS}}}Id') == element_id or e.get('Id') == element_id)]
    if len(matches) != 1:
        raise AS4Error('EBMS:0101', f'Expected exactly one element with id {element_id!r}, found {len(matches)}')
    return matches[0]


def normalize_cid(uri):
    return 'cid:' + urllib.parse.unquote(uri[4:]) if uri.startswith('cid:') else uri


def canonicalize(element, method, inclusive_ns_prefixes=None):
    if method == XML_CANONICAL_C14N:
        return etree.tostring(element, method='c14n', exclusive=True, with_comments=False,
                              inclusive_ns_prefixes=inclusive_ns_prefixes or None)
    if method == XML_INCLUSIVE_C14N:
        return etree.tostring(element, method='c14n', exclusive=False, with_comments=False)
    raise AS4Error('EBMS:0101', f'Unsupported canonicalization {method!r}')


def get_inclusive_prefixes(element):
    inclusive = element.find('{http://www.w3.org/2001/10/xml-exc-c14n#}InclusiveNamespaces')
    if inclusive is None:
        return None
    return (inclusive.get('PrefixList') or '').split()


def canonicalize_for_reference(reference, element):
    transforms = reference.findall(f'{{{DS_NS}}}Transforms/{{{DS_NS}}}Transform')
    if len(transforms) != 1:
        raise AS4Error('EBMS:0101', 'Expected exactly one transform for an XML reference')
    transform = transforms[0]
    return canonicalize(element, transform.get('Algorithm'), get_inclusive_prefixes(transform))


def verify_reference_digest(reference, data):
    algorithm = reference.find(f'{{{DS_NS}}}DigestMethod')
    digest = DIGEST_ALGORITHMS.get(algorithm.get('Algorithm') if algorithm is not None else None)
    if digest is None:
        raise AS4Error('EBMS:0101', 'Unsupported digest algorithm')

    expected = base64.b64decode(''.join((reference.findtext(f'{{{DS_NS}}}DigestValue') or '').split()))
    if digest(data).digest() != expected:
        raise AS4Error('EBMS:0101', f'Digest mismatch for {reference.get("URI")}')


def verify_signature_value(signature, signed_info, cert_der):
    method = signed_info.find(f'{{{DS_NS}}}CanonicalizationMethod')
    if method is None:
        raise AS4Error('EBMS:0101', 'Missing CanonicalizationMethod')
    signed_info_c14n = canonicalize(signed_info, method.get('Algorithm'), get_inclusive_prefixes(method))

    signature_method = signed_info.find(f'{{{DS_NS}}}SignatureMethod')
    hash_algorithm = SIGNATURE_ALGORITHMS.get(signature_method.get('Algorithm') if signature_method is not None else None)
    if hash_algorithm is None:
        raise AS4Error('EBMS:0101', 'Unsupported signature algorithm')

    signature_value = base64.b64decode(''.join((signature.findtext(f'{{{DS_NS}}}SignatureValue') or '').split()))
    try:
        cert = x509.load_der_x509_certificate(cert_der)
        cert.public_key().verify(signature_value, signed_info_c14n, padding.PKCS1v15(), hash_algorithm())
    except (InvalidSignature, ValueError, TypeError) as e:
        raise AS4Error('EBMS:0101', f'Invalid signature{": " + str(e) if str(e) else ""}')


def decrypt_attachment(security, href, ciphertext, keyfile, keyfile_password):
    xenc = f'{{{ENC_NS}}}'

    encrypted_data = None
    for candidate in security.iter(f'{xenc}EncryptedData'):
        reference = candidate.find(f'{xenc}CipherData/{xenc}CipherReference')
        if reference is not None and normalize_cid(reference.get('URI') or '') == href:
            encrypted_data = candidate
            break
    if encrypted_data is None:
        raise AS4Error('EBMS:0103', f'Payload {href} is not encrypted')

    data_id = encrypted_data.get('Id')
    encrypted_key = None
    for candidate in security.iter(f'{xenc}EncryptedKey'):
        data_references = [r.get('URI') for r in candidate.findall(f'{xenc}ReferenceList/{xenc}DataReference')]
        if data_id and '#' + data_id in data_references:
            encrypted_key = candidate
            break
    if encrypted_key is None:
        raise AS4Error('EBMS:0102', 'No EncryptedKey found for the payload')

    session_key = decrypt_session_key(encrypted_key, keyfile, keyfile_password)

    method = encrypted_data.find(f'{xenc}EncryptionMethod')
    algorithm = method.get('Algorithm') if method is not None else None
    if algorithm not in AES_GCM_ALGORITHMS:
        raise AS4Error('EBMS:0102', f'Unsupported data encryption algorithm {algorithm!r}')

    try:
        return AESGCM(session_key).decrypt(ciphertext[:AES_GCM_IV_LENGTH], ciphertext[AES_GCM_IV_LENGTH:], None)
    except (InvalidTag, ValueError):
        raise AS4Error('EBMS:0102', 'Payload decryption failed')


def decrypt_session_key(encrypted_key, keyfile, keyfile_password):
    method = encrypted_key.find(f'{{{ENC_NS}}}EncryptionMethod')
    algorithm = method.get('Algorithm') if method is not None else None
    if algorithm not in (KEY_TRANSPORT_RSA_OAEP, KEY_TRANSPORT_RSA_OAEP_MGF1P):
        raise AS4Error('EBMS:0102', f'Unsupported key transport algorithm {algorithm!r}')

    digest_method = method.find(f'{{{DS_NS}}}DigestMethod')
    digest = OAEP_DIGESTS.get(digest_method.get('Algorithm') if digest_method is not None else 'http://www.w3.org/2000/09/xmldsig#sha1')
    mgf = hashes.SHA1
    if algorithm == KEY_TRANSPORT_RSA_OAEP:
        mgf_method = method.find(f'{{{ENC11_NS}}}MGF')
        mgf = OAEP_MGFS.get(mgf_method.get('Algorithm') if mgf_method is not None else 'http://www.w3.org/2009/xmlenc11#mgf1sha1')
    if digest is None or mgf is None:
        raise AS4Error('EBMS:0102', 'Unsupported RSA-OAEP parameters')

    with open(keyfile, 'rb') as f:
        private_key = serialization.load_pem_private_key(f.read(), keyfile_password.encode() if keyfile_password else None)

    cipher_value = base64.b64decode(''.join((encrypted_key.findtext(f'{{{ENC_NS}}}CipherData/{{{ENC_NS}}}CipherValue') or '').split()))
    try:
        return private_key.decrypt(cipher_value, padding.OAEP(mgf=padding.MGF1(mgf()), algorithm=digest(), label=None))
    except ValueError:
        raise AS4Error('EBMS:0102', 'Session key decryption failed')


def gunzip(data, max_size):
    decompressor = zlib.decompressobj(wbits=16 + zlib.MAX_WBITS)
    try:
        output = decompressor.decompress(data, max_size + 1)
    except zlib.error as e:
        raise AS4Error('EBMS:0303', f'Payload decompression failed: {e}')
    if len(output) > max_size:
        raise AS4Error('EBMS:0303', f'Decompressed payload is larger than {max_size} bytes')
    if not decompressor.eof:
        raise AS4Error('EBMS:0303', 'Payload is truncated')
    return output


def check_sbdh(sbdh, original_sender, final_recipient, action, service):
    """Check that the SBDH matches the AS4 headers. Returns instance identifier, document type, process type and
    COUNTRY_C1 (None if missing)."""
    s = f'{{{SBDH_NS}}}'
    if sbdh.tag != f'{s}StandardBusinessDocument':
        raise AS4Error('EBMS:0004', 'Payload is not a Standard Business Document')

    header = sbdh.find(f'{s}StandardBusinessDocumentHeader')
    if header is None:
        raise AS4Error('EBMS:0004', 'Missing StandardBusinessDocumentHeader')

    sender = (header.findtext(f'{s}Sender/{s}Identifier') or '').strip()
    receiver = (header.findtext(f'{s}Receiver/{s}Identifier') or '').strip()
    instance_identifier = (header.findtext(f'{s}DocumentIdentification/{s}InstanceIdentifier') or '').strip()

    scopes = {}
    for scope in header.findall(f'{s}BusinessScope/{s}Scope'):
        scopes.setdefault((scope.findtext(f'{s}Type') or '').strip(), scope)

    def scope_value(scope_type):
        scope = scopes.get(scope_type)
        if scope is None:
            raise AS4Error('EBMS:0004', f'SBDH is missing the {scope_type} scope')
        return (scope.findtext(f'{s}InstanceIdentifier') or '').strip(), (scope.findtext(f'{s}Identifier') or '').strip()

    document_type, document_type_scheme = scope_value('DOCUMENTID')
    process_type, _ = scope_value('PROCESSID')

    if not instance_identifier:
        raise AS4Error('EBMS:0004', 'SBDH is missing the InstanceIdentifier')

    # Participant identifiers are case insensitive (Peppol Policy for use of identifiers)
    if sender.casefold() != original_sender.casefold():
        raise AS4Error('EBMS:0003', f'SBDH sender {sender} does not match originalSender {original_sender}')
    if receiver.casefold() != final_recipient.casefold():
        raise AS4Error('EBMS:0003', f'SBDH receiver {receiver} does not match finalRecipient {final_recipient}')

    expected_action = (document_type_scheme or DOCUMENT_TYPE_SCHEME) + '::' + document_type
    if action != expected_action:
        raise AS4Error('EBMS:0003', f'AS4 Action {action} does not match the SBDH document type {expected_action}')
    if service != process_type:
        raise AS4Error('EBMS:0003', f'AS4 Service {service} does not match the SBDH process {process_type}')

    # Not checked: a missing COUNTRY_C1 is a content problem, and an erroneous MLS must not be rejected on the
    # AS4 layer (SPOG on MLS 6.3.3)
    country_c1_scope = scopes.get('COUNTRY_C1')
    country_c1 = (country_c1_scope.findtext(f'{s}InstanceIdentifier') or '').strip() if country_c1_scope is not None else ''

    return instance_identifier, document_type, process_type, country_c1 or None


### RESPONSES ###

def utc_timestamp():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def make_signal_envelope(signal_content, ref_to_message_id, cert, keyfile, keyfile_password):
    E, ns = get_element_maker({**AS4_NAMESPACES, 'ebbp': EBBP_NS, 'ds': DS_NS})

    message_info = E(ns('ns2', 'MessageInfo'),
                     E(ns('ns2', 'Timestamp'), utc_timestamp()),
                     E(ns('ns2', 'MessageId'), generate_as4_message_id()))
    if ref_to_message_id:
        message_info.append(E(ns('ns2', 'RefToMessageId'), ref_to_message_id))

    messaging = E(ns('ns2', 'Messaging'),
                  E(ns('ns2', 'SignalMessage'), message_info, *signal_content(E, ns)),
                  {ns('env', 'mustUnderstand'): 'true', ns('wsu', 'Id'): 'messaging'})
    body = E(ns('env', 'Body'), {ns('wsu', 'Id'): 'body'})
    envelope = E(ns('env', 'Envelope'),
                 E(ns('env', 'Header'),
                   messaging,
                   E(ns('wsse', 'Security'), {ns('env', 'mustUnderstand'): 'true'})),
                 body)

    sign_as4_envelope_and_body(envelope, None, None, body, messaging, cert, keyfile, keyfile_password)
    return etree.tostring(envelope, xml_declaration=True, encoding='UTF-8')


def make_receipt_response(references, ref_to_message_id, cert, keyfile, keyfile_password, message=None, duplicate=False):
    def receipt(E, ns):
        return [E(ns('ns2', 'Receipt'),
                  E(ns('ebbp', 'NonRepudiationInformation'),
                    *[E(ns('ebbp', 'MessagePartNRInformation'), copy.deepcopy(r)) for r in references]))]

    body = make_signal_envelope(receipt, ref_to_message_id, cert, keyfile, keyfile_password)
    return AS4Response(200, {'Content-Type': SOAP_CONTENT_TYPE}, body, message=message, duplicate=duplicate)


def make_error_response(error, ref_to_message_id, cert, keyfile, keyfile_password, message=None):
    def error_signal(E, ns):
        attributes = {
            'category': error.category,
            'errorCode': error.error_code,
            'origin': error.origin,
            'severity': 'failure',
            'shortDescription': error.short_description,
        }
        if ref_to_message_id:
            attributes['refToMessageInError'] = ref_to_message_id
        return [E(ns('ns2', 'Error'),
                  E(ns('ns2', 'Description'), error.description, {'{http://www.w3.org/XML/1998/namespace}lang': 'en'}),
                  E(ns('ns2', 'ErrorDetail'), error.error_detail),
                  attributes)]

    body = make_signal_envelope(error_signal, ref_to_message_id, cert, keyfile, keyfile_password)
    return AS4Response(error.http_status, {'Content-Type': SOAP_CONTENT_TYPE}, body, message=message, error=error)
