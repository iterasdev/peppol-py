import base64
import email
import gzip
from typing import Tuple
from lxml import etree

from .as4 import NAMESPACES
from .constants import ENC_NS
from .exception import InvalidAS4MessageError
from .wsse import decrypt_as4_document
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
        raise InvalidAS4MessageError("Content-Type header missing")
    content_type = headers["content-type"]
    if content_type.startswith("multipart/related"):
        content_type_components = {
            part.split("=")[0].strip(): part.split("=", 1)[1].strip().strip('"')
            for part in content_type.split(";")
            if "=" in part
        }
        if content_type_components.get("type") != "application/soap+xml":
            raise InvalidAS4MessageError("Invalid content subtype, expected application/soap+xml")
        if not "boundary" in content_type_components:
            raise InvalidAS4MessageError("No boundary in content-type")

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
            raise InvalidAS4MessageError("soap+xml not found in body")
        return soap_xml, attachments
    elif content_type == "application/soap+xml":
        return body, {}
    else:
        raise InvalidAS4MessageError("Content-Type not understood")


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
    result['from'] = party_from.xpath("eb:PartyId", namespaces=NAMESPACES)[0].text
    result['to'] = party_to.xpath("eb:PartyId", namespaces=NAMESPACES)[0].text

    # Values fixed in https://docs.peppol.eu/edelivery/as4/specification/#_party_identification
    assert party_from.xpath("eb:PartyId", namespaces=NAMESPACES)[0].attrib["type"] == "urn:fdc:peppol.eu:2017:identifiers:ap", "Invalid PartyID type"
    assert party_to.xpath("eb:PartyId", namespaces=NAMESPACES)[0].attrib["type"] == "urn:fdc:peppol.eu:2017:identifiers:ap", "Invalid PartyID type"
    assert party_from.xpath("eb:Role", namespaces=NAMESPACES)[0].text == "http://docs.oasis-open.org/ebxml-msg/ebms/v3.0/ns/core/200704/initiator", "Invalid initiator role"
    assert party_to.xpath("eb:Role", namespaces=NAMESPACES)[0].text == "http://docs.oasis-open.org/ebxml-msg/ebms/v3.0/ns/core/200704/responder", "Invalid responder role"

    # Values fixed in https://docs.peppol.eu/edelivery/as4/specification/#_p_mode_parameters
    collab_info = messaging.xpath("eb:UserMessage/eb:CollaborationInfo", namespaces=NAMESPACES)[0]
    assert collab_info.xpath("eb:AgreementRef", namespaces=NAMESPACES)[0].text == "urn:fdc:peppol.eu:2017:agreements:tia:ap_provider", "Invalid service type"

    result['service'] = collab_info.xpath("eb:Service", namespaces=NAMESPACES)[0].text
    result['service_type'] = collab_info.xpath("eb:Service", namespaces=NAMESPACES)[0].attrib["type"]
    result['action'] = collab_info.xpath("eb:Action", namespaces=NAMESPACES)[0].text
    result['conversation_id'] = collab_info.xpath("eb:Action", namespaces=NAMESPACES)[0].text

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
            raise InvalidAS4MessageError("Non-XML parts currently not supported")
        if props["CompressionType"] != "application/gzip":
            raise InvalidAS4MessageError("Non-gzip compression currently not supported")
        if not part.attrib["href"].startswith("cid:"):
            raise InvalidAS4MessageError("Part location must be a Content-ID")
        result['parts'].append({
            "href": part.attrib["href"],
            "mime_type": props["MimeType"],
            "compression_type": props["CompressionType"],
            "encoding": encoding,
        })

    return result


def _process_message_security(security, attachments: dict, keyfile, password, xmlsec_path):
    # TODO: What to do with BinarySecurityToken?
    key_map = {}
    enc_keys = security.findall(ns("xenc", "EncryptedKey"))
    for enc_key in enc_keys:
        key_map[enc_key.attrib["Id"]] = enc_key

    enc_datas = security.findall(ns("xenc", "EncryptedData"))
    for enc_data in enc_datas:
        """
        https://ec.europa.eu/digital-building-blocks/sites/spaces/DIGITAL/pages/467117656/eDelivery+AS4+-+1.14
        "The parameter PMode[].Security.X509.Encryption.Algorithm MUST be set to  http://www.w3.org/2009/xmlenc11#aes128-gcm .
        This is the algorithm used as value for the Algorithm attribute of xenc:EncryptionMethod on xenc:EncryptedData."
        """
        assert enc_data.find(ns("xenc", "EncryptionMethod")).attrib["Algorithm"] == "http://www.w3.org/2009/xmlenc11#aes128-gcm", "Invalid algorithm"
        key_id = enc_data.find(ns("ds", "KeyInfo")).find(ns("wsse", "SecurityTokenReference")).find(ns("wsse", "Reference")).attrib["URI"].lstrip("#")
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
        cipher_ref.replace(cipher_ref.find(ns("xenc", "CipherReference")), E(ns('xenc', 'CipherValue'), base64.b64encode(ciphertext).decode()))
        plaintext_gzipped = decrypt_as4_document(enc_data_copy, keyfile, password, xmlsec_path)
        plaintext = gzip.decompress(plaintext_gzipped)

        # TODO: Validate signature
        yield uri[4:], plaintext



def unpack_as4_message(headers: dict, body: bytes, keyfile, password, xmlsec_path) -> bytes:
    headers = {k.lower(): v for k, v in headers.items()}
    soap_xml, attachments = _get_soap_and_attachments(headers, body)

    try:
        root = etree.fromstring(soap_xml)
    except etree.XMLSyntaxError:
        raise InvalidAS4MessageError("SOAP body not parsable as XML")

    if root.tag != ns("env", "Envelope"):
        raise InvalidAS4MessageError("Root element is not Envelope")

    if (header := root.find(ns("env", "Header"))) is None:
        raise InvalidAS4MessageError("Header element is not found")

    if (security := header.find(ns("wsse", "Security"))) is None:
        raise InvalidAS4MessageError("Security element is not found")

    if (messaging := header.find(ns("eb", "Messaging"))) is None:
        raise InvalidAS4MessageError("Messaging element is not found")

    try:

        messaging_meta = _parse_messaging_header(messaging)
        plaintext_docs = list(_process_message_security(security, attachments, keyfile, password, xmlsec_path))
    except (IndexError, KeyError):
        raise InvalidAS4MessageError("Could not find required element in Messaging")
    except AssertionError:
        raise InvalidAS4MessageError("Invalid messaging metadata")


    # TODO: check if messaging_meta[to] is matching our certificate CN
    # TODO: check if messaging_meta[from] is matching the sender's certificate CN
    # TODO: check if messaging_meta[final_recipient] is someone we are accepting things for
    # TODO: check if messaging_meta[service] and messaging_meta[action] are things we are accepting for this recipient
    print(messaging_meta)
    print(plaintext_docs)

    if (body := root.find(ns("env", "Body"))) is not None:
        if len(body):
            # "Conformant eDelivery AS4 messages therefore always have an empty SOAP Body.  "
            raise InvalidAS4MessageError("Body element is not empty")
