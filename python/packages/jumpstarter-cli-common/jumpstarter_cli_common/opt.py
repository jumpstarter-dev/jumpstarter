import logging
import sys
from functools import partial
from typing import Literal

import click
from rich import traceback
from rich.console import Console
from rich.logging import RichHandler


class SourcePrefixFormatter(logging.Formatter):
    """Shows [logger_name] prefix only on the first line of consecutive same-source blocks."""

    def __init__(self):
        super().__init__("%(message)s")
        self._last_name = None

    def format(self, record):
        msg = record.getMessage()
        if record.name != self._last_name:
            self._last_name = record.name
            formatted_msg = f"[{record.name}] {msg}"
        else:
            formatted_msg = msg
        # Format a copy: logging hands this same record to the root logger's
        # other handlers, such as the telemetry handler jmp shell adds.
        record = logging.makeLogRecord(record.__dict__)
        record.msg = formatted_msg
        record.args = None
        return super().format(record)


def _handler_stream(handler: logging.Handler):
    """The stream a handler writes to, or None when it cannot be determined."""
    stream = getattr(handler, "stream", None)
    if stream is not None:
        return stream
    # RichHandler writes through a Console rather than holding a stream.
    console = getattr(handler, "console", None)
    return getattr(console, "file", None)


def _detach_stdout_handlers(root: logging.Logger) -> None:
    """Remove root handlers that write to stdout.

    basicConfig does nothing at all when the root logger already has handlers,
    so configuring ours is not enough: a handler installed before the CLI ran
    would keep writing log lines into the payload that -o json/yaml puts on
    stdout. Only stdout writers are detached — anything else on the root
    logger belongs to whoever put it there.
    """
    for handler in list(root.handlers):
        if _handler_stream(handler) is sys.stdout:
            root.removeHandler(handler)


class _CliLogHandler(RichHandler):
    """The handler the CLI installs, tagged so it is only ever added once."""


def _ensure_cli_handler(root: logging.Logger) -> None:
    """Attach the CLI's stderr handler if it is not already there.

    logging.basicConfig would do this, but only when the root logger has no
    handlers at all. A handler left by whatever embedded the CLI would
    therefore mean no output on stderr and no log level applied either, which
    is a confusing way for --log-level to do nothing.
    """
    if any(isinstance(handler, _CliLogHandler) for handler in root.handlers):
        return
    handler = _CliLogHandler(console=Console(stderr=True), show_path=False)
    handler.setFormatter(SourcePrefixFormatter())
    root.addHandler(handler)


def _opt_log_level_callback(ctx, param, value):
    traceback.install()
    # there is no way to determine if the command is invoked for jmp run or something else at this
    # point based on ctx and params, so we just look at sys.argv
    if "run" in sys.argv[1:]:
        # Exporter run: use structured logging (JSON in production, text in dev)
        from jumpstarter.logging import setup_logging

        level = logging.getLevelNamesMapping().get(value.upper(), logging.INFO) if value else logging.INFO
        setup_logging(component="exporter", log_format=_log_format_value, level=level)
    else:
        # Logs go to stderr so they never interleave with the machine-readable
        # payload that -o json/yaml writes to stdout.
        root = logging.getLogger()
        _detach_stdout_handlers(root)
        _ensure_cli_handler(root)
        root.setLevel(value.upper() if value else logging.INFO)


