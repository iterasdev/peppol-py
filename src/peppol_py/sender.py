import datetime
import re
import uuid
from pathlib import Path

from lxml import etree
from lxml.builder import ElementMaker

from .smp import get_service_info_for_participant_from_smp
from .exception import make_sendpeppol_error
from .as4_sender import get_headers_and_body_for_posting_as4_document
from .as4_sender import post_edelivery_as4_document
from .as4 import generate_as4_message_id

MLS_TYPES = ('ALWAYS_SEND', 'FAILURE_ONLY')
# Participant identifier scheme for Peppol Service Provider IDs (SPIS)
SPIS_SCHEME = '0242'
# Allowed MLS receivers (SPOG on MLS 1.0.0 section 4.1.1): the SPIS Main ID (6 digits), optionally with
# the Use Case ID "MLS" and a Service Provider Suffix (3-24 chars, SPIS 3.3), e.g. 0242:987654-MLS.svc99.
# Compared case-insensitively as in MLS 1.1.0.
MLS_TO_PATTERN = re.compile(SPIS_SCHEME + r':(?P<main_id>[0-9]{6})(-MLS(\.\S{3,24})?)?', re.IGNORECASE)
# Peppol AP certificate CN, the Seat ID, e.g. PDK000592. The last 6 digits are the SPIS Main ID.
SEAT_ID_PATTERN = re.compile(r'P[A-Z]{2}(?P<main_id>[0-9]{6})')
SBDH_NS = 'http://www.unece.org/cefact/namespaces/StandardBusinessDocumentHeader'
# Peppol Business Message Envelope 2.0.2 section 2.5: ISO 3166-1 alpha-2, "Other notations MUST NOT be used"
COUNTRY_C1_PATTERN = re.compile(r'[A-Z0-9][A-Z0-9]')

def split_tag(element):
    ns, tag = element.tag.lstrip('{').split('}')
    return ns, tag

def get_document_type_from_ubl(ubl, document_type_version=None):
    root_ns, root_tag = split_tag(ubl)

    if document_type_version is None:
        document_type_version = ubl.findtext('./{*}CustomizationID').rsplit(':', 1)[1]

    return root_ns + '::' + root_tag + '##' + ubl.findtext('./{*}CustomizationID') + '::' + document_type_version

def invalid_document(message):
    """A problem with the document itself: sending it again will not help."""
    return make_sendpeppol_error(message, 'invalid-document', temporary=False)

def validate_sender_country(sender_country):
    """Raise ValueError if COUNTRY_C1 is not valid (Peppol Business Message Envelope 2.0.2 section 2.5)."""
    if sender_country is None or not COUNTRY_C1_PATTERN.fullmatch(sender_country):
        raise ValueError(f"sender_country (COUNTRY_C1) must be an ISO 3166-1 alpha-2 code such as DK, got {sender_country!r}")

def validate_mls_options(mls_type, mls_to):
    """Raise ValueError if MLS_TYPE or MLS_TO is not valid (Peppol MLS specification)."""
    if mls_type is not None and mls_type not in MLS_TYPES:
        raise ValueError(f"mls_type must be one of {MLS_TYPES}, got {mls_type!r}")

    if mls_to is not None and not MLS_TO_PATTERN.fullmatch(mls_to):
        raise ValueError(f"mls_to must be {SPIS_SCHEME}:<Main ID> or {SPIS_SCHEME}:<Main ID>-MLS[.<suffix>], got {mls_to!r}")

def validate_envelope_options(sender_country, mls_type, mls_to):
    """Raise ValueError if a value for the SBDH BusinessScope is not valid: COUNTRY_C1, MLS_TYPE or MLS_TO."""
    validate_sender_country(sender_country)
    validate_mls_options(mls_type, mls_to)

def validate_mls_to_matches_service_provider(mls_to, service_provider_id):
    """C3 ignores an MLS_TO that does not belong to the sending Service Provider (SPOG on MLS 5.1),
    so raise ValueError rather than silently losing the MLS routing."""
    if mls_to is None:
        return

    seat_id = SEAT_ID_PATTERN.fullmatch(service_provider_id or '')
    if seat_id is None:
        return

    main_id = MLS_TO_PATTERN.fullmatch(mls_to)['main_id']
    if main_id != seat_id['main_id']:
        raise ValueError(f"mls_to {mls_to!r} must use the Main ID {seat_id['main_id']} of the sending certificate {service_provider_id}")

def check_not_in_envelope(document):
    """Peppol Business Message Envelope 2.0.2 section 2.2: an envelope MUST NOT contain another envelope."""
    # By local name: the SBDH built in memory by wrap_ubl_in_peppol_standard_business_document_header has no
    # namespace until it is serialised
    if etree.QName(document).localname == 'StandardBusinessDocument':
        raise ValueError("The document is already wrapped in an SBDH; an envelope must not contain another envelope")


