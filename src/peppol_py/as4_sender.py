import logging

import requests
from email.mime.multipart import MIMEMultipart
from email.mime.application import MIMEApplication
import email.encoders
from lxml import etree

from .exception import make_sendpeppol_error
from .wsse import encrypt_as4_document
from .wsse import sign_as4_envelope_and_body
from .wsse import insert_encryption_info_in_as4_envelope
from .as4 import generate_as4_envelope

logger = logging.getLogger(__name__)

# phase4 answers a UserMessage whose MessageId it has already received with this error instead of a
# receipt. It is phase4's own code, not an ebMS 3.0 one (eDelivery AS4 requires duplicate detection
# but does not say how to answer a duplicate). phase4 does this by default
# (phase4.incoming.duplicate.returnerror=true) for MessageIds seen within the last 10 minutes
# (phase4.incoming.duplicatedisposal.minutes). It means the receiver already has the message, so it is
# treated as delivered. Note send_peppol_document creates a new MessageId on every call, so this only
# happens when the same prepared body is posted again.
PHASE4_DUPLICATE_ERROR_CODE = 'EBMS:4001'

def get_headers_and_body_for_posting_as4_document(document_content, document_xml, utc_timestamp, document_type, process_type, sender_id, receiver_id, to_party_id, xmlsec_path, keyfile, keyfile_password, sender_cert, receiver_cert, service_provider_id, message_id=None):
    message, gzip, attachment_id = make_as4_message_to_post(utc_timestamp, document_type, process_type, sender_id, receiver_id, to_party_id, document_content, xmlsec_path, keyfile, keyfile_password, sender_cert, receiver_cert, service_provider_id, message_id=message_id)

    related = MIMEMultipart('related', type='application/soap+xml')

    mt = MIMEApplication(message, 'soap+xml', email.encoders.encode_7or8bit)
    mt.add_header("Content-ID", "<root.message@cxf.apache.org>")
    related.attach(mt)

    mt = MIMEApplication(gzip, 'octet-stream')
    mt.add_header("Content-ID", f'<{attachment_id[4:]}>')
    related.attach(mt)

    # phase4 needs CRLF, oxalis is fine...
    body = bytes(related).replace(b'\n', b'\r\n')
    headers = dict(related.items())

    return body, headers

def post_edelivery_as4_document(endpoint_url, body, headers, timeout, user_agent):
    """POST the AS4 message. Returns True if the receiver reported it as a duplicate of a message
    it already received, False for a normal receipt. Raises SendPeppolError otherwise."""
    try:
        r = requests.post(endpoint_url, data=body, headers={"User-Agent": user_agent, **headers}, timeout=timeout)
    except requests.exceptions.RequestException as e:
        raise make_sendpeppol_error(str(e), 'server-error', temporary=True, url=endpoint_url)

    try:
        response_xml = etree.fromstring(r.content)
    except (etree.XMLSyntaxError, ValueError) as e:
        if r.status_code >= 400:
            raise make_sendpeppol_error(
                "Endpoint error",
                'server-error',
                temporary=True,
                url=endpoint_url,
                endpoint={
                    'status_code': r.status_code,
                    'error_xml': None,
                    'error_msg': r.content,
                }
            )
        raise make_sendpeppol_error(str(e), 'server-error', temporary=True, url=endpoint_url)

    if r.status_code == 200 and response_xml.find('.//{*}Header//{*}Receipt') is not None:
        return False

    error_node = response_xml.find('.//{*}Error')
    if error_node is not None and error_node.get('errorCode') == PHASE4_DUPLICATE_ERROR_CODE:
        logger.warning('%s reports the AS4 message as a duplicate, treating it as delivered', endpoint_url)
        return True

    error_msg = None
    if error_node is not None:
        error_msg = error_node.findtext('{*}ErrorDetail')

    exc_text = "Endpoint error"
    if error_msg:
        exc_text += ': ' + error_msg

    e = make_sendpeppol_error(
        exc_text, 'server-error', temporary=True, url=endpoint_url,
        endpoint={
            'status_code': r.status_code,
            'error_xml': etree.tostring(error_node if error_node is not None else response_xml, pretty_print=True).decode(),
            'error_msg': error_msg,
        })

    raise e

def make_as4_message_to_post(utc_timestamp, document_type, process_type, sender_id, receiver_id, to_party_id, document_content, xmlsec_path, keyfile, password, sender_cert, receiver_cert, service_provider_id, message_id=None):

    cipher_value, encrypted_gzipped_content, document_hash = encrypt_as4_document(document_content, receiver_cert, xmlsec_path)

    attachment_id, envelope, messaging, body = generate_as4_envelope(utc_timestamp, document_type, process_type, sender_id, receiver_id, to_party_id, service_provider_id, message_id=message_id)

    sign_as4_envelope_and_body(envelope, attachment_id, document_hash, body, messaging, sender_cert, keyfile, password)

    insert_encryption_info_in_as4_envelope(envelope, receiver_cert, cipher_value, attachment_id)

    message = etree.tostring(envelope)

    #print("AS4 message:", etree.tostring(envelope, pretty_print=True).decode('utf-8'))

    return message, encrypted_gzipped_content, attachment_id
