import inspect
from datetime import timedelta
from unittest.mock import Mock, patch

from click.testing import CliRunner

from .extend import extend_lease
from .jmp import jmp


def test_extend_lease_adds_to_current_duration():
    config = Mock()
    # effective_duration is the time elapsed so far; extending must build on the
    # requested duration, which is what the controller counts expiry from.
    config.get_lease.return_value = Mock(duration=timedelta(hours=1), effective_duration=timedelta(minutes=50))
    updated = Mock()
    config.update_lease.return_value = updated

    with patch("jumpstarter_cli.extend.model_print") as model_print:
        assert extend_lease.callback is not None
        inspect.unwrap(extend_lease.callback)(
            config=config,
            name="my-lease",
            extra=timedelta(minutes=30),
            output="yaml",
        )

    config.get_lease.assert_called_once_with("my-lease")
    config.update_lease.assert_called_once_with("my-lease", duration=timedelta(hours=1, minutes=30))
    model_print.assert_called_once_with(updated, "yaml")


def test_extend_lease_rejects_zero():
    result = CliRunner().invoke(jmp, ["extend", "lease", "my-lease", "0"])

    assert result.exit_code == 2
    assert "'0' must be at least 1 seconds" in result.output