def wrap_ubl_in_peppol_standard_business_document_header(ubl, utc_timestamp, document_type, process_type, sender_id, sender_country, receiver_id,
                                                         instance_identifier=None, mls_type=None, mls_to=None):
    """Wrap the UBL document in a Peppol SBDH.

    ``instance_identifier`` is the unique SBDH InstanceIdentifier. A UUID is generated if not specified.
    An incoming MLS references the original document with this value.

    ``mls_type`` optionally adds an MLS_TYPE scope: ``ALWAYS_SEND`` or ``FAILURE_ONLY``.

    ``mls_to`` optionally adds an MLS_TO scope: the SPIS participant id (``0242:...``) that MLS messages
    should be sent to. Must start with the sending Service Provider's Main ID.
    """
    check_not_in_envelope(ubl)
    validate_envelope_options(sender_country, mls_type, mls_to)

    E = ElementMaker(nsmap={})

    if instance_identifier is None:
        instance_identifier = str(uuid.uuid4())

    mls_scopes = []
    if mls_to is not None:
        mls_scopes.append(E("Scope",
                            E("Type", "MLS_TO"),
                            E("InstanceIdentifier", mls_to),
                            E("Identifier", "iso6523-actorid-upis")))
    if mls_type is not None:
        mls_scopes.append(E("Scope",
                            E("Type", "MLS_TYPE"),
                            E("InstanceIdentifier", mls_type)))

    root_ns, root_tag = split_tag(ubl)

    document_type_version = document_type.rsplit(':', 1)[1]

    header = E("StandardBusinessDocumentHeader",
          E("HeaderVersion", "1.0"),
          E("Sender",
            E("Identifier", sender_id, Authority="iso6523-actorid-upis")),
          E("Receiver",
            E("Identifier", receiver_id, Authority="iso6523-actorid-upis")),
          E("DocumentIdentification",
            E("Standard", root_ns),
            E("TypeVersion", document_type_version),
            E("InstanceIdentifier", instance_identifier),
            E("Type", root_tag),
            E("CreationDateAndTime", utc_timestamp)
            ),
          E("BusinessScope",
            E("Scope",
              E("Type", "DOCUMENTID"),
              E("InstanceIdentifier", document_type),
              E("Identifier", "busdox-docid-qns")
              ),
            E("Scope",
              E("Type", "PROCESSID"),
              E("InstanceIdentifier", process_type),
              E("Identifier", "cenbii-procid-ubl")
              ),
            E("Scope",
              E("Type", "COUNTRY_C1"),
              E("InstanceIdentifier", sender_country),
              ),
            *mls_scopes,
            )
          )

    business_doc = E("StandardBusinessDocument", header, ubl, xmlns=SBDH_NS)

    return etree.tostring(business_doc), business_doc

def get_common_name_from_certificate(cert):
    import asn1crypto.pem
    import asn1crypto.x509

    cert_type_name, cert_headers, cert_der_bytes = asn1crypto.pem.unarmor(cert)
    if cert_type_name != 'CERTIFICATE':
        raise ValueError(f"Expected a PEM CERTIFICATE, got {cert_type_name}")
    parsed_cert = asn1crypto.x509.Certificate.load(cert_der_bytes)

    common_name = parsed_cert.subject.native.get('common_name')
    if not common_name:
        raise ValueError("The certificate has no subject common name")
    return common_name

def validate_certificate(cert, test):
    import asn1crypto.pem
    from certvalidator import ValidationContext, CertificateValidator

    certfolder = Path(__file__).parent / "data" / "certs"
    if datetime.datetime.now(datetime.UTC) > datetime.datetime(2026, 4, 1, 0, 0, 0, tzinfo=datetime.UTC):
        # See G2→G3 migration plan: https://openpeppol.atlassian.net/wiki/spaces/RR/pages/4387602465/2025.06.17+PKI+Migration+Plan
        cabundle = certfolder / ('ap-test-truststore-g3.pem' if test else 'ap-prod-truststore-g3.pem')
    else:
        cabundle = certfolder / ('ap-test-truststore-g2-g3.pem' if test else 'ap-prod-truststore-g2-g3.pem')
    trust_roots = []
    with open(cabundle, 'rb') as f:
        for _, _, der_bytes in asn1crypto.pem.unarmor(f.read(), multiple=True):
            trust_roots.append(der_bytes)

    context = ValidationContext(
        allow_fetching=True,
        trust_roots=trust_roots,
        revocation_mode="hard-fail",
    )
    validator = CertificateValidator(cert, validation_context=context)
    validator.validate_usage(
        key_usage={"key_encipherment", "digital_signature"},
        extended_key_usage={"client_auth"},
        extended_optional=False,
    )

