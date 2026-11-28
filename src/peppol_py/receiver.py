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
                accept_callback=lambda messaging_info: True) -> Result:
    """
    Parse HTTP headers and body to receive AS4 document. Returns `Result` object.

    :param accept_callback: A `callable({final_recipient, service, action})` that can return True or False depending on
                            whether documents are accepted for this receiver and document type.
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
            accept_callback=accept_callback,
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
