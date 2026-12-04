"""
Tests for statistics XML generation and Schematron validation.
"""
import datetime

import pytest
from lxml import etree

from peppol_py import validate_peppol_document
from peppol_py.statistics import (
    PEPPOL_END_USER_STATISTICS_SCHEMATRON_XSLS,
    PEPPOL_TRANSACTION_STATISTICS_SCHEMATRON_XSLS,
    render_peppol_end_user_statistics_xml,
    render_peppol_transaction_statistics_xml,
)

INVOICE_TYPE = (
    'urn:oasis:names:specification:ubl:schema:xsd:Invoice-2'
    '::Invoice##urn:cen.eu:en16931:2017#compliant'
    '#urn:fdc:peppol.eu:2017:poacc:billing:3.0::2.1'
)
CREDIT_NOTE_TYPE = (
    'urn:oasis:names:specification:ubl:schema:xsd:CreditNote-2'
    '::CreditNote##urn:cen.eu:en16931:2017#compliant'
    '#urn:fdc:peppol.eu:2017:poacc:billing:3.0::2.1'
)
PROCESS_TYPE = 'urn:fdc:peppol.eu:2017:poacc:billing:01:1.0'
TRANSPORT_PROFILE = 'peppol-transport-as4-v2_0'
SENDER_COMMON_NAME = 'PDK000592'
RECEIVER_COMMON_NAME = 'PDK000000'

FROM_DATE = datetime.date(2025, 1, 1)
TO_DATE = datetime.date(2025, 1, 31)

DELIVERIES = [
    ('TESTSENDER1', INVOICE_TYPE, 'DK'),
    ('TESTSENDER2', INVOICE_TYPE, 'DK'),
    ('TESTSENDER2', CREDIT_NOTE_TYPE, 'DK'),
    ('TESTSENDER3', INVOICE_TYPE, 'NO'),
]


def build_aggr_stats(deliveries):
    senders = set()
    senders_by_country = {}
    senders_by_document_type_country = {}
    senders_by_document_type_process_type = {}
    senders_by_document_type_process_type_country = {}
    outgoing = 0
    outgoing_by_transport_profile = {}
    outgoing_by_rcn_dt_pt = {}

    for sender_end_user, document_type, sender_country in deliveries:
        senders.add(sender_end_user)
        senders_by_country.setdefault(sender_country, set()).add(sender_end_user)
        senders_by_document_type_country.setdefault(
            (document_type, sender_country), set()
        ).add(sender_end_user)
        senders_by_document_type_process_type.setdefault(
            (document_type, PROCESS_TYPE), set()
        ).add(sender_end_user)
        senders_by_document_type_process_type_country.setdefault(
            (document_type, PROCESS_TYPE, sender_country), set()
        ).add(sender_end_user)
        outgoing += 1
        outgoing_by_transport_profile[TRANSPORT_PROFILE] = (
            outgoing_by_transport_profile.get(TRANSPORT_PROFILE, 0) + 1
        )
        key = (RECEIVER_COMMON_NAME, document_type, PROCESS_TYPE)
        outgoing_by_rcn_dt_pt[key] = outgoing_by_rcn_dt_pt.get(key, 0) + 1

    return {
        'from_date': FROM_DATE,
        'to_date': TO_DATE,
        'outgoing': outgoing,
        'outgoing_by_transport_profile': outgoing_by_transport_profile,
        'outgoing_by_receiver_common_name_document_type_process_type': outgoing_by_rcn_dt_pt,
        'senders': senders,
        'senders_by_country': senders_by_country,
        'senders_by_document_type_country': senders_by_document_type_country,
        'senders_by_document_type_process_type': senders_by_document_type_process_type,
        'senders_by_document_type_process_type_country': senders_by_document_type_process_type_country,
    }


@pytest.fixture
def aggr_stats():
    return build_aggr_stats(DELIVERIES)


# --- end-user statistics -----------------------------------------------------

def test_end_user_statistics_passes_schematron(aggr_stats):
    xml = render_peppol_end_user_statistics_xml(aggr_stats, SENDER_COMMON_NAME)
    errors = validate_peppol_document(xml, PEPPOL_END_USER_STATISTICS_SCHEMATRON_XSLS)
    assert errors == []


