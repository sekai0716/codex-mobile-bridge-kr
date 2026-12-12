class BridgeUnavailable(ValueError):
    """The desktop adapter is disconnected or cannot confirm an operation."""


class TaskStateUnavailable(ValueError):
    """No task evidence; distinct from known busy tasks or ambiguous processes."""


class TaskAuditIncomplete(ValueError):
    """The task audit timed out; strict lifecycle callers must still reject it."""


class DesktopTaskBusy(ValueError):
    """실시간 작업 검사에서 확인한 종료 차단 사유."""

    def __init__(self, message, reason):
        super().__init__(message)
        self.reason = reason


class ResumePreflightBlocked(BridgeUnavailable):
    """A native operation was rejected before dispatch or process startup."""
