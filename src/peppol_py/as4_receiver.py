import base64
import copy
import datetime
import email
import gzip
import hashlib
import socket
import uuid
from typing import Tuple

import xmlsec
from certvalidator import ValidationError
from lxml import etree

from .as4 import NAMESPACES
from .constants import XML_NS
from .exception import InvalidAS4MessageError
from .pki import validate_certificate, get_common_name_country_from_der_certificate, \
    get_common_name_country_from_certfile
from .wsse import decrypt_as4_document, generate_xml_hash, canonical_as4_xml, sign_as4_envelope_and_body
from .xmlhelpers import get_element_maker

E, ns = get_element_maker(NAMESPACES)


def _get_soap_and_attachments(headers: dict, body: bytes) -> Tuple[bytes, dict]:
    """
    https://ec.europa.eu/digital-building-blocks/sites/spaces/DIGITAL/pages/467117656/eDelivery+AS4+-+1.14
    "Section 5.1.1 of the ebMS3 Core Specification [EBMS3] requires implementations to process both non-multipart
    (simple SOAP) messages and multipart (SOAP-with-attachments) messages, and this is a requirement for the AS4
    ebHandler Conformance Profile. AS4 messages based on this eDelivery AS4 profile MUST NOT include any payload
    content in the SOAP body. Due to the mandatory use of the AS4 compression feature in this profile (see section
    2.2.3.3), XML payloads MAY be converted to binary data, which is carried in separate MIME parts and not in the
    SOAP Body.  Conformant eDelivery AS4 messages therefore always have an empty SOAP Body."
    """
    if "content-type" not in headers:
        raise InvalidAS4MessageError("Content-Type header missing", "EBMS:0007")
    content_type = headers["content-type"]
    if content_type.startswith("multipart/related"):
        content_type_components = {
            part.split("=")[0].strip(): part.split("=", 1)[1].strip().strip('"')
            for part in content_type.split(";")
            if "=" in part
        }
        if content_type_components.get("type") != "application/soap+xml":
            raise InvalidAS4MessageError("Invalid content subtype, expected application/soap+xml", "EBMS:0007")
        if not "boundary" in content_type_components:
            raise InvalidAS4MessageError("No boundary in content-type", "EBMS:0007")

        # Use Python's MIME parser, even if this is not email, still better than rolling our own
        parsed_mime = email.message_from_bytes(
            f"Content-Type: {content_type}\r\n\r\n".encode("utf-8") + body
        )
        attachments = {}
        soap_xml = None
        for part in parsed_mime.walk():
            if part.get_content_type() == "application/soap+xml":
                soap_xml = part.get_payload(decode=True)
            else:
                headers = dict(part._headers)
                if "Content-ID" in headers:
                    attachments[headers["Content-ID"].lstrip("<").rstrip(">")] = part.get_payload(decode=True)
        if not soap_xml:
            raise InvalidAS4MessageError("soap+xml not found in body", "EBMS:0007")
        return soap_xml, attachments
    elif content_type == "application/soap+xml":
        return body, {}
    else:
        raise InvalidAS4MessageError("Content-Type not understood", "EBMS:0007")