def test_end_user_statistics_header(aggr_stats):
    xml = render_peppol_end_user_statistics_xml(aggr_stats, SENDER_COMMON_NAME)
    parsed = etree.fromstring(xml)

    assert parsed.findtext('.//{*}Header/{*}ReportPeriod/{*}StartDate') == FROM_DATE.isoformat()
    assert parsed.findtext('.//{*}Header/{*}ReportPeriod/{*}EndDate') == TO_DATE.isoformat()
    assert parsed.findtext('.//{*}Header/{*}ReporterID') == SENDER_COMMON_NAME


def test_end_user_statistics_full_set(aggr_stats):
    xml = render_peppol_end_user_statistics_xml(aggr_stats, SENDER_COMMON_NAME)
    parsed = etree.fromstring(xml)

    full_set = parsed.find('.//{*}FullSet')
    assert full_set.findtext('{*}SendingEndUsers') == '3'
    assert full_set.findtext('{*}ReceivingEndUsers') == '0'
    assert full_set.findtext('{*}SendingOrReceivingEndUsers') == '3'


def test_end_user_statistics_per_dt_euc(aggr_stats):
    xml = render_peppol_end_user_statistics_xml(aggr_stats, SENDER_COMMON_NAME)
    parsed = etree.fromstring(xml)

    per_dt_euc = {
        (
            e.findtext('{*}Key[@schemeID="busdox-docid-qns"]'),
            e.findtext('{*}Key[@schemeID="EndUserCountry"]'),
        ): e
        for e in parsed.findall('.//{*}Subset[@type="PerDT-EUC"]')
    }

    assert per_dt_euc[(INVOICE_TYPE, 'DK')].findtext('{*}SendingEndUsers') == '2'
    assert per_dt_euc[(INVOICE_TYPE, 'NO')].findtext('{*}SendingEndUsers') == '1'
    assert per_dt_euc[(CREDIT_NOTE_TYPE, 'DK')].findtext('{*}SendingEndUsers') == '1'


def test_end_user_statistics_per_dt_pr(aggr_stats):
    xml = render_peppol_end_user_statistics_xml(aggr_stats, SENDER_COMMON_NAME)
    parsed = etree.fromstring(xml)

    per_dt_pr = {
        e.findtext('{*}Key[@schemeID="busdox-docid-qns"]'): e
        for e in parsed.findall('.//{*}Subset[@type="PerDT-PR"]')
    }

    assert per_dt_pr[INVOICE_TYPE].findtext('{*}SendingEndUsers') == '3'
    assert per_dt_pr[CREDIT_NOTE_TYPE].findtext('{*}SendingEndUsers') == '1'


# --- transaction statistics --------------------------------------------------

def test_transaction_statistics_passes_schematron(aggr_stats):
    xml = render_peppol_transaction_statistics_xml(aggr_stats, SENDER_COMMON_NAME)
    errors = validate_peppol_document(xml, PEPPOL_TRANSACTION_STATISTICS_SCHEMATRON_XSLS)
    assert errors == []


def test_transaction_statistics_total(aggr_stats):
    xml = render_peppol_transaction_statistics_xml(aggr_stats, SENDER_COMMON_NAME)
    parsed = etree.fromstring(xml)

    total = parsed.find('.//{*}Total')
    assert total.findtext('{*}Incoming') == '0'
    assert total.findtext('{*}Outgoing') == '4'


def test_transaction_statistics_per_tp(aggr_stats):
    xml = render_peppol_transaction_statistics_xml(aggr_stats, SENDER_COMMON_NAME)
    parsed = etree.fromstring(xml)

    per_tp = parsed.find('.//{*}Subtotal[@type="PerTP"]')
    assert per_tp.findtext('{*}Outgoing') == '4'


def test_transaction_statistics_per_sp_dt_pr(aggr_stats):
    xml = render_peppol_transaction_statistics_xml(aggr_stats, SENDER_COMMON_NAME)
    parsed = etree.fromstring(xml)

    per_sp_dt_pr = {
        e.findtext('{*}Key[@schemeID="busdox-docid-qns"]'): e
        for e in parsed.findall('.//{*}Subtotal[@type="PerSP-DT-PR"]')
    }

    assert per_sp_dt_pr[INVOICE_TYPE].findtext('{*}Outgoing') == '3'
    assert per_sp_dt_pr[CREDIT_NOTE_TYPE].findtext('{*}Outgoing') == '1'


