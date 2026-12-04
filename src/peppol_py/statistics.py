from typing import List

from lxml import etree
from lxml.builder import ElementMaker

from .exception import SendPeppolError, make_sendpeppol_error
from .validation import validate_peppol_document
from .sender import send_peppol_document, get_common_name_from_certificate

PEPPOL_ORGANIZATION_ID_TYPES = {
    # https://docs.peppol.eu/edelivery/codelists/v9.3/Peppol%20Code%20Lists%20-%20Participant%20identifier%20schemes%20v9.3.json
    # Backwards-compatibility additions
    'EAN': '0088',  # official name: GLN
    'DK:CVR': '0184',  # official name: DK:DIGST
    'NO:ORGNR': '0192',  # official name: NO:ORG
    'IS:KT': '0196',  # official name: IS:KTNR
    # Official list
    'FR:SIRENE': '0002',
    'SE:ORGNR': '0007',
    'FR:SIRET': '0009',
    'DUNS': '0060',
    'GLN': '0088',
    'DK:P': '0096',
    'IT:FTI': '0097',
    'NL:KVK': '0106',
    'EU:NAL': '0130',
    'IT:SIA': '0135',
    'IT:SECETI': '0142',
    'AU:ABN': '0151',
    'CH:UIDB': '0183',
    'DK:DIGST': '0184',
    'JP:SST': '0188',
    'NL:OINO': '0190',
    'EE:CC': '0191',
    'NO:ORG': '0192',
    'UBLBE': '0193',
    'SG:UEN': '0195',
    'IS:KTNR': '0196',
    'DK:ERST': '0198',
    'LEI': '0199',
    'LT:LEC': '0200',
    'IT:CUUO': '0201',
    'DE:LWID': '0204',
    'IT:COD': '0205',
    'BE:EN': '0208',
    'GS1': '0209',
    'IT:CFI': '0210',
    'IT:IVA': '0211',
    'FI:OVT2': '0216',
    'LV:URN': '0218',
    'JP:IIN': '0221',
    'FR:CTC': '0225',
    'MY:EIF': '0230',
    'AE:TIN': '0235',
    'LU:MAT': '0240',
    'SPIS': '0242',
    'HU:VAT': '9910',
    'EU:REID': '9913',
    'AT:VAT': '9914',
    'AT:GOV': '9915',
    'IBAN': '9918',
    'AT:KUR': '9919',
    'ES:VAT': '9920',
    'AD:VAT': '9922',
    'AL:VAT': '9923',
    'BA:VAT': '9924',
    'BE:VAT': '9925',
    'BG:VAT': '9926',
    'CH:VAT': '9927',
    'CY:VAT': '9928',
    'CZ:VAT': '9929',
    'DE:VAT': '9930',
    'EE:VAT': '9931',
    'GB:VAT': '9932',
    'GR:VAT': '9933',
    'HR:VAT': '9934',
    'IE:VAT': '9935',
    'LI:VAT': '9936',
    'LT:VAT': '9937',
    'LU:VAT': '9938',
    'LV:VAT': '9939',
    'MC:VAT': '9940',
    'ME:VAT': '9941',
    'MK:VAT': '9942',
    'MT:VAT': '9943',
    'NL:VAT': '9944',
    'PL:VAT': '9945',
    'PT:VAT': '9946',
    'RO:VAT': '9947',
    'RS:VAT': '9948',
    'SI:VAT': '9949',
    'SK:VAT': '9950',
    'SM:VAT': '9951',
    'TR:VAT': '9952',
    'VA:VAT': '9953',
    'FR:VAT': '9957',
    'US:EIN': '9959',
}
PEPPOL_REVERSED_ORGANIZATION_ID_TYPES = {v: k for k, v in PEPPOL_ORGANIZATION_ID_TYPES.items()}

PEPPOL_END_USER_STATISTICS_SCHEMATRON_XSLS = ['peppol-end-user-statistics-reporting-1.1.4.xsl']
PEPPOL_TRANSACTION_STATISTICS_SCHEMATRON_XSLS = ['peppol-transaction-statistics-reporting-1.0.4.xsl']

def skip_none_kwargs(kwargs):
    return {k: v for k, v in kwargs.items() if v is not None}

