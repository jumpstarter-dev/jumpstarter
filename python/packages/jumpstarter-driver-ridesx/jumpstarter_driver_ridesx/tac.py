"""Shared TAC/EPM serial helpers for RideSX drivers."""

from __future__ import annotations

from collections.abc import Sequence

from anyio import current_time, move_on_after, sleep

CommandDelay = tuple[str, float]
PROMPT = b"CMD >> "
TAC_ACK = b"ok\r\n" + PROMPT
DEFAULT_TAC_COMMAND_TIMEOUT = 10.0


async def _receive_until(
    data: bytes, stream, pattern: bytes, *, deadline: float, error_message: str
) -> bytes:
    while pattern not in data:
        remaining = deadline - current_time()
        # A stream that returns data without yielding to the event loop never
        # lets the cancel scope fire, so the deadline is also checked here.
        if remaining <= 0:
            raise TimeoutError(error_message)
        with move_on_after(remaining) as scope:
            data += await stream.receive()
        if scope.cancelled_caught:
            raise TimeoutError(error_message)
    return data


async def send_power_command(
    serial, logger, command: str, *, timeout: float = DEFAULT_TAC_COMMAND_TIMEOUT
) -> None:
    """Send a power command and wait for ok."""
    await send_power_commands_sequence(serial, logger, [(command, 0)], timeout=timeout)


async def send_power_commands_sequence(
    serial, logger, commands: Sequence[CommandDelay], *, timeout: float = DEFAULT_TAC_COMMAND_TIMEOUT,
    bantam: bool = False,
) -> None:
    """Send a sequence of power commands with delays, using a single connection."""
    await send_tac_sequence(serial, commands, timeout=timeout, bantam=bantam, logger=logger)


async def _send_tac_command_on_stream(stream, command: str, *, timeout: float) -> None:
    """Send a single TAC command on an already-open stream and wait for ok."""
    await stream.send(f"{command}\r".encode())
    deadline = current_time() + timeout
    data = await _receive_until(
        b"", stream, b"ok", deadline=deadline,
        error_message=f"TAC command '{command}' timed out after {timeout}s",
    )
    await _receive_until(
        data, stream, PROMPT, deadline=deadline,
        error_message=f"TAC command '{command}' timed out waiting for prompt after {timeout}s",
    )


async def send_tac_command(tac, command: str, *, timeout: float = DEFAULT_TAC_COMMAND_TIMEOUT) -> None:
    """Send a TAC command and wait for ok."""
    async with tac.connect() as stream:
        await _send_tac_command_on_stream(stream, command, timeout=timeout)


async def send_tac_sequence(
    tac,
    commands: Sequence[CommandDelay],
    *,
    timeout: float = DEFAULT_TAC_COMMAND_TIMEOUT,
    bantam: bool = False,
    logger=None,
) -> None:
    """Send a sequence of TAC commands with delays, using a single connection."""
    async with tac.connect() as stream:
        if bantam:
            # Finish any partial input and consume the identification reply so a
            # pending prompt cannot be mistaken for the boot command's reply.
            await stream.send(b"\r*IDN?\r")
            deadline = current_time() + timeout
            error = "Timed out identifying Karussell/Bantam TAC"
            data = await _receive_until(b"", stream, b"Karussell,", deadline=deadline, error_message=error)
            await _receive_until(data.split(b"Karussell,", 1)[1], stream, b">", deadline=deadline, error_message=error)
        for command, delay in commands:
            if logger is not None:
                logger.info("Executing power command: %s", command)
            if bantam:
                # Send the SS and MD requests back-to-back, as in TAC-Interface UART-direct.
                await stream.send(f"{command}\r".encode())
            else:
                await _send_tac_command_on_stream(stream, command, timeout=timeout)
            if delay > 0:
                await sleep(delay)
        if bantam:
            data = b""
            for command, _ in commands:
                data = await _receive_until(
                    data, stream, b">", deadline=current_time() + timeout,
                    error_message=f"Bantam command '{command}' timed out waiting for prompt",
                )
                reply, _, data = data.partition(b">")
                if reply.strip() not in (b"", command.encode()):
                    raise RuntimeError(f"Bantam command '{command}' failed: {reply.decode(errors='replace')}")
