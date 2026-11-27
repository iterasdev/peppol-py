"""
Peppol Message Level Status (MLS) - parsing and validation of incoming MLS messages.

An MLS is a UBL ApplicationResponse sent by the receiving Access Point (C3)
back to the sending Access Point (C2). It references the original document
by its SBDH InstanceIdentifier, which ``send_peppol_document`` returns as
``sbdh_instance_identifier``.

Per the Peppol Service Provider Operational Guideline on MLS (6.3.3) an
erroneous MLS MUST NOT be rejected on the AS4 layer, so nothing here raises
on bad content: problems are returned in ``MLS.errors`` for the application
to log and follow up on with C3. The guideline also says that only the first
valid MLS for a business document counts (6.3.2) and that C2 must not resend
a document just because no MLS arrived (6.2). Both depend on the
application's own records.

Specifications: Peppol MLS 1.1.0, Schematron peppol-mls-1.0.1.
"""

import datetime
from dataclasses import dataclass, field
from typing import List, Optional

from lxml import etree

from .sender import SEAT_ID_PATTERN, SPIS_SCHEME
from .validation import validate_peppol_document

MLS_CUSTOMIZATION_ID = 'urn:peppol:edec:mls:1.0'
MLS_DOCUMENT_TYPE = 'urn:oasis:names:specification:ubl:schema:xsd:ApplicationResponse-2::ApplicationResponse##urn:peppol:edec:mls:1.0::2.1'
MLS_PROCESS_TYPE = 'urn:peppol:edec:mls'
# OpenPeppol peppol-mls-1.0.1.sch (the version referenced by MLS 1.1.0, as bundled in phax/peppol-commons
# peppol-mls/src/main/resources/external/schematron), compiled with SchXslt 1.9.5 using
# validation.convert_schematron_file_to_xsl_file
MLS_SCHEMATRON_XSLS = ['peppol-mls-1.0.1.xsl']

RESPONSE_CODES = {
    'AP': 'Message delivered towards C4 with confirmation',
    'AB': 'Message delivered towards C4 without confirmation',
    'RE': 'Message rejected or delivery towards C4 failed',
}

STATUS_REASON_CODES = {
    'BV': 'Business rule violation, fatal',
    'BW': 'Business rule violation, warning',
    'FD': 'Failure of delivery',
    'SV': 'Syntax violation',
}

APPLICATION_RESPONSE_NS = 'urn:oasis:names:specification:ubl:schema:xsd:ApplicationResponse-2'
CAC = '{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}'
CBC = '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}'
SBDH_NS = 'http://www.unece.org/cefact/namespaces/StandardBusinessDocumentHeader'

PARSER = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)


@dataclass
class MLSIssue:
    """One issue (cac:LineResponse/cac:Response) of an MLS."""
    location: Optional[str]
    """cbc:LineID: an XPath-like location in the original document, or 'NA'."""
    description: Optional[str]
    status_reason_code: Optional[str]
    """BV, BW, FD or SV, see STATUS_REASON_CODES."""


@dataclass
class MLS:
    """A parsed MLS. Fields are None when missing; check ``valid`` and ``errors``."""
    id: Optional[str]
    issue_date: Optional[str]
    issue_time: Optional[str]
    sender_id: Optional[str]
    """C3's Service Provider ID (cac:SenderParty/cbc:EndpointID), without the 0242 scheme."""
    receiver_id: Optional[str]
    """The MLS receiver (cac:ReceiverParty/cbc:EndpointID): our Main ID or the MLS_TO we sent."""
    response_code: Optional[str]
    """AP, AB or RE, see RESPONSE_CODES."""
    description: Optional[str]
    referenced_instance_identifier: Optional[str]
    """The SBDH InstanceIdentifier of the original document (``sbdh_instance_identifier`` from sending)."""
    issues: List[MLSIssue] = field(default_factory=list)
    errors: List[dict] = field(default_factory=list)
    """Validation errors as returned by ``validate_peppol_document``, plus checks the Schematron cannot do."""
    application_response: Optional[etree._Element] = field(default=None, repr=False)
    as4_message_id: Optional[str] = None
    """AS4 MessageId of the MLS transmission, when parsed from a received message."""
    received_timestamp: Optional[datetime.datetime] = None
    """M3: when the MLS was received, when parsed from a received message."""

    @property
    def valid(self) -> bool:
        return not self.errors

    @property
    def is_rejection(self) -> bool:
        """Only RE is a rejection (MLS 1.1.0 section 2.2)."""
        return self.response_code == 'RE'

    @property
    def is_positive(self) -> bool:
        return self.response_code in ('AP', 'AB')


def is_mls(received) -> bool:
    """True if a ``ReceivedAS4Message`` from ``handle_as4_request`` is an MLS."""
    return received.document_type == MLS_DOCUMENT_TYPE and received.process_type == MLS_PROCESS_TYPE


def error(code, text):
    return {'text': text, 'code': code, 'severity': 'fatal', 'test': None, 'location': None}


def find_application_response(document):
    """Accepts bytes or an element, either a Standard Business Document or a bare ApplicationResponse."""
    if isinstance(document, (bytes, str)):
        document = etree.fromstring(document.encode() if isinstance(document, str) else document, PARSER)

    if document.tag == f'{{{APPLICATION_RESPONSE_NS}}}ApplicationResponse':
        return document

    if document.tag == f'{{{SBDH_NS}}}StandardBusinessDocument':
        for child in document:
            if child.tag == f'{{{APPLICATION_RESPONSE_NS}}}ApplicationResponse':
                return child

    return None