def _parse_messaging_header(messaging) -> dict:
    result = {}
    message_info = messaging.xpath("eb:UserMessage/eb:MessageInfo", namespaces=NAMESPACES)[0]
    result['timestamp'] = message_info.xpath("eb:Timestamp", namespaces=NAMESPACES)[0].text
    result['message_id'] = message_info.xpath("eb:MessageId", namespaces=NAMESPACES)[0].text

    """
    https://ec.europa.eu/digital-building-blocks/sites/spaces/DIGITAL/pages/467117656/eDelivery+AS4+-+1.14
    "This profile REQUIRES an MSH to not include more than one eb:PartyId element in the
    eb:UserMessage/eb:PartyInfo/eb:From and eb:UserMessage/eb:PartyInfo/eb:To elements."
    """
    party_info = messaging.xpath("eb:UserMessage/eb:PartyInfo", namespaces=NAMESPACES)[0]
    party_from = party_info.xpath("eb:From", namespaces=NAMESPACES)[0]
    party_to = party_info.xpath("eb:To", namespaces=NAMESPACES)[0]
    result['sender_id'] = party_from.xpath("eb:PartyId", namespaces=NAMESPACES)[0].text
    result['receiver_id'] = party_to.xpath("eb:PartyId", namespaces=NAMESPACES)[0].text

    # Values fixed in https://docs.peppol.eu/edelivery/as4/specification/#_party_identification
    assert party_from.xpath("eb:PartyId", namespaces=NAMESPACES)[0].attrib["type"] == "urn:fdc:peppol.eu:2017:identifiers:ap", "Invalid PartyID type"
    assert party_to.xpath("eb:PartyId", namespaces=NAMESPACES)[0].attrib["type"] == "urn:fdc:peppol.eu:2017:identifiers:ap", "Invalid PartyID type"
    assert party_from.xpath("eb:Role", namespaces=NAMESPACES)[0].text == "http://docs.oasis-open.org/ebxml-msg/ebms/v3.0/ns/core/200704/initiator", "Invalid initiator role"
    assert party_to.xpath("eb:Role", namespaces=NAMESPACES)[0].text == "http://docs.oasis-open.org/ebxml-msg/ebms/v3.0/ns/core/200704/responder", "Invalid responder role"

    # Values fixed in https://docs.peppol.eu/edelivery/as4/specification/#_p_mode_parameters
    collab_info = messaging.xpath("eb:UserMessage/eb:CollaborationInfo", namespaces=NAMESPACES)[0]
    assert collab_info.xpath("eb:AgreementRef", namespaces=NAMESPACES)[0].text == "urn:fdc:peppol.eu:2017:agreements:tia:ap_provider", "Invalid service type"

    result['process_type'] = collab_info.xpath("eb:Service", namespaces=NAMESPACES)[0].text
    result['process_type_scheme'] = collab_info.xpath("eb:Service", namespaces=NAMESPACES)[0].attrib["type"]
    result['document_type'] = collab_info.xpath("eb:Action", namespaces=NAMESPACES)[0].text.removeprefix("busdox-docid-qns::")
    result['conversation_id'] = collab_info.xpath("eb:ConversationId", namespaces=NAMESPACES)[0].text
    result['transport_profile'] = 'peppol-transport-as4-v2_0'  # Hardcoded, for statistics

    """
    https://ec.europa.eu/digital-building-blocks/sites/spaces/DIGITAL/pages/467117656/eDelivery+AS4+-+1.14
    "A property named originalSender MUST be added to the message that identifies the original sender (C1) party.
    A property named finalRecipient MUST be added to the message that identifies the final recipient (C4) Party
    As with the eb:From/eb:PartyId and eb:To/eb:PartyId headers, the type attribute MAY be used with these two
    properties to categorize party identifier types."
    """
    props = {
        p.attrib["name"]: p
        for p in messaging.xpath("eb:UserMessage/eb:MessageProperties/eb:Property", namespaces=NAMESPACES)
    }
    assert "originalSender" in props, "originalSender not set"
    assert "finalRecipient" in props, "finalRecipient not set"
    result['original_sender'] = props['originalSender'].text
    result['original_sender_type'] = props['originalSender'].attrib["type"]
    result['final_recipient'] = props['finalRecipient'].text
    result['final_recipient_type'] = props['finalRecipient'].attrib["type"]

    result['parts'] = []
    for part in messaging.xpath("eb:UserMessage/eb:PayloadInfo/eb:PartInfo", namespaces=NAMESPACES):
        """
        https://ec.europa.eu/digital-building-blocks/sites/spaces/DIGITAL/pages/467117656/eDelivery+AS4+-+1.14
        " The PartInfo element in the message header that relates to a compressed payload part MUST have an eb:Property
        element with its name attribute set to the value CompressionType. The content type of a compressed payload part
        MUST be application/gzip."
        
        "An eb:PartInfo/eb:PartProperties/eb:Property/@name attribute with value MimeType is REQUIRED to identify the
        MIME type of the payload before compression was applied."
        
        "For XML payloads, an eb:PartInfo/eb:PartProperties/eb:Property/@name attribute with value CharacterSet is
        RECOMMENDED to identify the character set of the payload before compression was applied. The value of this property
        MUST conform to the values defined in section 4.3.3 of [XML10]."
        """
        props = {
            p.attrib["name"]: p.text
            for p in part.xpath("eb:PartProperties/eb:Property", namespaces=NAMESPACES)
        }
        encoding = props.get('Encoding', 'UTF-8')
        if props["MimeType"] != "application/xml":
            raise InvalidAS4MessageError("Non-XML parts currently not supported", "EBMS:0010")
        if props["CompressionType"] != "application/gzip":
            raise InvalidAS4MessageError("Non-gzip compression currently not supported", "EBMS:0010")
        if not part.attrib["href"].startswith("cid:"):
            raise InvalidAS4MessageError("Part location must be a Content-ID", "EBMS:0010")
        result['parts'].append({
            "href": part.attrib["href"],
            "mime_type": props["MimeType"],
            "compression_type": props["CompressionType"],
            "encoding": encoding,
        })

    return result