def test_send_statistics_passes_mls_options_and_returns_send_results(aggr_stats):
    from unittest.mock import patch
    from peppol_py.statistics import send_peppol_statistics

    send_results = [{'sbdh_instance_identifier': 'eusr-id'}, {'sbdh_instance_identifier': 'tsr-id'}]
    with patch('peppol_py.statistics.generate_common_name', return_value=SENDER_COMMON_NAME), \
         patch('peppol_py.statistics.send_peppol_document', side_effect=send_results) as send:
        results = send_peppol_statistics(
            aggr_stats, {'id': 'PDK000592', 'type': 'DK:P', 'country': 'DK'},
            'key.pem', '', 'cert.pem', test_environment=True,
            mls_type='ALWAYS_SEND', mls_to='0242:000592-MLS.reporting',
        )

    assert results == send_results
    assert send.call_count == 2
    for call in send.call_args_list:
        assert call.kwargs['mls_type'] == 'ALWAYS_SEND'
        assert call.kwargs['mls_to'] == '0242:000592-MLS.reporting'


def test_send_statistics_sends_both_reports_and_raises_failure_with_results(aggr_stats):
    from unittest.mock import patch
    from peppol_py import SendPeppolError
    from peppol_py.exception import make_sendpeppol_error
    from peppol_py.statistics import send_peppol_statistics

    failure = make_sendpeppol_error('Endpoint error', 'server-error', temporary=True)
    sent = {'sbdh_instance_identifier': 'tsr-id'}
    with patch('peppol_py.statistics.generate_common_name', return_value=SENDER_COMMON_NAME), \
         patch('peppol_py.statistics.send_peppol_document', side_effect=[failure, sent]) as send:
        with pytest.raises(SendPeppolError) as exc_info:
            send_peppol_statistics(aggr_stats, {'id': 'PDK000592', 'type': 'DK:P', 'country': 'DK'},
                                   'key.pem', '', 'cert.pem', test_environment=True)

    assert exc_info.value is failure
    assert send.call_count == 2
    # The report that was sent is not lost: its ids are needed to match the MLS
    assert exc_info.value.results == [sent]


def test_send_statistics_sends_nothing_if_a_report_is_invalid(aggr_stats):
    from unittest.mock import patch
    from peppol_py import SendPeppolError
    from peppol_py.statistics import send_peppol_statistics

    # Only the second report (the transaction statistics) is invalid
    errors = [{'text': 'Bad report', 'code': 'BR-TSR-01', 'severity': 'fatal'}]
    with patch('peppol_py.statistics.generate_common_name', return_value=SENDER_COMMON_NAME), \
         patch('peppol_py.statistics.validate_peppol_document', side_effect=[[], errors]), \
         patch('peppol_py.statistics.send_peppol_document') as send:
        with pytest.raises(SendPeppolError) as exc_info:
            send_peppol_statistics(aggr_stats, {'id': 'PDK000592', 'type': 'DK:P', 'country': 'DK'},
                                   'key.pem', '', 'cert.pem', test_environment=True)

    assert exc_info.value.code == 'validation'
    assert exc_info.value.validation_errors == errors
    assert b'TransactionStatisticsReport' in exc_info.value.document
    send.assert_not_called()


# --- incoming messages -------------------------------------------------------

MLS_TYPE = (
    'urn:oasis:names:specification:ubl:schema:xsd:ApplicationResponse-2'
    '::ApplicationResponse##urn:peppol:edec:mls:1.0::2.1'
)
MLS_PROCESS_TYPE = 'urn:peppol:edec:mls'
OTHER_SP_COMMON_NAME = 'PSE000111'
OUR_COUNTRY = 'DK'

# (sending SP, receiving end user (None for MLS), document type, process type, COUNTRY_C1, C4 country)
RECEPTIONS = [
    # MLS for three of our four deliveries, from C3 in Norway. No end user, and the receiver country is our own.
    (RECEIVER_COMMON_NAME, None, MLS_TYPE, MLS_PROCESS_TYPE, 'NO', OUR_COUNTRY),
    (RECEIVER_COMMON_NAME, None, MLS_TYPE, MLS_PROCESS_TYPE, 'NO', OUR_COUNTRY),
    (RECEIVER_COMMON_NAME, None, MLS_TYPE, MLS_PROCESS_TYPE, 'NO', OUR_COUNTRY),
    # Invoices from Sweden to our end users. TESTSENDER1 both sends and receives.
    (OTHER_SP_COMMON_NAME, 'TESTSENDER1', INVOICE_TYPE, PROCESS_TYPE, 'SE', 'DK'),
    (OTHER_SP_COMMON_NAME, 'TESTRECEIVER1', INVOICE_TYPE, PROCESS_TYPE, 'SE', 'DK'),
]


