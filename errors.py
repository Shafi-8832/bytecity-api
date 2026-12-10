"""The error vocabulary of Problem Statement 8.4."""


class ApiError(Exception):
    """An event that cannot be accepted: a status and an error code."""

    def __init__(self, status, code):
        super().__init__(code)
        self.status = status
        self.code = code


def malformed_json():
    return ApiError(400, "MALFORMED_JSON")


def missing_field():
    return ApiError(400, "MISSING_FIELD")


def invalid_field():
    return ApiError(400, "INVALID_FIELD")


def unknown_type():
    return ApiError(400, "UNKNOWN_TYPE")


def unknown_session():
    return ApiError(400, "UNKNOWN_SESSION")


def unknown_account():
    return ApiError(400, "UNKNOWN_ACCOUNT")


def payload_mismatch():
    return ApiError(409, "PAYLOAD_MISMATCH")


def stale_seq():
    return ApiError(409, "STALE_SEQ")


def compilation_failed():
    return ApiError(422, "COMPILATION_FAILED")
