class SendPeppolError(Exception):
    pass


def make_sendpeppol_error(output, code, temporary=False, **kwargs):
    e = SendPeppolError(output)
    e.code = code
    e.temporary = temporary
    for k, v in kwargs.items():
        setattr(e, k, v)
    return e


class ReceivePeppolError(Exception):
    pass


class InvalidAS4MessageError(ReceivePeppolError):
    def __init__(self, message, error_code, severity="failure", ref_to_message_id=None):
        self.error_code = error_code
        self.severity = severity
        self.ref_to_message_id = ref_to_message_id
        super().__init__(message)