def _find_signing_cert(security):
    signature = security.findall(ns("ds", "Signature"))[0]
    key_info = signature.find(ns("ds", "KeyInfo"))
    token_reference = key_info.find(ns("wsse", "SecurityTokenReference"))
    reference = token_reference.find(ns("wsse", "Reference"))
    if reference is None:
        raise InvalidAS4MessageError("Unsupported KeyInfo style", "EBMS:0101")
    assert reference.attrib["ValueType"] == "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-x509-token-profile-1.0#X509v3", "Unsupported token type"
    key_uri = reference.attrib["URI"].removeprefix("#")
    tokens = security.xpath("wsse:BinarySecurityToken[@wsu:Id=$i]", namespaces=NAMESPACES, i=key_uri)
    if len(tokens) != 1:
        raise InvalidAS4MessageError("Signing certificate not found", "EBMS:0101")

    return base64.b64decode("".join(tokens[0].text.split()))


def _verify_digests(security, attachments, decrypted_attachments, messaging, body):
    signature = security.findall(ns("ds", "Signature"))[0]
    signed_info = signature.find(ns("ds", "SignedInfo"))

    expected_contents = {}

    body_id = body.get(ns("wsu", "Id"))
    expected_contents["#" + body_id] = body

    messaging_id = messaging.get(ns("wsu", "Id"))
    expected_contents["#" + messaging_id] = messaging

    for a, encrypted in attachments.items():
        if a not in decrypted_attachments:
            raise InvalidAS4MessageError("Attachment was not decrypted", "EBMS:0103")
        expected_contents["cid:" + a] = decrypted_attachments[a]

    for reference in signed_info.findall(ns("ds", "Reference")):
        expected_content = expected_contents.pop(reference.attrib["URI"])

        assert len(reference.find(ns("ds", "Transforms")).findall(ns("ds", "Transform"))) == 1, "Only one transform is expected"
        transform = reference.find(ns("ds", "Transforms")).find(ns("ds", "Transform")).attrib["Algorithm"]

        # Let's hope there's only these two allowed transform algorithms, couldn't find any docs on that
        if isinstance(expected_content, bytes):
            assert transform == "http://docs.oasis-open.org/wss/oasis-wss-SwAProfile-1.1#Attachment-Content-Signature-Transform", "Unexpected transform algorithm"
            expected_digest = base64.b64encode(hashlib.sha256(expected_content).digest()).decode('ascii')

        else:
            assert transform == "http://www.w3.org/2001/10/xml-exc-c14n#", "Unexpected transform algorithm"

            inclusive_ns_prefixes = []
            inclusive_namespaces = reference.find(ns("ds", "Transforms")).find(ns("ds", "Transform")).find(ns("ec", "InclusiveNamespaces"))
            if inclusive_namespaces is not None:
                inclusive_ns_prefixes = inclusive_namespaces.attrib["PrefixList"].split()

            expected_digest = generate_xml_hash(expected_content, None, inclusive_ns_prefixes=inclusive_ns_prefixes)

        # https://ec.europa.eu/digital-building-blocks/sites/spaces/DIGITAL/pages/467117656/eDelivery+AS4+-+1.14
        # "The PMode[].Security.X509.Signature.HashFunction parameter MUST be set to  http://www.w3.org/2001/04/xmlenc#sha256 ."
        assert reference.find(ns("ds", "DigestMethod")).attrib["Algorithm"] == "http://www.w3.org/2001/04/xmlenc#sha256", "Unsupported digest method"

        digest_value = reference.find(ns("ds", "DigestValue")).text.strip()
        if expected_digest != digest_value:
            raise InvalidAS4MessageError(f"Invalid signature digest value on '{reference.attrib['URI']}'",
                                         "EBMS:0101")

    if expected_contents:
        raise InvalidAS4MessageError("Not all components of the message were part of the signature",
                                     "EBMS:0101")


