"""
Unit tests for the SML (DNS) and SMP lookups. The DNS and HTTP layers are mocked.
"""
import re
from types import SimpleNamespace
from unittest.mock import patch

import dns.resolver
import pytest
import requests

from peppol_py import SendPeppolError, validate_peppol_receiver
from peppol_py.exception import make_sendpeppol_error
from peppol_py.smp import (
    check_missing_peppol_doc_types,
    get_service_info_for_participant_from_smp,
    get_service_urls_for_participant_from_smp,
    get_smp_url_from_dns,
)

SMP_URL = 'https://smp.example.com/iso6523-actorid-upis::0184:12345678'
SERVICE_URL = SMP_URL + '/services/busdox-docid-qns::Invoice-2'


def http_response(status_code, content=b''):
    response = requests.Response()
    response.status_code = status_code
    response._content = content
    response.url = SMP_URL
    return response


def lookup_service_urls():
    with patch('peppol_py.smp.get_smp_url_from_dns', return_value=SMP_URL):
        return get_service_urls_for_participant_from_smp('0184:12345678', True, 20, 'peppol-py')


def lookup_service_info():
    with patch('peppol_py.smp.get_service_urls_for_participant_from_smp', return_value=[SERVICE_URL]):
        return get_service_info_for_participant_from_smp('0184:12345678', 'Invoice-2', True, 20, 'peppol-py')


@pytest.mark.parametrize('lookup', [lookup_service_urls, lookup_service_info])
@pytest.mark.parametrize('status_code', [404, 410])
def test_smp_client_error_is_permanent_not_found(lookup, status_code):
    with patch('peppol_py.smp.requests.get', return_value=http_response(status_code)):
        with pytest.raises(SendPeppolError) as exc_info:
            lookup()
    assert exc_info.value.code == 'not-found-in-smp'
    assert exc_info.value.temporary is False


@pytest.mark.parametrize('lookup', [lookup_service_urls, lookup_service_info])
def test_smp_server_error_is_temporary(lookup):
    with patch('peppol_py.smp.requests.get', return_value=http_response(503)):
        with pytest.raises(SendPeppolError) as exc_info:
            lookup()
    assert exc_info.value.code == 'server-error'
    assert exc_info.value.temporary is True


@pytest.mark.parametrize('lookup', [lookup_service_urls, lookup_service_info])
def test_smp_connection_error_is_temporary(lookup):
    with patch('peppol_py.smp.requests.get', side_effect=requests.exceptions.ConnectionError('refused')):
        with pytest.raises(SendPeppolError) as exc_info:
            lookup()
    assert exc_info.value.code == 'server-error'
    assert exc_info.value.temporary is True


TEMPORARY_ERRORS = [
    make_sendpeppol_error('SMP down', 'server-error', temporary=True),
    make_sendpeppol_error('DNS timeout', 'dns-error', temporary=True),
]
PERMANENT_ERRORS = [
    make_sendpeppol_error('404', 'not-found-in-smp', temporary=False),
    make_sendpeppol_error('NXDOMAIN', 'dns-error', temporary=False),
]


@pytest.mark.parametrize('error', TEMPORARY_ERRORS)
def test_validate_receiver_ignores_registry_communication_errors(error):
    with patch('peppol_py.smp.get_service_urls_for_participant_from_smp', side_effect=error):
        assert validate_peppol_receiver('0184:12345678', ignore_registry_communication_errors=True) is None


@pytest.mark.parametrize('error', TEMPORARY_ERRORS + PERMANENT_ERRORS)
def test_validate_receiver_raises_lookup_errors_by_default(error):
    with patch('peppol_py.smp.get_service_urls_for_participant_from_smp', side_effect=error):
        with pytest.raises(SendPeppolError) as exc_info:
            validate_peppol_receiver('0184:12345678')
    assert exc_info.value is error


@pytest.mark.parametrize('error', PERMANENT_ERRORS)
def test_validate_receiver_raises_not_registered_even_when_ignoring_communication_errors(error):
    with patch('peppol_py.smp.get_service_urls_for_participant_from_smp', side_effect=error):
        with pytest.raises(SendPeppolError) as exc_info:
            validate_peppol_receiver('0184:12345678', ignore_registry_communication_errors=True)
    assert exc_info.value is error


