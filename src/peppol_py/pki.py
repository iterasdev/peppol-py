import datetime
from pathlib import Path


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


def get_common_name_country_from_pem_certificate(cert):
    import asn1crypto.pem
    import asn1crypto.x509

    cert_type_name, cert_headers, cert_der_bytes = asn1crypto.pem.unarmor(cert)
    assert cert_type_name == 'CERTIFICATE'
    return get_common_name_country_from_der_certificate(cert_der_bytes)


def get_common_name_country_from_der_certificate(cert_der_bytes):
    import asn1crypto.x509

    parsed_cert = asn1crypto.x509.Certificate.load(cert_der_bytes)

    return parsed_cert.subject.native['common_name'], parsed_cert.subject.native['country_name']


def get_common_name_country_from_certfile(certfile):
    with open(certfile, 'rb') as sender_certfile_f:
        sender_cert = sender_certfile_f.read()
    return get_common_name_country_from_pem_certificate(sender_cert)