def _verify_signature(security, certificate):
    signature = security.findall(ns("ds", "Signature"))[0]
    signed_info = signature.find(ns("ds", "SignedInfo"))

    assert signed_info.find(ns("ds", "CanonicalizationMethod")).attrib["Algorithm"] == "http://www.w3.org/2001/10/xml-exc-c14n#", "Invalid canonicalization algorithm"

    # https://ec.europa.eu/digital-building-blocks/sites/spaces/DIGITAL/pages/467117656/eDelivery+AS4+-+1.14
    # "The PMode[].Security.X509.Signature.Algorithm parameter MUST be set to  http://www.w3.org/2001/04/xmldsig-more#rsa-sha256 ."
    assert signed_info.find(ns("ds", "SignatureMethod")).attrib["Algorithm"] == "http://www.w3.org/2001/04/xmldsig-more#rsa-sha256", "Invalid signature algorithm"

    inclusive_ns_prefixes = []
    inclusive_namespaces = signed_info.find(ns("ds", "CanonicalizationMethod")).find(ns("ec", "InclusiveNamespaces"))
    if inclusive_namespaces is not None:
        inclusive_ns_prefixes = inclusive_namespaces.attrib["PrefixList"].split()

    signed_data = canonical_as4_xml(signed_info, indentation_level=None, inclusive_ns_prefixes=inclusive_ns_prefixes)
    sig_value = base64.b64decode("".join(signature.findtext(ns("ds", "SignatureValue")).split()))

    ctx = xmlsec.SignatureContext()
    ctx.key = xmlsec.Key.from_memory(certificate, xmlsec.constants.KeyDataFormatCertDer)
    try:
        ctx.verify_binary(signed_data, xmlsec.constants.TransformRsaSha256, sig_value)
    except xmlsec.Error as e:
        raise InvalidAS4MessageError("Invalid signature value", "EBMS:0101") from e


