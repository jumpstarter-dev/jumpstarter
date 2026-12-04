from unittest.mock import AsyncMock, MagicMock

import anyio
import pytest

from jumpstarter_driver_ridesx.qdl.soc_profiles import get_soc_profile
from jumpstarter_driver_ridesx.tac import TAC_ACK, send_tac_command, send_tac_sequence


@pytest.mark.anyio
@pytest.mark.parametrize("reply", [
    b">>", b"SS_MD_FASTBOOT\r\n>MD_FASTBOOT\r\n>", b">*** Command Processor: unknown command. ***\r\n>",
])
async def test_bantam_fastboot(reply):
    profile = get_soc_profile("sa8397p")
    assert profile is get_soc_profile("sa8797p")
    assert profile is get_soc_profile("sa8397p-bantam")
    assert profile is get_soc_profile("sa8797p-bantam")
    tac = MagicMock()
    stream = tac.connect.return_value.__aenter__.return_value
    stream.receive.side_effect = [b"\r\n>*IDN?\r\nKarus", b"sell,firmware\r\n", b">", reply]

    async def boot():
        await send_tac_sequence(tac, profile.fastboot_commands, bantam=profile.bantam)

    if b"unknown command" in reply:
        with pytest.raises(RuntimeError, match="unknown command"):
            await boot()
    else:
        await boot()
    assert [call.args[0] for call in stream.send.await_args_list] == [
        b"\r*IDN?\r", b"SS_MD_FASTBOOT\r", b"MD_FASTBOOT\r",
    ]


@pytest.mark.anyio
async def test_send_tac_command_waits_for_prompt():
    tac = MagicMock()
    stream = AsyncMock()
    stream.__aenter__ = AsyncMock(return_value=stream)
    stream.__aexit__ = AsyncMock(return_value=None)
    stream.receive = AsyncMock(return_value=TAC_ACK)
    tac.connect.return_value = stream

    await send_tac_command(tac, "devicePower 0", timeout=1.0)
    stream.send.assert_called_once_with(b"devicePower 0\r")


@pytest.mark.anyio
async def test_send_tac_command_times_out():
    tac = MagicMock()
    stream = AsyncMock()
    stream.__aenter__ = AsyncMock(return_value=stream)
    stream.__aexit__ = AsyncMock(return_value=None)
    stream.receive = AsyncMock(return_value=b"waiting")
    tac.connect.return_value = stream

    with pytest.raises(TimeoutError, match="devicePower"):
        await send_tac_command(tac, "devicePower 0", timeout=0.01)


@pytest.mark.anyio
async def test_send_tac_command_times_out_while_the_device_is_silent():
    tac = MagicMock()
    stream = AsyncMock()
    stream.__aenter__ = AsyncMock(return_value=stream)
    stream.__aexit__ = AsyncMock(return_value=None)
    stream.receive = AsyncMock(side_effect=anyio.sleep_forever)
    tac.connect.return_value = stream

    with pytest.raises(TimeoutError, match="devicePower"):
        await send_tac_command(tac, "devicePower 0", timeout=0.01)
