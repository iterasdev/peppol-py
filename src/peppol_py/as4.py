import uuid
import socket

from .xmlhelpers import get_element_maker
from .constants import ENV_NS, WSSE_NS, WSU_NS, ENC_NS, DS_NS, XML_CANONICAL_C14N, EBBP_NS

EB_NS = 'http://docs.oasis-open.org/ebxml-msg/ebms/v3.0/ns/core/200704/'
STBH_NS = 'http://www.unece.org/cefact/namespaces/StandardBusinessDocumentHeader'

NAMESPACES = {
    'env': ENV_NS,
    'eb': EB_NS,
    'wsu': WSU_NS,
    'wsse': WSSE_NS,
    'stbh': STBH_NS,
    'xenc': ENC_NS,
    'ds': DS_NS,
    'ec': XML_CANONICAL_C14N,
    'ebbp': EBBP_NS,
}

def generate_as4_envelope(utc_timestamp, document_type, process_type, sender_id, receiver_id, to_party_id, service_provider_id):
    E, ns = get_element_maker(NAMESPACES)

    hostname = socket.getfqdn()

    attachment_id = 'cid:{}@{}'.format(uuid.uuid4(), hostname)
    message_id = '{}@{}'.format(uuid.uuid4(), hostname)

    user_message = E(ns('eb', 'UserMessage'),
                    E(ns('eb', 'MessageInfo'),
                      E(ns('eb', 'Timestamp'), utc_timestamp),
                      E(ns('eb', 'MessageId'), message_id)),
                    E(ns('eb', 'PartyInfo'),
                      E(ns('eb', 'From'),
                        E(ns('eb', 'PartyId'), service_provider_id, type='urn:fdc:peppol.eu:2017:identifiers:ap'),
                        E(ns('eb', 'Role'), 'http://docs.oasis-open.org/ebxml-msg/ebms/v3.0/ns/core/200704/initiator')),
                      E(ns('eb', 'To'),
                        E(ns('eb', 'PartyId'), to_party_id, type='urn:fdc:peppol.eu:2017:identifiers:ap'),
                        E(ns('eb', 'Role'), 'http://docs.oasis-open.org/ebxml-msg/ebms/v3.0/ns/core/200704/responder'))),
                    E(ns('eb', 'CollaborationInfo'),
                      E(ns('eb', 'AgreementRef'), 'urn:fdc:peppol.eu:2017:agreements:tia:ap_provider'),
                      E(ns('eb', 'Service'), process_type, type='cenbii-procid-ubl'),
                      E(ns('eb', 'Action'), 'busdox-docid-qns::{}'.format(document_type)),
                      E(ns('eb', 'ConversationId'), message_id)),
                    E(ns('eb', 'MessageProperties'),
                      E(ns('eb', 'Property'), sender_id, name='originalSender', type='iso6523-actorid-upis'),
                      E(ns('eb', 'Property'), receiver_id, name='finalRecipient', type='iso6523-actorid-upis')),
                    E(ns('eb', 'PayloadInfo'),
                      E(ns('eb', 'PartInfo'),
                        E(ns('eb', 'PartProperties'),
                          E(ns('eb', 'Property'), 'application/gzip', name='CompressionType'),
                          E(ns('eb', 'Property'), 'application/xml', name='MimeType')), href=attachment_id)))

    messaging = E(ns('eb', 'Messaging'), user_message, {ns('env', 'mustUnderstand'): 'true', ns('wsu', 'Id'): 'messaging', ns('env', 'role'): 'http://docs.oasis-open.org/ebxml-msg/ebms/v3.0/ns/core/200704/defaultRole'})

    body = E(ns('env', 'Body'), {ns('wsu', 'Id'): 'body'})

    envelope = E(ns('env', 'Envelope'),
                 E(ns('env', 'Header'),
                   messaging,
                   E(ns('wsse', 'Security'), { ns('env', 'mustUnderstand'): 'true' })),
                 body)

    return attachment_id, envelope, messaging, body