def _process_message_security(security, messaging, body, attachments: dict, keyfile, password, xmlsec_path,
                              test_environment):
    # Decrypt first
    signature = security.findall(ns("ds", "Signature"))[0]
    signed_references = []
    for reference in signature.find(ns("ds", "SignedInfo")).findall(ns("ds", "Reference")):
        signed_references.append(reference.attrib["URI"])

    key_map = {}
    enc_keys = security.findall(ns("xenc", "EncryptedKey"))
    for enc_key in enc_keys:
        key_map[enc_key.attrib["Id"]] = enc_key

    enc_datas = security.findall(ns("xenc", "EncryptedData"))
    decrypted_attachments = {}
    unzipped_attachments = {}
    for enc_data in enc_datas:
        """
        https://ec.europa.eu/digital-building-blocks/sites/spaces/DIGITAL/pages/467117656/eDelivery+AS4+-+1.14
        "The parameter PMode[].Security.X509.Encryption.Algorithm MUST be set to  http://www.w3.org/2009/xmlenc11#aes128-gcm .
        This is the algorithm used as value for the Algorithm attribute of xenc:EncryptionMethod on xenc:EncryptedData."
        """
        assert enc_data.find(ns("xenc", "EncryptionMethod")).attrib["Algorithm"] == "http://www.w3.org/2009/xmlenc11#aes128-gcm", "Invalid algorithm"
        key_id = enc_data.find(ns("ds", "KeyInfo")).find(ns("wsse", "SecurityTokenReference")).find(
            ns("wsse", "Reference")).attrib["URI"].lstrip("#")
        assert key_id in key_map, "Invalid key ID"
        cipher_ref = enc_data.find(ns("xenc", "CipherData")).find(ns("xenc", "CipherReference"))
        uri = cipher_ref.attrib["URI"]
        assert uri.startswith("cid:"), "URI with invalid scheme"
        assert cipher_ref.find(ns("xenc", "Transforms")).find(ns("ds", "Transform")).attrib["Algorithm"] == "http://docs.oasis-open.org/wss/oasis-wss-SwAProfile-1.1#Attachment-Ciphertext-Transform", "Unsupported transform"
        assert uri[4:] in attachments, "URI refers to unknown attachment"
        ciphertext = attachments[uri[4:]]

        # Inline ciphertext to XML to pass to xmlsec as one thing
        enc_data_copy = etree.fromstring(etree.tostring(enc_data))
        key_info = enc_data_copy.find(ns("ds", "KeyInfo"))
        key_info.replace(key_info.find(ns("wsse", "SecurityTokenReference")), key_map[key_id])
        cipher_ref = enc_data_copy.find(ns("xenc", "CipherData"))
        cipher_ref.replace(cipher_ref.find(ns("xenc", "CipherReference")),
                           E(ns('xenc', 'CipherValue'), base64.b64encode(ciphertext).decode()))
        plaintext_gzipped = decrypt_as4_document(enc_data_copy, keyfile, password, xmlsec_path)
        plaintext = gzip.decompress(plaintext_gzipped)
        decrypted_attachments[uri[4:]] = plaintext_gzipped
        unzipped_attachments[uri[4:]] = plaintext

    # Verify digests
    _verify_digests(security, attachments, decrypted_attachments, messaging, body)
    signature_references = security.find(ns("ds", "Signature")).find(ns("ds", "SignedInfo")).findall(ns("ds", "Reference"))

    # Verify actual signature
    certificate = _find_signing_cert(security)
    validate_certificate(certificate, test_environment)
    _verify_signature(security, certificate)
    from_party_id, from_party_country = get_common_name_country_from_der_certificate(certificate)

    return unzipped_attachments, from_party_id, from_party_country, signature_references