# --- SML lookup (DNS NAPTR) --------------------------------------------------

def naptr(regexp, order=100, flags='U', service='Meta:SMP'):
    return SimpleNamespace(order=order, flags=flags.encode(), service=service.encode(), regexp=regexp.encode())


def resolve_smp_url(records, participant_id='0184:12345678', test_environment=True):
    with patch('peppol_py.smp.dns.resolver.Resolver.resolve', return_value=records) as resolve:
        url = get_smp_url_from_dns(participant_id, test_environment)
    return url, resolve.call_args.args


@pytest.mark.parametrize('test_environment, sml', [
    (True, 'participant.sml.test.tech.peppol.org'),
    (False, 'participant.sml.prod.tech.peppol.org'),
])
def test_dns_lookup_queries_naptr_of_hashed_participant(test_environment, sml):
    _, (hostname, record_type) = resolve_smp_url([naptr('!^.*$!https://smp.example.com!')], test_environment=test_environment)
    assert record_type == 'NAPTR'
    # Unpadded base32 of the SHA-256 of the participant id: 52 characters
    assert re.fullmatch(r'[A-Z2-7]{52}\.iso6523-actorid-upis\.' + re.escape(sml), hostname)


def test_dns_lookup_hashes_participant_id_case_insensitively():
    _, (lower, _) = resolve_smp_url([naptr('!^.*$!https://smp.example.com!')], participant_id='0184:dk12345678')
    _, (upper, _) = resolve_smp_url([naptr('!^.*$!https://smp.example.com!')], participant_id='0184:DK12345678')
    assert lower == upper


@pytest.mark.parametrize('regexp', ['!^.*$!https://smp.example.com!', '!^.*$!https://smp.example.com/!'])
def test_dns_lookup_builds_participant_url(regexp):
    url, _ = resolve_smp_url([naptr(regexp)])
    assert url == 'https://smp.example.com/iso6523-actorid-upis::0184:12345678'


def test_dns_lookup_uses_lowest_order_and_skips_other_services():
    url, _ = resolve_smp_url([
        naptr('!^.*$!https://later.example.com!', order=20),
        naptr('!^.*$!https://other-service.example.com!', order=1, service='Meta:Other'),
        naptr('!^.*$!https://first.example.com!', order=10),
    ])
    assert url.startswith('https://first.example.com/')


@pytest.mark.parametrize('records', [
    [naptr('!^.*$!ftp://smp.example.com!')],
    [naptr('!^.*$!https://smp.example.com!', flags='S')],
    [],
])
def test_dns_lookup_rejects_records_without_smp_url(records):
    with pytest.raises(SendPeppolError) as exc_info:
        resolve_smp_url(records)
    assert exc_info.value.code == 'dns-error'
    assert exc_info.value.temporary is False


@pytest.mark.parametrize('dns_error, temporary', [
    (dns.resolver.NXDOMAIN(), False),
    (dns.resolver.NoAnswer(), False),
    (dns.resolver.LifetimeTimeout(timeout=5, errors=[]), True),
])
def test_dns_errors(dns_error, temporary):
    with patch('peppol_py.smp.dns.resolver.Resolver.resolve', side_effect=dns_error):
        with pytest.raises(SendPeppolError) as exc_info:
            get_smp_url_from_dns('0184:12345678', True)
    assert exc_info.value.code == 'dns-error'
    assert exc_info.value.temporary is temporary


# --- SMP responses -----------------------------------------------------------

INVOICE = 'busdox-docid-qns::urn:oasis:names:specification:ubl:schema:xsd:Invoice-2::Invoice##urn:cen.eu:en16931:2017'
CREDIT_NOTE = 'busdox-docid-qns::urn:oasis:names:specification:ubl:schema:xsd:CreditNote-2::CreditNote##urn:cen.eu:en16931:2017'


def service_group(*document_types):
    references = ''.join(
        f'<ServiceMetadataReference href="{SMP_URL}/services/{requests.utils.quote(d, safe="")}"/>'
        for d in document_types)
    return f"""<ServiceGroup xmlns="http://busdox.org/serviceMetadata/publishing/1.0/">
        <ServiceMetadataReferenceCollection>{references}</ServiceMetadataReferenceCollection>
    </ServiceGroup>""".encode()


