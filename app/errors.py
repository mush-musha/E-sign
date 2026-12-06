"""Business errors and the JSON error envelope (IR-01, IR-02)."""


class ApiError(Exception):
    """An error returned to API callers as {status, error{code, message, field}}."""

    def __init__(self, code: str, message: str, http_status: int = 400, field: str | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.field = field

    def to_dict(self) -> dict:
        err = {"code": self.code, "message": self.message}
        if self.field:
            err["field"] = self.field
        return {"status": "error", "error": err}


# Documented business error codes (IR-02)
ERROR_CODES = {
    "UNAUTHORIZED": (401, "Missing or invalid access token."),
    "FORBIDDEN": (403, "You may not access this resource."),
    "NOT_FOUND": (404, "Resource not found."),
    "VALIDATION_ERROR": (422, "A field is missing or invalid."),
    "INVALID_PDF": (422, "The file is not a valid, unencrypted PDF."),
    "UNSAFE_PDF": (422, "The PDF contains active content (JavaScript, launch actions or embedded files)."),
    "FILE_TOO_LARGE": (413, "The file exceeds the maximum allowed size."),
    "TEMPLATE_NOT_FOUND": (404, "Template not found or inactive."),
    "SIGNATORY_NOT_FOUND": (404, "Signatory not found."),
    "DUPLICATE_REQUEST": (409, "Idempotency key already used with a different payload."),
    "CERT_NOT_CONFIGURED": (503, "No signing certificate is configured."),
    "CERT_EXPIRED": (409, "The signing certificate has expired or is not yet valid."),
    "CERT_REVOKED": (409, "The signing certificate has been revoked."),
    "QUOTA_EXHAUSTED": (409, "The certificate's signature volume is exhausted."),
    "TIMESTAMP_FAILED": (502, "The time-stamping authority could not be reached."),
    "SIGNING_FAILED": (500, "The document could not be signed."),
    "DEPOSIT_TARGET_NOT_FOUND": (404, "Deposit target not found."),
    "DEPOSIT_FAILED": (502, "The signed document could not be deposited."),
    "BATCH_TOO_LARGE": (413, "Too many documents in one batch."),
    "RATE_LIMITED": (429, "Too many requests; slow down and try again shortly."),
}


def api_error(code: str, message: str | None = None, field: str | None = None) -> ApiError:
    status, default_message = ERROR_CODES[code]
    return ApiError(code, message or default_message, status, field)