def clean_organization_id(organization_id, organization_id_type):
    if organization_id_type in PEPPOL_REVERSED_ORGANIZATION_ID_TYPES:
        scheme_id = organization_id_type
    else:
        scheme_id = PEPPOL_ORGANIZATION_ID_TYPES.get(organization_id_type)
    return scheme_id, organization_id

def generate_organization_id(E, ns, id_name, organization_id, organization_id_type):
    scheme_id, org_id = clean_organization_id(organization_id, organization_id_type)

    return E(ns("cbc", id_name), org_id, **skip_none_kwargs({'schemeID': scheme_id}))

def generate_common_name(certfile):
    with open(certfile, 'rb') as sender_certfile_f:
        sender_cert = sender_certfile_f.read()
    return get_common_name_from_certificate(sender_cert)

def generate_peppol_statistics_header(E, from_date, to_date, sender_common_name):
    return E('Header',
             E('ReportPeriod',
               E('StartDate', from_date.isoformat()),
               E('EndDate', to_date.isoformat())),
             E('ReporterID', sender_common_name, schemeID='CertSubjectCN'))

def merge_keys(*dicts):
    seen = {}
    for d in dicts:
        for k in d:
            seen.setdefault(k, None)
    return list(seen)

def render_peppol_end_user_statistics_xml(stats, sender_common_name):
    E = ElementMaker()

    xml = E('EndUserStatisticsReport',
            E('CustomizationID', 'urn:fdc:peppol.eu:edec:trns:end-user-statistics-report:1.1'),
            E('ProfileID', 'urn:fdc:peppol.eu:edec:bis:reporting:1.0'),
            generate_peppol_statistics_header(E, stats['from_date'], stats['to_date'], sender_common_name),
            xmlns='urn:fdc:peppol:end-user-statistics-report:1.1')

    def generate_senders_and_receivers(s, r):
        return [E('SendingEndUsers', str(len(s))),
                E('ReceivingEndUsers', str(len(r))),
                E('SendingOrReceivingEndUsers', str(len(s | r)))]

    xml.append(E('FullSet',
                 *generate_senders_and_receivers(stats.get('senders', set()), stats.get('receivers', set()))
                 ))

    def subsets(name):
        senders = stats.get('senders_by_' + name, {})
        receivers = stats.get('receivers_by_' + name, {})
        for key in merge_keys(senders, receivers):
            s = senders.get(key, set())
            r = receivers.get(key, set())
            # BR-EUSR-21: subsets without any end user MUST NOT be emitted
            if s or r:
                yield key, generate_senders_and_receivers(s, r)

    for country_code, counts in subsets('country'):
        xml.append(E('Subset',
                     E('Key', country_code, metaSchemeID="CC", schemeID="EndUserCountry"),
                     *counts,
                     type='PerEUC'))

    for (document_type, country_code), counts in subsets('document_type_country'):
        xml.append(E('Subset',
                     E('Key', document_type, metaSchemeID="DT", schemeID="busdox-docid-qns"),
                     E('Key', country_code, metaSchemeID="CC", schemeID="EndUserCountry"),
                     *counts,
                     type='PerDT-EUC'))

    for (document_type, process_type), counts in subsets('document_type_process_type'):
        xml.append(E('Subset',
                     E('Key', document_type, metaSchemeID="DT", schemeID="busdox-docid-qns"),
                     E('Key', process_type, metaSchemeID="PR", schemeID="cenbii-procid-ubl"),
                     *counts,
                     type='PerDT-PR'))

    for (document_type, process_type, country_code), counts in subsets('document_type_process_type_country'):
        xml.append(E('Subset',
                     E('Key', document_type, metaSchemeID="DT", schemeID="busdox-docid-qns"),
                     E('Key', process_type, metaSchemeID="PR", schemeID="cenbii-procid-ubl"),
                     E('Key', country_code, metaSchemeID="CC", schemeID="EndUserCountry"),
                     *counts,
                     type='PerDT-PR-EUC'))

    return etree.tostring(xml, xml_declaration=True, encoding='UTF-8', method='xml')