def unpack_as4_message(headers: dict, body: bytes, certfile, keyfile, password, xmlsec_path, test_environment,
                       accept_meta_callback, accept_document_callback) -> Tuple[dict, bytes, etree.Element]:
    headers = {k.lower(): v for k, v in headers.items()}
    soap_xml, attachments = _get_soap_and_attachments(headers, body)

    try:
        root = etree.fromstring(soap_xml)
    except etree.XMLSyntaxError:
        raise InvalidAS4MessageError("SOAP body not parsable as XML", "EBMS:0007")

    if root.tag != ns("env", "Envelope"):
        raise InvalidAS4MessageError("Root element is not Envelope", "EBMS:0004")

    if (header := root.find(ns("env", "Header"))) is None:
        raise InvalidAS4MessageError("Header element is not found", "EBMS:0004")

    if (security := header.find(ns("wsse", "Security"))) is None:
        raise InvalidAS4MessageError("Security element is not found", "EBMS:0004")

    if (messaging := header.find(ns("eb", "Messaging"))) is None:
        raise InvalidAS4MessageError("Messaging element is not found", "EBMS:0004")

    if (body := root.find(ns("env", "Body"))) is not None:
        if len(body):
            # "Conformant eDelivery AS4 messages therefore always have an empty SOAP Body.  "
            raise InvalidAS4MessageError("Body element is not empty", "EBMS:0008")

    try:
        messaging_meta = _parse_messaging_header(messaging)
    except (IndexError, KeyError):
        raise InvalidAS4MessageError("Could not find required element in Messaging", "EBMS:0003")
    except AssertionError:
        raise InvalidAS4MessageError("Invalid messaging metadata", "EBMS:0001")

    try:
        plaintext_docs, sender_common_name, sender_country, signature_references = _process_message_security(
            security, messaging, body, attachments, keyfile, password, xmlsec_path, test_environment
        )
        messaging_meta['sender_country'] = sender_country
    except InvalidAS4MessageError as e:
        e.ref_to_message_id = messaging_meta['message_id']
        raise e
    except ValidationError as e:
        raise InvalidAS4MessageError("Could not validate certificate", "EBMS:0101", messaging_meta['message_id'])
    except (IndexError, KeyError):
        raise InvalidAS4MessageError("Could not find required element in Security", "EBMS:0003",
                                     messaging_meta['message_id'])
    except AssertionError:
        raise InvalidAS4MessageError("Invalid message security", "EBMS:0001", messaging_meta['message_id'])

    if messaging_meta["sender_id"] != sender_common_name:
        raise InvalidAS4MessageError("Sender in XML does not mach certificate name", "EBMS:0101",
                                     messaging_meta['message_id'])

    messaging_meta["sender_common_name"] = sender_common_name

    our_cn, our_country = get_common_name_country_from_certfile(certfile)
    messaging_meta["receiver_common_name"] = our_cn
    messaging_meta["receiver_country"] = our_country
    if messaging_meta["receiver_id"] != our_cn:
        raise InvalidAS4MessageError("Receiver in XML does not mach our certificate name", "EBMS:0103",
                                     messaging_meta['message_id'])

    if len(plaintext_docs) != 1:
        raise InvalidAS4MessageError("Currently only one document per transmission is supported", "EBMS:0004",
                                     messaging_meta['message_id'])
    document = list(plaintext_docs.values())[0]

    if messaging_meta['process_type'] == "http://docs.oasis-open.org/ebxml-msg/ebms/v3.0/ns/core/200704/service":
        """
        https://docs.oasis-open.org/ebxml-msg/ebms/v3.0/core/os/ebms_core-3.0-spec-os.pdf
        "When the value of this element is http://docs.oasis-open.org/ebxml-msg/ebms/v3.0/ns/core/200704/test, then the
        eb:Service element MUST have the value http://docs.oasis-open.org/ebxml-msg/ebms/v3.0/ns/core/200704/service.
        Such a value for the eb:Action element only indicates that the user message is sent for testing purposes and
        does not require any specific handling by the MSH" (5.2.2.9)
        """
        if messaging_meta['document_type'] != "http://docs.oasis-open.org/ebxml-msg/ebms/v3.0/ns/core/200704/test":
            raise InvalidAS4MessageError("Invalid service combination", "EBMS:0001",
                                         messaging_meta['message_id'])

        # Test call, do not call callbacks.
        return messaging_meta, document, signature_references

    """
    https://docs.peppol.eu/edelivery/as4/specification/#_feedback_when_receiver_is_not_serviced
    "When an Access Point receives a business document, it SHOULD check whether it services the addressed participant
    for the specific document type id and process id, in order to be able to deliver the message. If a MSH is able to
    execute custom validations of the payload of a User Message during the ebMS message processing, it is RECOMMENDED
    that the Access Point includes the check on the addressee, document type id and process id. In case the addressed
    participant is not serviced for the specific document type and process by the Access Point, it MUST generate and
    send back an ebMS Error."
    """
    if not accept_meta_callback(messaging_meta):
        """
        https://docs.oasis-open.org/ebxml-msg/ebms/v3.0/core/os/ebms_core-3.0-spec-os.pdf
        "If the value of either the Service or Action element is unrecognized by the Receiving MSH, then it MUST
        report a "ValueNotRecognized" error of severity "error"."
        """
        raise InvalidAS4MessageError("Documents of this type are not accepted for this recipient", "EBMS:0001",
                                     messaging_meta['message_id'])

    """
    Payload schema validation is currently not mandatory:
    
    https://ec.europa.eu/digital-building-blocks/sites/spaces/DIGITAL/pages/467117656/eDelivery+AS4+-+1.14
    "For each business process, for each exchange involving exchange of XML documents, a specification SHOULD be agreed
    that defines the XML schema definition (XSD) that the XML document is expected to conform to. The mapping from AS4
    headers including eb:Service and eb:Action to XSDs SHOULD be unique, allowing Receivers to validate XML documents
    using a specific XML schema. Note that there is no requirement that any XML schema validation is done by the AS4 MSH."
    
    Indeed, it seems to be not advisable for some reason:
    
    https://docs.peppol.eu/edelivery/guidelines/mls/SPOG%20on%20MLS%201.0.0%202026-07-02.pdf
    "Erroneous MLS messages MUST NOT be rejected on the transport layer (AS4)." (6.3.3)
    """
    if not accept_document_callback(messaging_meta, document):
        raise InvalidAS4MessageError("Document content cannot be accepted",
                                     messaging_meta['message_id'])

    return messaging_meta, document, signature_references