def check_receiver_certificate(receiver_cert, test_environment):
    """Validate the receiver certificate from the SMP and return its common name. Raises SendPeppolError:
    ``invalid-receiver-certificate`` (permanent) if it is not a valid, unrevoked Peppol AP certificate, and
    ``server-error`` (temporary) if its revocation status could not be determined right now."""
    from certvalidator.errors import PathError, ValidationError

    try:
        validate_certificate(receiver_cert, test_environment)
        return get_common_name_from_certificate(receiver_cert)
    except OSError as e:
        # hard-fail revocation mode: the OCSP responder or CRL could not be fetched
        raise make_sendpeppol_error(f"Could not check the revocation status of the receiver certificate: {e}",
                                    'server-error', temporary=True)
    except ValidationError as e:
        # The OCSP/CRL answer could not be used, e.g. a stale response. certvalidator has no
        # exception class for this. Revoked, expired and untrusted certificates raise other messages.
        if 'revocation checks failed' in str(e):
            raise make_sendpeppol_error(f"Could not check the revocation status of the receiver certificate: {e}",
                                        'server-error', temporary=True)
        raise make_sendpeppol_error(f"Invalid receiver certificate: {e}", 'invalid-receiver-certificate', temporary=False)
    except (PathError, ValueError, TypeError) as e:
        raise make_sendpeppol_error(f"Invalid receiver certificate: {e}", 'invalid-receiver-certificate', temporary=False)

def get_participant_id(document_xml, party):
    element = document_xml.find(f"./{{*}}{party}/{{*}}Party/{{*}}EndpointID")
    if element is None or not element.text or not element.get('schemeID'):
        raise invalid_document(f"{party}/Party/EndpointID with a schemeID is required")
    return element.get('schemeID') + ':' + element.text