def add_receptions(stats, receptions):
    """Aggregate received messages like an application would, from ReceivedAS4Message fields."""
    from collections import Counter, defaultdict

    stats['incoming'] = len(receptions)
    stats['incoming_by_transport_profile'] = Counter()
    stats['incoming_by_sender_common_name_document_type_process_type'] = Counter()
    stats['incoming_by_sender_common_name_document_type_process_type_countries'] = Counter()
    stats['receivers'] = set()
    for name in ('country', 'document_type_country', 'document_type_process_type', 'document_type_process_type_country'):
        stats['receivers_by_' + name] = defaultdict(set)

    for sp, end_user, document_type, process_type, country_c1, receiver_country in receptions:
        stats['incoming_by_transport_profile'][TRANSPORT_PROFILE] += 1
        stats['incoming_by_sender_common_name_document_type_process_type'][sp, document_type, process_type] += 1
        stats['incoming_by_sender_common_name_document_type_process_type_countries'][
            sp, document_type, process_type, country_c1, receiver_country] += 1
        if end_user is None:
            continue  # MLS is not counted in the end user statistics
        stats['receivers'].add(end_user)
        stats['receivers_by_country'][receiver_country].add(end_user)
        stats['receivers_by_document_type_country'][document_type, receiver_country].add(end_user)
        stats['receivers_by_document_type_process_type'][document_type, process_type].add(end_user)
        stats['receivers_by_document_type_process_type_country'][document_type, process_type, receiver_country].add(end_user)
    return stats


@pytest.fixture
def aggr_stats_with_incoming():
    return add_receptions(build_aggr_stats(DELIVERIES), RECEPTIONS)


def subsets_by_keys(parsed, subset_type):
    return {
        tuple(k.text for k in e.findall('{*}Key')): e
        for e in parsed.findall(f'.//{{*}}Subset[@type="{subset_type}"]')
    }


def subtotals_by_keys(parsed, subtotal_type):
    return {
        tuple(k.text for k in e.findall('{*}Key')): (e.findtext('{*}Incoming'), e.findtext('{*}Outgoing'))
        for e in parsed.findall(f'.//{{*}}Subtotal[@type="{subtotal_type}"]')
    }


def end_users(subset):
    return tuple(subset.findtext('{*}' + n) for n in ('SendingEndUsers', 'ReceivingEndUsers', 'SendingOrReceivingEndUsers'))


def test_end_user_statistics_with_incoming_passes_schematron(aggr_stats_with_incoming):
    xml = render_peppol_end_user_statistics_xml(aggr_stats_with_incoming, SENDER_COMMON_NAME)
    assert validate_peppol_document(xml, PEPPOL_END_USER_STATISTICS_SCHEMATRON_XSLS) == []


def test_transaction_statistics_with_incoming_passes_schematron(aggr_stats_with_incoming):
    xml = render_peppol_transaction_statistics_xml(aggr_stats_with_incoming, SENDER_COMMON_NAME)
    assert validate_peppol_document(xml, PEPPOL_TRANSACTION_STATISTICS_SCHEMATRON_XSLS) == []


def test_end_user_statistics_counts_receivers_in_full_set(aggr_stats_with_incoming):
    parsed = etree.fromstring(render_peppol_end_user_statistics_xml(aggr_stats_with_incoming, SENDER_COMMON_NAME))
    assert end_users(parsed.find('.//{*}FullSet')) == ('3', '2', '4')