def text(element, path):
    value = element.findtext(path)
    return value.strip() if value is not None else None


def parse_mls(document, validate: bool = True) -> MLS:
    """
    Parse an MLS. Never raises on bad content: problems are returned in ``MLS.errors``.

    ``document``: the MLS as bytes or an lxml element, either wrapped in an SBDH (as received) or a bare
    ApplicationResponse.

    ``validate`` (bool): validate against the bundled MLS Schematron.
    """
    try:
        application_response = find_application_response(document)
    except etree.XMLSyntaxError as e:
        return empty_mls([error('MLS-XML', f'Not a valid XML document: {e}')])

    if application_response is None:
        return empty_mls([error('MLS-ROOT', 'Not an MLS: no ubl:ApplicationResponse found')])

    ar = application_response
    document_response = ar.find(f'{CAC}DocumentResponse')
    dr = document_response if document_response is not None else etree.Element('missing')

    issues = []
    for line_response in dr.findall(f'{CAC}LineResponse'):
        location = text(line_response, f'{CAC}LineReference/{CBC}LineID')
        for response in line_response.findall(f'{CAC}Response'):
            issues.append(MLSIssue(
                location=location,
                description=text(response, f'{CBC}Description'),
                status_reason_code=text(response, f'{CAC}Status/{CBC}StatusReasonCode'),
            ))

    mls = MLS(
        id=text(ar, f'{CBC}ID'),
        issue_date=text(ar, f'{CBC}IssueDate'),
        issue_time=text(ar, f'{CBC}IssueTime'),
        sender_id=text(ar, f'{CAC}SenderParty/{CBC}EndpointID'),
        receiver_id=text(ar, f'{CAC}ReceiverParty/{CBC}EndpointID'),
        response_code=text(dr, f'{CAC}Response/{CBC}ResponseCode'),
        description=text(dr, f'{CAC}Response/{CBC}Description'),
        referenced_instance_identifier=text(dr, f'{CAC}DocumentReference/{CBC}ID'),
        issues=issues,
        application_response=ar,
    )

    # Elements the Schematron assumes are present because the UBL XSD requires them
    required = [
        ('MLS-ID', mls.id, 'cbc:ID'),
        ('MLS-ISSUEDATE', mls.issue_date, 'cbc:IssueDate'),
        ('MLS-DOCREF', mls.referenced_instance_identifier, 'cac:DocumentResponse/cac:DocumentReference/cbc:ID'),
    ]
    for code, value, path in required:
        if value is None:
            mls.errors.append(error(code, f'{path} MUST be present'))

    if validate:
        mls.errors.extend(validate_peppol_document(etree.tostring(ar), MLS_SCHEMATRON_XSLS))

    return mls


def empty_mls(errors):
    return MLS(id=None, issue_date=None, issue_time=None, sender_id=None, receiver_id=None, response_code=None,
               description=None, referenced_instance_identifier=None, errors=errors)


def main_id(service_provider_id):
    """'000592' from '000592', '000592-MLS.x' or a Seat ID like 'PDK000592'."""
    if service_provider_id is None:
        return None
    seat_id = SEAT_ID_PATTERN.fullmatch(service_provider_id)
    if seat_id:
        return seat_id['main_id']
    candidate = service_provider_id[:6]
    return candidate if candidate.isdigit() and len(candidate) == 6 else None


def parse_received_mls(received, our_common_name: Optional[str] = None, validate: bool = True) -> MLS:
    """
    Parse an MLS received with ``handle_as4_request`` (a ``ReceivedAS4Message``). Never raises on bad
    content.

    Besides the Schematron, this checks what needs the AS4 context:

    - OP-MLS-21: the MLS sender must be the SPID of C3, the Access Point that signed the transmission.
    - OP-MLS-22: the MLS receiver must start with our Main ID. Pass ``our_common_name`` (our AP
      certificate CN, e.g. 'PDK000592') to check it.

    The result carries ``as4_message_id`` and ``received_timestamp`` (M3).
    """
    mls = parse_mls(received.sbdh, validate=validate)
    mls.as4_message_id = received.message_id
    mls.received_timestamp = received.received_timestamp

    if not is_mls(received):
        mls.errors.append(error('MLS-DOCTYPE', f'Document type {received.document_type} / process {received.process_type} is not MLS'))

    # SPOG on MLS 9.1: the MLS SBDH sender and receiver are SPIS identifiers
    for name, participant in (('sender', received.original_sender), ('receiver', received.final_recipient)):
        if not participant.startswith(SPIS_SCHEME + ':'):
            mls.errors.append(error('MLS-SBDH', f'SBDH {name} {participant} is not a {SPIS_SCHEME} Service Provider ID'))

    sender_main_id = main_id(mls.sender_id)
    c3_main_id = main_id(received.sender_common_name)
    if sender_main_id and c3_main_id and sender_main_id != c3_main_id:
        mls.errors.append(error('OP-MLS-21', f'MLS sender {mls.sender_id} is not the sending Access Point {received.sender_common_name}'))

    our_main_id = main_id(our_common_name)
    receiver_main_id = main_id(mls.receiver_id)
    if our_main_id and receiver_main_id and receiver_main_id != our_main_id:
        mls.errors.append(error('OP-MLS-22', f'MLS receiver {mls.receiver_id} does not start with our Main ID {our_main_id}'))

    return mls