opt_log_level = click.option(
    "--log-level",
    "log_level",
    type=click.Choice(["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]),
    help="Set the log level",
    expose_value=False,
    callback=_opt_log_level_callback,
)

_log_format_value: str = "auto"


def _opt_log_format_callback(ctx, param, value):
    global _log_format_value
    _log_format_value = value or "auto"


opt_log_format = click.option(
    "--log-format",
    "log_format",
    type=click.Choice(["auto", "json", "text"]),
    default="auto",
    help="Log output format: auto (JSON if not TTY), json, or text. Only affects 'jmp run'.",
    expose_value=False,
    is_eager=True,
    callback=_opt_log_format_callback,
)


opt_kubeconfig = click.option(
    "--kubeconfig", "kubeconfig", type=click.Path(exists=True), default=None, help="path to the kubeconfig file"
)

opt_context = click.option("--context", "context", type=str, default=None, help="Kubernetes context to use")

opt_namespace = click.option("-n", "--namespace", type=str, help="Kubernetes namespace to use", default="default")


def _opt_labels_callback(ctx, param, value):
    labels = {}

    for label in value:
        k, sep, v = label.partition("=")
        if sep == "":
            raise click.BadParameter(f"Invalid label '{k}', should be formatted as 'key=value'")
        labels[k] = v

    return labels


opt_labels = partial(
    click.option,
    "-l",
    "--label",
    "labels",
    type=str,
    multiple=True,
    help="Labels to set on resource, can be set multiple times",
    callback=_opt_labels_callback,
)

opt_insecure_tls = click.option(
    "-k",
    "--insecure-tls",
    is_flag=True,
    default=False,
    help="Disable TLS certificate verification for connections",
)

opt_insecure = opt_insecure_tls
opt_insecure_tls_config = opt_insecure_tls


def confirm_insecure_tls(insecure_tls: bool, nointeractive: bool):
    if nointeractive is False and insecure_tls and not click.confirm(
        "Insecure TLS mode is enabled. Certificate verification will be"
        " disabled for HTTPS connections. Continue?"
    ):
        click.echo("Aborting.")
        raise click.Abort()


confirm_insecure = confirm_insecure_tls


def validate_name(name: str | None) -> None:
    if not name or not name.strip():
        raise click.UsageError("Missing required argument 'NAME'.")


class OutputMode(str):
    JSON = "json"
    YAML = "yaml"
    NAME = "name"
    PATH = "path"


OutputType = OutputMode | None

opt_output_all = click.option(
    "-o",
    "--output",
    type=click.Choice([OutputMode.JSON, OutputMode.YAML, OutputMode.NAME]),
    default=None,
    help='Output mode. Use "-o name" for shorter output (resource/name).',
)

DataOutputType = Literal["json", "yaml"] | None

opt_output_json_yaml = click.option(
    "-o",
    "--output",
    type=click.Choice([OutputMode.JSON, OutputMode.YAML]),
    default=None,
    help='Output mode. Use "-o json" or "-o yaml" for machine-readable output.',
)

NameOutputType = Literal["name"] | None

opt_output_name_only = click.option(
    "-o",
    "--output",
    type=click.Choice([OutputMode.NAME]),
    default=None,
    help='Output mode. Use "-o name" for shorter output (resource/name).',
)

PathOutputType = Literal["path"] | None

opt_output_path_only = click.option(
    "-o",
    "--output",
    type=click.Choice([OutputMode.PATH]),
    default=None,
    help='Output mode. Use "-o path" for shorter output (file/path).',
)

opt_nointeractive = click.option(
    "--nointeractive", is_flag=True, default=False, help="Disable interactive prompts (for use in scripts)."
)


def _normalize_tokens(items: list[str], normalize_case: bool) -> list[str]:
    """Extract and normalize tokens from comma-separated values."""
    tokens = (
        token.strip().lower() if normalize_case else token.strip()
        for item in items
        for token in item.split(',')
    )
    return [token for token in tokens if token]


def _deduplicate_tokens(tokens: list[str]) -> list[str]:
    """Remove duplicates while preserving order."""
    return list(dict.fromkeys(tokens))


def _validate_tokens(tokens: list[str], allowed_values: set[str], ctx, param) -> None:
    """Validate tokens against allowed values."""
    invalid = [t for t in tokens if t not in allowed_values]
    if invalid:
        allowed_list = ", ".join(sorted(allowed_values))
        raise click.BadParameter(
            f"Invalid value(s) {invalid}. Allowed values are: {allowed_list}",
            ctx=ctx,
            param=param
        )


def parse_comma_separated(
    ctx: click.Context | None,
    param: click.Parameter | None,
    value: str | tuple[str, ...] | None,
    allowed_values: set[str] | None = None,
    normalize_case: bool = True
) -> list[str]:
    """Generic comma-separated value parser with validation and normalization.

    Supports both CSV format ("a,b") and repeated flags ("a" "b" from --flag a --flag b).
    Normalizes by stripping whitespace, optionally lowercasing, deduplicating while preserving order.
    Optionally validates against allowed values and raises click.BadParameter on invalid tokens.

    Args:
        ctx: Click context
        param: Click parameter
        value: Input value(s) - string for CSV or tuple for repeated flags
        allowed_values: Set of allowed values for validation (None = no validation)
        normalize_case: Whether to convert values to lowercase

    Returns:
        List of normalized, deduplicated values

    Raises:
        click.BadParameter: If validation fails with invalid tokens
    """
    if not value:
        return []

    # Handle both single string and tuple (from multiple flag usage)
    items = [value] if isinstance(value, str) else list(value)

    # Process tokens through the pipeline
    all_tokens = _normalize_tokens(items, normalize_case)
    unique_tokens = _deduplicate_tokens(all_tokens)

    # Validate if allowed values are specified
    if allowed_values is not None:
        _validate_tokens(unique_tokens, allowed_values, ctx, param)

    return unique_tokens


def opt_comma_separated(
    name: str,
    allowed_values: set[str] | None = None,
    normalize_case: bool = True,
    help_text: str | None = None
):
    """Create a click option for comma-separated values with optional validation.

    Args:
        name: Option name (e.g. "with" creates --with option)
        allowed_values: Set of allowed values for validation (None = no validation)
        normalize_case: Whether to convert values to lowercase
        help_text: Custom help text (auto-generated if None)

    Returns:
        Click option decorator
    """

    def callback(ctx, param, value):
        return parse_comma_separated(ctx, param, value, allowed_values, normalize_case)

    # Auto-generate help text if not provided
    if help_text is None:
        if allowed_values:
            allowed_list = ", ".join(sorted(allowed_values))
            help_text = f"Comma-separated values. Allowed: {allowed_list} (comma-separated or repeated)"
        else:
            help_text = "Comma-separated values (comma-separated or repeated)"

    return click.option(
        f"--{name}",
        f"{name}_options",
        callback=callback,
        multiple=True,
        help=help_text
    )
