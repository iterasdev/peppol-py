from dataclasses import dataclass

from .as4_receiver import unpack_as4_message


@dataclass
class Result:
    response_statuscode: int
    response_headers: dict
    response_body: bytes
    received_payload: bytes

def receive_as4(headers, body, keyfile, password, xmlsec_path):
    """
    Parse HTTP headers and body to receive AS4 document. Returns
    """
    # TODO: try/except
    payload = unpack_as4_message(headers, body, keyfile, password, xmlsec_path)