def render_peppol_transaction_statistics_xml(stats, sender_common_name):
    E = ElementMaker()

    xml = E('TransactionStatisticsReport',
            E('CustomizationID', 'urn:fdc:peppol.eu:edec:trns:transaction-statistics-reporting:1.0'),
            E('ProfileID', 'urn:fdc:peppol.eu:edec:bis:reporting:1.0'),
            generate_peppol_statistics_header(E, stats['from_date'], stats['to_date'], sender_common_name),
            xmlns='urn:fdc:peppol:transaction-statistics-report:1.0')

    def counts(incoming, outgoing):
        return [E('Incoming', str(incoming)), E('Outgoing', str(outgoing))]

    def subtotals(incoming_name, outgoing_name):
        incoming = stats.get(incoming_name, {})
        outgoing = stats.get(outgoing_name, {})
        for key in merge_keys(incoming, outgoing):
            yield key, counts(incoming.get(key, 0), outgoing.get(key, 0))

    xml.append(E('Total', *counts(stats.get('incoming', 0), stats.get('outgoing', 0))))

    for transport_profile, c in subtotals('incoming_by_transport_profile', 'outgoing_by_transport_profile'):
        xml.append(E('Subtotal',
                     E('Key', transport_profile, metaSchemeID="TP", schemeID="Peppol"),
                     *c,
                     type='PerTP'))

    # The SP key is the other Service Provider: C2 for incoming, C3 for outgoing (TSR 3.3.2)
    for (common_name, document_type, process_type), c in subtotals(
            'incoming_by_sender_common_name_document_type_process_type',
            'outgoing_by_receiver_common_name_document_type_process_type'):
        xml.append(E('Subtotal',
                     E('Key', common_name, metaSchemeID="SP", schemeID="CertSubjectCN"),
                     E('Key', document_type, metaSchemeID="DT", schemeID="busdox-docid-qns"),
                     E('Key', process_type, metaSchemeID="PR", schemeID="cenbii-procid-ubl"),
                     *c,
                     type='PerSP-DT-PR'))

    # Only the receiving SP knows both countries, so this subtotal only counts incoming (TSR 3.3.3)
    for (common_name, document_type, process_type, sender_country, receiver_country), incoming in stats.get(
            'incoming_by_sender_common_name_document_type_process_type_countries', {}).items():
        xml.append(E('Subtotal',
                     E('Key', common_name, metaSchemeID="SP", schemeID="CertSubjectCN"),
                     E('Key', document_type, metaSchemeID="DT", schemeID="busdox-docid-qns"),
                     E('Key', process_type, metaSchemeID="PR", schemeID="cenbii-procid-ubl"),
                     E('Key', sender_country, metaSchemeID="CC", schemeID="SenderCountry"),
                     E('Key', receiver_country, metaSchemeID="CC", schemeID="ReceiverCountry"),
                     *counts(incoming, 0),
                     type='PerSP-DT-PR-CC'))

    return etree.tostring(xml, xml_declaration=True, encoding='UTF-8', method='xml')

