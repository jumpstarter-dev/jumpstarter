import click
from click.testing import CliRunner

from .config import opt_config
from jumpstarter.config.client import ClientConfigV1Alpha1
from jumpstarter.config.common import ObjectMeta


def test_an_option_left_out_does_not_keep_the_last_invocations_value(monkeypatch, tmp_path):
    """Each invocation loads the config its own options name.

    Invoking the same command again in one process, as the CLI tests do, loaded
    the config file named by an earlier invocation instead of the default one.
    """
    for name, value in {"JMP_NAMESPACE": "default", "JMP_NAME": "from-env", "JMP_ENDPOINT": "e:443"}.items():
        monkeypatch.setenv(name, value)
    path = tmp_path / "client.yaml"
    ClientConfigV1Alpha1.save(
        ClientConfigV1Alpha1(metadata=ObjectMeta(namespace="default", name="from-file"), endpoint="e:443"), path
    )

    @click.command()
    @opt_config(exporter=False)
    def command(config):
        click.echo(config.metadata.name)

    runner = CliRunner()
    outputs = [runner.invoke(command, args).output for args in (["--client-config", str(path)], [])]

    assert outputs == ["from-file\n", "from-env\n"]
