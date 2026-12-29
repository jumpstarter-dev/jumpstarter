import sys

# Machine-readable marker prefixed to the wire message of an exclusive-console
# rejection (ExclusiveSessionActive). It travels in the gRPC status details, so
# the CLI can recognize the error by the FAILED_PRECONDITION code plus this
# stable token instead of matching the human-readable wording (which may be
# reworded or localized). The CLI strips it before display. Keep it stable.
CONSOLE_IN_USE_MARKER = "[jumpstarter:console-in-use]"


def _describe_cause(cause: BaseException) -> str:
    """Text for a cause: a group as its leaf errors, an empty message as the type's name."""
    if isinstance(cause, BaseExceptionGroup):
        # a group's own message ("... (2 sub-exceptions)") names none of the failures
        return "; ".join(_describe_group_member(exc) for exc in cause.exceptions)
    return str(cause) or type(cause).__name__


def _describe_group_member(exc: BaseException) -> str:
    if isinstance(exc, BaseExceptionGroup):
        return _describe_cause(exc)
    return f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__


class JumpstarterException(Exception):
    """Base class for jumpstarter-specific errors.

    This class should not be raised directly, but should be used as a base
    class for all jumpstarter-specific errors.
    It handles the __cause__ attribute so the jumpstarter errors could be raised as

    .. code-block:: python

        raise SomeError("message") from original_exception
    """

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message
        self._config = None

    def __str__(self):
        if self.__cause__:
            return f"{self.message} (Caused by: {_describe_cause(self.__cause__)})"
        return f"{self.message}"


    # some exceptions need to able to set the config that caused the error
    # to attempt recovery, or re-authentication if the token is expired
    def set_config(self, config):
        self._config = config

    def get_config(self):
        return self._config


    def print(self, message: str | None = None):
        ANSI_RED = "\033[91m"
        ANSI_CLEAR = "\033[0m"
        print(f"{ANSI_RED}{self}{ANSI_CLEAR}", file=sys.stderr)


class ConnectionError(JumpstarterException):
    """Raised when a connection to a jumpstarter server fails."""



class NotFoundError(ConnectionError):
    """Raised when the controller has no object of the requested name."""


class CertificateDiscoveryError(ConnectionError):
    """TLS certificate discovery failed before a gRPC channel was created."""


class ExporterOfflineError(ConnectionError):
    """Raised when the connection to the exporter is lost during a lease."""



class ExporterUnreachableError(JumpstarterException):
    """Raised when an exporter does not respond to the initial connection probe.

    Signals that the lease should be released and re-acquired.
    """



class ConfigurationError(JumpstarterException):
    """Raised when a configuration error exists."""



class ArgumentError(JumpstarterException):
    """Raised when a cli argument is not valid."""




class FileNotFoundError(JumpstarterException, FileNotFoundError):
    """Raised when a file is not found."""



class ReauthenticationFailed(JumpstarterException):
    """Raised when a re-authentication fails."""



class EnvironmentVariableNotSetError(JumpstarterException):
    """Raised when a environment variable is not set."""



class MissingDriverError(JumpstarterException):
    """Raised when a driver module is not found but should be handled gracefully.

    This exception is raised when a driver client class cannot be imported,
    but the connection should continue with a stub client instead of failing.
    """

    def __init__(self, message: str, class_path: str):
        super().__init__(message)
        self.class_path = class_path