def send_peppol_document(
    document_content: bytes,
    keyfile: str,
    keyfile_password: str,
    certfile: str,
    sender_id: str=None,
    receiver_id: str=None,
    sender_country: str=None,
    document_type_version: str=None,
    test_environment: bool=True,
    timeout: int=20,
    dryrun: bool=False,
    user_agent: str="peppol-py",
    mls_type: str=None,
    mls_to: str=None,
) -> dict:
    """
    Send a peppol document. Returned is a dictionary of information you need to record to later send reports to Peppol.

    ``document_content`` (bytes): document to send. Note the standard business header will automatically be added.

    ``keyfile`` (str): the path to the private key of the sender.

    ``keyfile_password`` (str): the password for the private key of the sender.

    ``certfile`` (str): the path to the public key of the sender.

    ``sender_id`` (str): optional sender id, will be extracted from document if not specified.

    ``receiver_id`` (str): optional receiver id, will be extracted from document if not specified.

    ``sender_country`` (str): optional sender country, will be extracted from document if not specified.

    ``document_type_version`` (str): the document type version, if not specified will be last part of CustomizationID.
                                     For invoices should be set to `2.1`.

    ``test_environment`` (bool): use test SML servers?

    ``timeout`` (int): number of seconds to wait for response from the remote end.

    ``dryrun`` (bool): if specified, will prepare, get the endpoint, test document for validation errors but not send to remote endpoint.
                       Return value will be a tuple of ``body, header, stats``.

    ``user_agent`` (str): Specify to replace the default user agent (peppol-py) sent on HTTP connections.

    ``mls_type`` (str): optional MLS_TYPE added to the SBDH. ``ALWAYS_SEND`` requests positive MLS responses (AP/AB)
                        as well as rejections (RE). ``FAILURE_ONLY`` requests only rejections.

    ``mls_to`` (str): optional MLS_TO added to the SBDH: the SPIS participant id that MLS responses should be
                      sent to. Must be your Main ID (``0242:000592``) or a Main ID with Use Case ID MLS
                      (``0242:000592-MLS.customer1``), registered for MLS in an SMP.

    Besides the statistics information, the returned dictionary contains what is needed to match an
    incoming MLS to this document:

    - ``sbdh_instance_identifier``: the SBDH InstanceIdentifier, referenced by the MLS.
    - ``as4_message_id``: the AS4 MessageId.
    - ``timestamp``: the AS4 MessageInfo/Timestamp, i.e. M1 for the MLS service level.

    ``duplicate`` is True if the receiver answered that it already has this AS4 message (phase4 ``EBMS:4001``).
    It is treated as delivered.

    Problems with this delivery raise :class:`SendPeppolError` with a ``code`` and ``temporary`` (worth retrying):

    - ``invalid-document``: the document is not well-formed, is already in an SBDH, or lacks the EndpointIDs,
      supplier country, CustomizationID or ProfileID. Not temporary.
    - ``not-found-in-smp``, ``dns-error``: the receiver or its endpoint for this document type could not be found.
    - ``invalid-receiver-certificate``: the certificate from the SMP is not a valid, unrevoked Peppol AP
      certificate. Not temporary.
    - ``server-error``: SMP, endpoint or revocation check (OCSP/CRL) failed or could not be reached.

    Invalid arguments (``sender_country``, ``mls_type``, ``mls_to``) raise ``ValueError``, and an unreadable
    ``keyfile`` or ``certfile`` raises the underlying exception: these are configuration errors that would
    affect every document.
    """
    # Invalid arguments are programming or configuration errors: ValueError
    validate_mls_options(mls_type, mls_to)
    if sender_country is not None:
        validate_sender_country(sender_country)

    # Problems with the document: SendPeppolError 'invalid-document'
    try:
        document_xml = etree.fromstring(document_content)
    except etree.XMLSyntaxError as e:
        raise invalid_document(f"The document is not well-formed XML: {e}")
    try:
        check_not_in_envelope(document_xml)
    except ValueError as e:
        raise invalid_document(str(e))

    if sender_id is None:
        sender_id = get_participant_id(document_xml, 'AccountingSupplierParty')
    if receiver_id is None:
        receiver_id = get_participant_id(document_xml, 'AccountingCustomerParty')
    if sender_country is None:
        sender_country = document_xml.findtext('./{*}AccountingSupplierParty/{*}Party/{*}PostalAddress/{*}Country/{*}IdentificationCode')
        sender_country = sender_country.strip() if sender_country else None
        try:
            validate_sender_country(sender_country)
        except ValueError as e:
            raise invalid_document(f"Supplier country: {e}")

    customization_id = document_xml.findtext('./{*}CustomizationID')
    if not customization_id or (document_type_version is None and ':' not in customization_id):
        raise invalid_document(f"CustomizationID is missing or has no version: {customization_id!r}")
    process_type = document_xml.findtext('./{*}ProfileID')
    if not process_type:
        raise invalid_document("ProfileID is missing")

    sender_end_user = None
    element = document_xml.find('./{*}AccountingSupplierParty/{*}Party/{*}PartyIdentification/{*}ID')
    if element is not None and element.text:
        scheme = element.get('schemeID')
        sender_end_user = f'{scheme}:{element.text}' if scheme else element.text

    document_type = get_document_type_from_ubl(document_xml, document_type_version=document_type_version)

    utc_timestamp = datetime.datetime.now(tz=datetime.timezone.utc).replace(microsecond=0).isoformat()

    instance_identifier = str(uuid.uuid4())
    message_id = generate_as4_message_id()

    document_content, document_xml = wrap_ubl_in_peppol_standard_business_document_header(
        document_xml, utc_timestamp, document_type, process_type, sender_id, sender_country, receiver_id,
        instance_identifier=instance_identifier, mls_type=mls_type, mls_to=mls_to)

    transport_profile, endpoint_url, receiver_cert = get_service_info_for_participant_from_smp(receiver_id, document_type, test_environment=test_environment, timeout=timeout, user_agent=user_agent)

    if not endpoint_url:
        raise make_sendpeppol_error("Endpoint URL not found", 'not-found-in-smp')

    if not receiver_cert:
        raise make_sendpeppol_error("Receiver certificate not found", 'not-found-in-smp')

    with open(certfile, 'rb') as sender_certfile_f:
        sender_cert = sender_certfile_f.read()
    service_provider_id = get_common_name_from_certificate(sender_cert)
    validate_mls_to_matches_service_provider(mls_to, service_provider_id)

    to_party_id = check_receiver_certificate(receiver_cert, test_environment)

    stats = {
        'timestamp': utc_timestamp,
        'receiver_common_name': to_party_id,
        'document_type': document_type,
        'process_type': process_type,
        'transport_profile': transport_profile,
        'sender_end_user': sender_end_user,
        'sender_country': sender_country,
        'sbdh_instance_identifier': instance_identifier,
        'as4_message_id': message_id,
    }

    body, headers = get_headers_and_body_for_posting_as4_document(document_content, document_xml, utc_timestamp, document_type, process_type, sender_id, receiver_id, to_party_id, keyfile, keyfile_password, sender_cert, receiver_cert, service_provider_id, message_id=message_id)

    if dryrun:
        return body, headers, stats

    stats['duplicate'] = post_edelivery_as4_document(endpoint_url, body, headers, timeout=timeout, user_agent=user_agent)

    return stats