def endpoint(transport_profile, address, certificate):
    return f"""<Endpoint transportProfile="{transport_profile}">
        <EndpointReference xmlns="http://www.w3.org/2005/08/addressing"><Address>{address}</Address></EndpointReference>
        <Certificate>{certificate}</Certificate>
    </Endpoint>"""


def service_metadata(*endpoints):
    return f"""<SignedServiceMetadata xmlns="http://busdox.org/serviceMetadata/publishing/1.0/"><ServiceMetadata>
        <ServiceInformation><ProcessList><Process><ServiceEndpointList>
            {''.join(endpoints)}
        </ServiceEndpointList></Process></ProcessList></ServiceInformation>
    </ServiceMetadata></SignedServiceMetadata>""".encode()


def test_service_urls_are_read_from_service_group():
    with patch('peppol_py.smp.requests.get', return_value=http_response(200, service_group(INVOICE, CREDIT_NOTE))):
        service_urls = lookup_service_urls()
    assert [requests.utils.unquote(url) for url in service_urls] == [
        f'{SMP_URL}/services/{INVOICE}', f'{SMP_URL}/services/{CREDIT_NOTE}']


def test_service_info_matches_percent_encoded_document_type_and_picks_as4_endpoint():
    service_urls = [f'{SMP_URL}/services/{requests.utils.quote(d, safe="")}' for d in (CREDIT_NOTE, INVOICE)]
    metadata = service_metadata(
        endpoint('busdox-transport-as2-ver1p0', 'https://as2.example.com', 'AS2CERT'),
        endpoint('peppol-transport-as4-v2_0', 'https://as4.example.com/as4', '\n  MIIB\n  '))
    with patch('peppol_py.smp.get_service_urls_for_participant_from_smp', return_value=service_urls), \
         patch('peppol_py.smp.requests.get', return_value=http_response(200, metadata)) as get:
        result = get_service_info_for_participant_from_smp('0184:12345678', INVOICE.split('::', 1)[1], True, 20, 'peppol-py')
    assert get.call_args.args[0] == service_urls[1]
    assert result == ('peppol-transport-as4-v2_0', 'https://as4.example.com/as4',
                      b'-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----')


def test_service_info_raises_when_document_type_not_supported():
    with patch('peppol_py.smp.get_service_urls_for_participant_from_smp', return_value=[f'{SMP_URL}/services/{CREDIT_NOTE}']):
        with pytest.raises(SendPeppolError) as exc_info:
            get_service_info_for_participant_from_smp('0184:12345678', INVOICE.split('::', 1)[1], True, 20, 'peppol-py')
    assert exc_info.value.code == 'not-found-in-smp'


@pytest.mark.parametrize('document_types, missing', [
    ((INVOICE, CREDIT_NOTE), []),
    ((INVOICE,), ['CreditNote-2']),
    ((), ['Invoice-2', 'CreditNote-2']),
])
def test_check_missing_peppol_doc_types(document_types, missing):
    assert check_missing_peppol_doc_types([f'{SMP_URL}/services/{d}' for d in document_types]) == missing


def test_validate_receiver_reports_missing_document_types():
    with patch('peppol_py.smp.get_service_urls_for_participant_from_smp', return_value=[f'{SMP_URL}/services/{INVOICE}']):
        with pytest.raises(SendPeppolError) as exc_info:
            validate_peppol_receiver('0184:12345678')
    assert exc_info.value.code == 'not-found-in-smp'
    assert exc_info.value.missing_doc_types == ['CreditNote-2']


def test_validate_receiver_raises_when_not_registered_for_anything():
    with patch('peppol_py.smp.get_service_urls_for_participant_from_smp', return_value=[]):
        with pytest.raises(SendPeppolError) as exc_info:
            validate_peppol_receiver('0184:12345678')
    assert exc_info.value.code == 'not-found-in-smp'


def test_validate_receiver_accepts_invoice_and_credit_note():
    with patch('peppol_py.smp.get_service_urls_for_participant_from_smp',
               return_value=[f'{SMP_URL}/services/{d}' for d in (INVOICE, CREDIT_NOTE)]):
        assert validate_peppol_receiver('0184:12345678') is None