def _make_response(*payload, ref_to_message_id, sign):
    hostname = socket.getfqdn()
    message_id = '{}@{}'.format(uuid.uuid4(), hostname)
    utc_timestamp = datetime.datetime.now(tz=datetime.timezone.utc).replace(microsecond=0).isoformat()
    ref_el = [E(ns("eb", "RefToMessageId"), ref_to_message_id)] if ref_to_message_id else []
    security = [E(ns('wsse', 'Security'), { ns('env', 'mustUnderstand'): 'true' })] if sign else []
    root = E(ns("env", "Envelope"),
             E(ns("env", "Header"),
               E(ns("eb", "Messaging"),
                 E(ns("eb", "SignalMessage"),
                   E(ns("eb", "MessageInfo"),
                     E(ns("eb", "Timestamp"), utc_timestamp),
                     E(ns("eb", "MessageId"), message_id),
                     *ref_el),
                   *payload),
                 {ns('env', 'mustUnderstand'): 'true', ns("wsu", "Id"): "msg-" + str(uuid.uuid4()) }),
               *security),
             E(ns("env", "Body"), { ns("wsu", "Id"): "body-" + str(uuid.uuid4()) }))
    return root


def make_error_response(ref_to_message_id, err_msg, err_code, err_severity):
    root = _make_response(
        E(ns("eb", "Error"),
          E(ns("eb", "Description"), err_msg, {f"{{{XML_NS}}}lang": 'en'}),
          errorCode=err_code,
          severity=err_severity,
          **({"refTomessageInError": ref_to_message_id} if ref_to_message_id else {})),
        ref_to_message_id=ref_to_message_id,
        sign=False,
    )
    etree.cleanup_namespaces(root)
    return etree.tostring(root, xml_declaration=True, encoding="utf-8")


def make_receipt_response(ref_to_message_id, signature_references, certfile, keyfile, password):
    with open(certfile, 'rb') as certfile_f:
        cert = certfile_f.read()

    nri = E(ns("ebbp", "NonRepudiationInformation"),
            *[
                E(ns("ebbp", "MessagePartNRInformation"), copy.deepcopy(ref))
                for ref in signature_references
            ])

    root = _make_response(
        E(ns("eb", "Receipt"), nri),
        ref_to_message_id=ref_to_message_id,
        sign=True,
    )
    sign_as4_envelope_and_body(
        root,
        None,
        None,
        root.find(ns("env", "Body")),
        root.find(ns("env", "Header")).find(ns("eb", "Messaging")),
        cert,
        keyfile,
        password
    )
    etree.cleanup_namespaces(root)
    return etree.tostring(root, xml_declaration=True, encoding="utf-8")