def send_peppol_statistics(
    aggr_stats: dict,
    our_endpoint: dict,
    keyfile: str,
    password: str,
    certfile: str,
    test_environment: bool,
    receiver_id: str='9925:BE0848934496',
    mls_type: str=None,
    mls_to: str=None,
) -> List[dict]:
    """
    Send peppol statistics to the required reporting endpoint.

    ``aggr_stats`` (dict) should look like this. Keys for a direction you have no messages for may be left out.
    ```
    document_type = 'urn:oasis:names:specification:ubl:schema:xsd:Invoice-2::Invoice##urn:cen.eu:en16931:2017#compliant#urn:fdc:peppol.eu:2017:poacc:billing:3.0::2.1',
    process_type = 'urn:fdc:peppol.eu:2017:poacc:billing:01:1.0'
    transport_profile = 'peppol-transport-as4-v2_0'
    sender_country = 'DK'
    receiver_common_name = 'PNO000063'
    aggr_stats = {
      'from_date': <DATETIME>,
      'to_date': <DATETIME>,

      # Transaction statistics (TSR), counting MLS messages too
      'outgoing': <NUM>,
      'outgoing_by_transport_profile': { transport_profile: <NUM> },
      'outgoing_by_receiver_common_name_document_type_process_type': { (receiver_common_name, document_type, process_type): <NUM> },
      'incoming': <NUM>,
      'incoming_by_transport_profile': { transport_profile: <NUM> },
      'incoming_by_sender_common_name_document_type_process_type': { (sender_common_name, document_type, process_type): <NUM> },
      'incoming_by_sender_common_name_document_type_process_type_countries': { (sender_common_name, document_type, process_type, sender_country, receiver_country): <NUM> },

      # End user statistics (EUSR), NOT counting MLS messages
      'senders': <SET_OF_IDS>,
      'senders_by_country': { sender_country: <SET_OF_IDS> },
      'senders_by_document_type_country': { (document_type, country): <SET_OF_IDS> },
      'senders_by_document_type_process_type': { (document_type, process_type): <SET_OF_IDS> },
      'senders_by_document_type_process_type_country': { (document_type, process_type, sender_country): <SET_OF_IDS> },
      'receivers': <SET_OF_IDS>,
      'receivers_by_country': { receiver_country: <SET_OF_IDS> },
      'receivers_by_document_type_country': { (document_type, country): <SET_OF_IDS> },
      'receivers_by_document_type_process_type': { (document_type, process_type): <SET_OF_IDS> },
      'receivers_by_document_type_process_type_country': { (document_type, process_type, receiver_country): <SET_OF_IDS> },
    }
    ```

    The outgoing values come from the ``send_peppol_document`` results. The incoming values come from the
    ``ReceivedAS4Message`` objects of ``handle_as4_request``: ``sender_common_name``, ``document_type``,
    ``process_type``, ``transport_profile`` and ``country_c1``. Count only production messages that got an AS4
    Receipt, and do not count the statistics reports themselves.

    Every incoming message must also be counted in the ``..._countries`` subtotal (the sum must match
    ``incoming``, BR-TSR-23). ``sender_country`` is ``country_c1``. ``receiver_country`` is the country of C4,
    which only your application knows.

    MLS messages are counted in the transaction statistics, as a separate document type, but not in the end user
    statistics (SPOG on MLS 10). For a received MLS, ``sender_country`` is ``country_c1`` (the country of C3) and
    ``receiver_country`` is your own country (SPOG on MLS 10.1). The MLS answers to your statistics reports are
    counted as incoming in the next report.

    ``our_endpoint`` (dict) should look like this: ``{ "id": "PDK000592", "type": "DK:P", "country": "DK" }``

    ``keyfile`` (str): the path to the private key of the sender.

    ``password`` (str): the password for the private key of the sender.

    ``certfile`` (str): the path to the public key of the sender.

    ``test_environment`` (bool): use test SML servers?

    ``receiver_id`` (str): Receiver participant, defaults to the OpenPeppol organization

    ``mls_type``, ``mls_to``: see ``send_peppol_document``. The Peppol Reporting AP answers reports with MLS messages.

    Returns the ``send_peppol_document`` result for each report, including the ids needed to match an MLS.

    Raises :class:`SendPeppolError` with code ``validation`` if a report fails Schematron validation. Nothing
    is sent then. The errors are in its ``validation_errors`` and the report in its ``document``.

    If sending a report fails, the other is still sent, and then the (first) ``SendPeppolError`` is raised.
    Its ``results`` holds the ``send_peppol_document`` results of the reports that were sent.
    """
    sender_common_name = generate_common_name(certfile)
    end_user_xml = render_peppol_end_user_statistics_xml(aggr_stats, sender_common_name)
    transaction_xml = render_peppol_transaction_statistics_xml(aggr_stats, sender_common_name)

    sender_id_element = generate_organization_id(ElementMaker(), lambda shorthand, tag: tag, "EndpointID", our_endpoint['id'], our_endpoint['type'])
    sender_id = sender_id_element.get('schemeID') + ':' + sender_id_element.text

    reports = [(end_user_xml, PEPPOL_END_USER_STATISTICS_SCHEMATRON_XSLS), (transaction_xml, PEPPOL_TRANSACTION_STATISTICS_SCHEMATRON_XSLS)]

    # Validate both reports before sending either, so a validation error never leaves one sent
    for xml, schematron_xsls in reports:
        errors = validate_peppol_document(xml, schematron_xsls)
        if errors:
            raise make_sendpeppol_error(f'Schematron validation failed with {len(errors)} errors.', 'validation', False,
                                        validation_errors=errors, document=xml)

    results = []
    failure = None
    for xml, _ in reports:
        try:
            results.append(
                send_peppol_document(
                    xml, keyfile, password, certfile, sender_id=sender_id, receiver_id=receiver_id, sender_country=our_endpoint['country'], test_environment=test_environment, timeout=20,
                    mls_type=mls_type, mls_to=mls_to,
                )
            )
        except SendPeppolError as ex:
            if failure is None:
                failure = ex
    if failure:
        failure.results = results
        raise failure
    return results
