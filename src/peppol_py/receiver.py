import logging
from dataclasses import dataclass
from typing import Optional

from .as4_receiver import unpack_as4_message, make_error_response, make_receipt_response
from .exception import InvalidAS4MessageError

logger = logging.getLogger(__name__)


@dataclass
class Result:
    response_statuscode: int
    response_headers: dict
    response_body: bytes
    received_payload: Optional[bytes]
    received_metadata: Optional[dict]



def receive_as4(headers, body, certfile, keyfile, password, xmlsec_path, test_environment,
                accept_meta_callback=lambda messaging_info: True,
                accept_document_callback=lambda messaging_info, document: True) -> Result:
    """
    Parse HTTP headers and body to receive AS4 document. Returns `Result` object.

    :param accept_meta_callback: A `callable({final_recipient, service, action})` that can return True or False depending on
                                 whether documents are accepted for this receiver and document type.
    :param accept_document_callback: A `callable(meta_data, document)` that can return True or False depending on whether
                                     the actual document contents should be accepted.


    When implementing `accept_document_callback`, note that the MLS SPOG is a bit weird. On one hand, it states:

    > Erroneous MLS messages MUST NOT be rejected on the transport layer (AS4)." (6.3.3)

    So if it document fails the schema, you must not return `False`, but if it is valid in the schema and cannot be
    correlated, you can return `False`:

    > "If C2 can determine synchronously that the referenced SBDH InstanceIdentifier is
    > unknown, it SHOULD return an AS4 Error in the synchronous transport level response." (6.3.1)

    Source: https://docs.peppol.eu/edelivery/guidelines/mls/SPOG%20on%20MLS%201.0.0%202026-07-02.pdf
    """
    # TODO: eDelivery Test Service
    # TODO: eDelivery ReceptionAwareness / duplicate detection
    try:
        messaging_info, payload, signature_references = unpack_as4_message(
            headers=headers,
            body=body,
            certfile=certfile,
            keyfile=keyfile,
            password=password,
            xmlsec_path=xmlsec_path,
            test_environment=test_environment,
            accept_meta_callback=accept_meta_callback,
            accept_document_callback=accept_document_callback,
        )
    except InvalidAS4MessageError as e:
        """
        https://ec.europa.eu/digital-building-blocks/sites/spaces/DIGITAL/pages/467117656/eDelivery+AS4+-+1.14
        "For the error handling feature this profile specifies that errors MUST be reported and transmitted 
        synchronously to the Sender […]"
        """
        logging.exception("Rejecting AS4 transaction")
        return Result(
            response_statuscode=200,
            response_body=make_error_response(e.ref_to_message_id, str(e), e.error_code, e.severity),
            response_headers={"Content-Type": "application/soap+xml; charset=utf-8"},
            received_payload=None,
            received_metadata=None,
        )
    else:
        return Result(
            response_statuscode=200,
            response_body=make_receipt_response(
                messaging_info['message_id'],
                signature_references,
                certfile=certfile,
                keyfile=keyfile,
                password=password,
            ),
            response_headers={"Content-Type": "application/soap+xml; charset=utf-8"},
            received_payload=payload,
            received_metadata=messaging_info,
        )