def test_end_user_statistics_counts_receivers_in_every_subset(aggr_stats_with_incoming):
    parsed = etree.fromstring(render_peppol_end_user_statistics_xml(aggr_stats_with_incoming, SENDER_COMMON_NAME))

    assert end_users(subsets_by_keys(parsed, 'PerEUC')['DK',]) == ('2', '2', '3')
    assert end_users(subsets_by_keys(parsed, 'PerDT-EUC')[INVOICE_TYPE, 'DK']) == ('2', '2', '3')
    assert end_users(subsets_by_keys(parsed, 'PerDT-PR')[INVOICE_TYPE, PROCESS_TYPE]) == ('3', '2', '4')
    assert end_users(subsets_by_keys(parsed, 'PerDT-PR-EUC')[INVOICE_TYPE, PROCESS_TYPE, 'DK']) == ('2', '2', '3')


def test_end_user_statistics_excludes_mls(aggr_stats_with_incoming):
    xml = render_peppol_end_user_statistics_xml(aggr_stats_with_incoming, SENDER_COMMON_NAME)
    assert MLS_TYPE.encode() not in xml


def test_end_user_statistics_omits_empty_subsets(aggr_stats_with_incoming):
    # BR-EUSR-21: a subset without any end user MUST NOT be emitted
    aggr_stats_with_incoming['receivers_by_country']['FI'] = set()
    aggr_stats_with_incoming['senders_by_country']['FI'] = set()
    parsed = etree.fromstring(render_peppol_end_user_statistics_xml(aggr_stats_with_incoming, SENDER_COMMON_NAME))
    assert ('FI',) not in subsets_by_keys(parsed, 'PerEUC')


def test_transaction_statistics_counts_incoming_total_and_per_tp(aggr_stats_with_incoming):
    parsed = etree.fromstring(render_peppol_transaction_statistics_xml(aggr_stats_with_incoming, SENDER_COMMON_NAME))

    total = parsed.find('.//{*}Total')
    assert (total.findtext('{*}Incoming'), total.findtext('{*}Outgoing')) == ('5', '4')
    assert subtotals_by_keys(parsed, 'PerTP') == {(TRANSPORT_PROFILE,): ('5', '4')}


def test_transaction_statistics_per_sp_dt_pr_merges_directions(aggr_stats_with_incoming):
    parsed = etree.fromstring(render_peppol_transaction_statistics_xml(aggr_stats_with_incoming, SENDER_COMMON_NAME))

    assert subtotals_by_keys(parsed, 'PerSP-DT-PR') == {
        (RECEIVER_COMMON_NAME, INVOICE_TYPE, PROCESS_TYPE): ('0', '3'),
        (RECEIVER_COMMON_NAME, CREDIT_NOTE_TYPE, PROCESS_TYPE): ('0', '1'),
        (RECEIVER_COMMON_NAME, MLS_TYPE, MLS_PROCESS_TYPE): ('3', '0'),
        (OTHER_SP_COMMON_NAME, INVOICE_TYPE, PROCESS_TYPE): ('2', '0'),
    }


def test_transaction_statistics_per_sp_dt_pr_cc_counts_incoming_only(aggr_stats_with_incoming):
    parsed = etree.fromstring(render_peppol_transaction_statistics_xml(aggr_stats_with_incoming, SENDER_COMMON_NAME))

    # For an MLS: SenderCountry is C3's COUNTRY_C1, ReceiverCountry is our own country (SPOG on MLS 10.1)
    assert subtotals_by_keys(parsed, 'PerSP-DT-PR-CC') == {
        (RECEIVER_COMMON_NAME, MLS_TYPE, MLS_PROCESS_TYPE, 'NO', OUR_COUNTRY): ('3', '0'),
        (OTHER_SP_COMMON_NAME, INVOICE_TYPE, PROCESS_TYPE, 'SE', 'DK'): ('2', '0'),
    }


def test_receive_only_statistics_pass_schematron():
    stats = add_receptions({'from_date': FROM_DATE, 'to_date': TO_DATE}, RECEPTIONS)

    end_user_xml = render_peppol_end_user_statistics_xml(stats, SENDER_COMMON_NAME)
    transaction_xml = render_peppol_transaction_statistics_xml(stats, SENDER_COMMON_NAME)

    assert validate_peppol_document(end_user_xml, PEPPOL_END_USER_STATISTICS_SCHEMATRON_XSLS) == []
    assert validate_peppol_document(transaction_xml, PEPPOL_TRANSACTION_STATISTICS_SCHEMATRON_XSLS) == []
    assert end_users(etree.fromstring(end_user_xml).find('.//{*}FullSet')) == ('0', '2', '2')
