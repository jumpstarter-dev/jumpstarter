import json
import logging
import math
import os
import ssl
import time
import warnings
from collections.abc import Callable
from dataclasses import dataclass
from enum import IntEnum
from functools import wraps
from pathlib import Path
from typing import ClassVar

import aiohttp
import certifi
import click
import yaml
from aiohttp import web
from anyio import TASK_STATUS_IGNORED, Lock, create_memory_object_stream, sleep
from anyio.abc import TaskStatus
from anyio.to_thread import run_sync

# Suppress AuthlibDeprecationWarning emitted unconditionally during the authlib
# import chain (authlib._joserfc_helpers -> authlib.jose).  The project already
# uses joserfc directly for JWT operations; authlib is only needed for
# OAuth2Session.  The warning provides no actionable information to end users.
warnings.filterwarnings("ignore", category=DeprecationWarning, module=r"authlib\.")

from authlib.integrations.requests_client import OAuth2Session  # noqa: E402
from yarl import URL  # noqa: E402

from jumpstarter.common.http import client_session  # noqa: E402
from jumpstarter.common.jwt import decode_jwt_payload as decode_jwt  # noqa: E402
from jumpstarter.config.client import ClientConfigV1Alpha1  # noqa: E402
from jumpstarter.config.env import JMP_OIDC_CALLBACK_PORT, JMP_OIDC_DEVICE_FLOW  # noqa: E402

logger = logging.getLogger(__name__)


def _get_ssl_context() -> ssl.SSLContext:
    """Create an SSL context that respects SSL_CERT_FILE environment variable."""
    ssl_ctx = ssl.create_default_context()
    ca_file = os.environ.get("SSL_CERT_FILE") or certifi.where()
    ssl_ctx.load_verify_locations(ca_file)
    return ssl_ctx


def opt_oidc(f):
    @click.option("--issuer", help="OIDC issuer")
    @click.option("--client-id", "client_id", help="OIDC client id", default="jumpstarter-cli")
    @click.option("--token", help="OIDC access token")
    @click.option("--username", help="OIDC username")
    @click.option("--password", help="OIDC password")
    @click.option("--connector-id", "connector_id", help="OIDC token exchange connector id (Dex specific)")
    @click.option(
        "--callback-port",
        "callback_port",
        type=click.IntRange(0, 65535),
        default=None,
        help="Port for OIDC callback server (0=random port)",
    )
    @click.option(
        "--offline-access/--no-offline-access",
        default=True,
        help="Request offline_access scope (refresh token)",
    )
    @click.option(
        "--device-flow",
        "device_flow",
        is_flag=True,
        default=False,
        help="Use OAuth 2.0 Device Authorization Grant (RFC 8628) instead of authorization code flow. "
        "Useful in headless or containerized environments where localhost callbacks are not available.",
    )
    @wraps(f)
    def wrapper(*args, **kwds):
        return f(*args, **kwds)

    return wrapper


def should_use_device_flow(device_flow_flag: bool) -> bool:
    """Determine whether to use the device authorization grant flow.

    Returns True if:
    - The --device-flow CLI flag was explicitly passed, OR
    - The JMP_OIDC_DEVICE_FLOW environment variable is set to "1"
    """
    if device_flow_flag:
        return True
    return os.environ.get(JMP_OIDC_DEVICE_FLOW) == "1"


# How long a request to the OIDC issuer may take. A refresh holds the refresh
# lock meanwhile, and the token request runs in a thread cancelling cannot stop.
_ISSUER_TIMEOUT_SECONDS = 30


@dataclass(kw_only=True)
class Config:
    issuer: str
    client_id: str
    offline_access: bool = False
    insecure_tls: bool = False
    scope: ClassVar[list[str]] = ["openid", "profile"]

    async def configuration(self):
        ssl_context: ssl.SSLContext | bool = False if self.insecure_tls else _get_ssl_context()
        connector = aiohttp.TCPConnector(ssl=ssl_context)
        timeout = aiohttp.ClientTimeout(total=_ISSUER_TIMEOUT_SECONDS)
        async with client_session(connector=connector, timeout=timeout) as session, session.get(
            URL(self.issuer).joinpath(".well-known", "openid-configuration"),
            raise_for_status=True,
        ) as response:
            return await response.json()

    def _scopes(self) -> list[str]:
        if self.offline_access:
            return [*self.scope, "offline_access"]
        return list(self.scope)

    def client(self, **kwargs):
        session = OAuth2Session(client_id=self.client_id, scope=self._scopes(), **kwargs)
        if self.insecure_tls:
            session.verify = False
            # The user has already opted into insecure TLS (via --insecure flag
            # or config), so urllib3's InsecureRequestWarning is redundant noise.
            import urllib3

            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        else:
            session.verify = os.environ.get("SSL_CERT_FILE") or certifi.where()  # ty: ignore[invalid-assignment]
        return session

    async def token_exchange_grant(self, token: str, **kwargs):
        config = await self.configuration()

        client = self.client()

        return await run_sync(
            lambda: client.fetch_token(
                config["token_endpoint"],
                grant_type="urn:ietf:params:oauth:grant-type:token-exchange",
                requested_token_type="urn:ietf:params:oauth:token-type:access_token",
                subject_token_type="urn:ietf:params:oauth:token-type:id_token",
                subject_token=token,
                **kwargs,
            )
        )

    async def refresh_token_grant(self, refresh_token: str):
        config = await self.configuration()

        client = self.client()

        return await run_sync(
            lambda: client.fetch_token(
                config["token_endpoint"],
                grant_type="refresh_token",
                refresh_token=refresh_token,
                timeout=_ISSUER_TIMEOUT_SECONDS,
            )
        )

    async def password_grant(self, username: str, password: str):
        config = await self.configuration()

        client = self.client()

        return await run_sync(
            lambda: client.fetch_token(
                config["token_endpoint"], grant_type="password", username=username, password=password
            )
        )

    async def authorization_code_grant(self, callback_port: int | None = None, prompt: str | None = None):
        config = await self.configuration()

        # Use provided port, fall back to env var, then default to 0 (OS picks)
        if callback_port is not None:
            port = callback_port
        else:
            env_value = os.environ.get(JMP_OIDC_CALLBACK_PORT)
            if env_value is None:
                port = 0
            elif env_value.isdigit() and int(env_value) <= 65535:
                port = int(env_value)
            else:
                raise click.ClickException(f'Invalid {JMP_OIDC_CALLBACK_PORT} "{env_value}": must be a valid port')

        tx, rx = create_memory_object_stream()

        async def callback(request):
            await tx.send(str(request.url))
            return web.Response(text="Login successful, you can close this page")

        app = web.Application()
        app.add_routes([web.get("/callback", callback)])

        runner = web.AppRunner(app, access_log=None)
        await runner.setup()

        site = web.TCPSite(runner, "localhost", port)
        try:
            await site.start()
        except OSError as e:
            await runner.cleanup()
            raise click.ClickException(f"Failed to start callback server on port {port}: {e}") from None

        assert site._server is not None
        redirect_uri = f"http://localhost:{site._server.sockets[0].getsockname()[1]}/callback"  # ty: ignore[missing-attribute]

        client = self.client(redirect_uri=redirect_uri)

        # Add prompt parameter if force requested
        auth_params = {}
        if prompt:
            auth_params["prompt"] = prompt

        uri, _state = client.create_authorization_url(config["authorization_endpoint"], **auth_params)

        click.echo(f"Please open the URL in browser: {uri}", err=True)

        authorization_response = await rx.receive()

        await site.stop()
        await runner.cleanup()

        return await run_sync(
            lambda: client.fetch_token(config["token_endpoint"], authorization_response=authorization_response)
        )

    async def device_authorization_grant(self):  # noqa: C901
        """Perform OAuth 2.0 Device Authorization Grant (RFC 8628).

        This flow is suitable for headless or containerized environments where
        a localhost callback server is not accessible from the user's browser.

        The flow:
        1. Request a device code from the authorization server.
        2. Display a verification URL and user code to the user.
        3. Poll the token endpoint until the user completes authorization.
        """
        config = await self.configuration()

        device_endpoint = config.get("device_authorization_endpoint")
        if not device_endpoint:
            raise click.ClickException(
                "The identity provider does not support Device Authorization Grant (RFC 8628). "
                "The OIDC discovery document does not include a 'device_authorization_endpoint'. "
                "Contact your IdP administrator to enable device flow, or use a different login method."
            )

        token_endpoint = config["token_endpoint"]

        ssl_context: ssl.SSLContext | bool = False if self.insecure_tls else _get_ssl_context()
        connector = aiohttp.TCPConnector(ssl=ssl_context)

        async with client_session(connector=connector) as session:
            # Step 1: Request device authorization
            async with session.post(
                device_endpoint,
                data={
                    "client_id": self.client_id,
                    "scope": " ".join(self._scopes()),
                },
            ) as response:
                if response.status != 200:
                    text = await response.text()
                    raise click.ClickException(
                        f"Device authorization request failed (HTTP {response.status}): {text}"
                    )
                try:
                    device_data = await response.json()
                except (aiohttp.ContentTypeError, json.JSONDecodeError) as e:
                    raise click.ClickException(f"Device authorization response was not valid JSON: {e}") from e

            try:
                device_code = device_data["device_code"]
            except KeyError as e:
                raise click.ClickException(
                    "Device authorization response is missing the required 'device_code' field."
                ) from e
            interval = device_data.get("interval", 5)
            expires_in = device_data.get("expires_in", 600)

            # Step 2: Display verification URI to user
            verification_uri_complete = device_data.get("verification_uri_complete")
            if verification_uri_complete:
                click.echo(
                    f"To sign in, open the following URL in your browser:\n\n  {verification_uri_complete}\n", err=True
                )
            else:
                verification_uri = device_data.get("verification_uri")
                user_code = device_data.get("user_code")
                click.echo(
                    f"To sign in, open the following URL in your browser:\n\n  {verification_uri}\n\n"
                    f"Then enter the code: {user_code}\n",
                    err=True,
                )

            click.echo("Waiting for authentication...", err=True)

            # Step 3: Poll the token endpoint
            deadline = time.monotonic() + expires_in
            while time.monotonic() < deadline:
                await sleep(interval)

                async with session.post(
                    token_endpoint,
                    data={
                        "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                        "device_code": device_code,
                        "client_id": self.client_id,
                    },
                ) as token_response:
                    token_data = await token_response.json()

                    if token_response.status == 200:
                        return token_data

                    error = token_data.get("error", "")
                    if error == "authorization_pending":
                        continue
                    elif error == "slow_down":
                        interval += 5
                        continue
                    elif error == "expired_token":
                        raise click.ClickException(
                            "Device authorization has expired. Please try again."
                        )
                    elif error == "access_denied":
                        raise click.ClickException(
                            "Authorization request was denied by the user."
                        )
                    else:
                        error_description = token_data.get("error_description", "")
                        raise click.ClickException(
                            f"Device authorization failed: {error}"
                            + (f" - {error_description}" if error_description else "")
                        )

            raise click.ClickException(
                "Device authorization timed out waiting for user approval. Please try again."
            )


def decode_jwt_issuer(token: str):
    return decode_jwt(token).get("iss")


def _time_claim(token: str, claim: str) -> float | None:
    """A JWT's time claim (Unix epoch seconds), such as exp or iat, or None if it has none."""
    value = decode_jwt(token).get(claim)
    if value is not None and not isinstance(value, int | float):
        raise ValueError(f"Invalid JWT: {claim} claim is not a number: {value!r}")
    return value


def get_token_expiry(token: str) -> float | None:
    """Get token expiry timestamp (Unix epoch seconds) from JWT.

    Returns None if token doesn't have an exp claim.
    """
    return _time_claim(token, "exp")


def get_token_remaining_seconds(token: str) -> float | None:
    """Get seconds remaining until token expires.

    Returns:
        Positive value if token is still valid
        Negative value if token is expired (magnitude = how long ago)
        None if token doesn't have an exp claim
    """
    exp = get_token_expiry(token)
    if exp is None:
        return None
    return exp - time.time()


# Token expiry warning threshold in seconds (5 minutes)
TOKEN_EXPIRY_WARNING_SECONDS = 300


def _unexpired(token: str) -> bool:
    remaining = get_token_remaining_seconds(token)
    return remaining is None or remaining > 0


def _newer(saved: str, current: str | None) -> bool:
    """Whether the token saved in a config's file is newer than the config's own.

    It is when it was issued later, or without issue times to compare, when it
    expires later, even if both have expired. A login can get a token that
    expires sooner than the one it replaces. Without either time to compare, a
    different token counts as newer.
    """
    if saved == current:
        return False
    if current is None:
        return True
    for claim in ("iat", "exp"):
        saved_time, current_time = _time_claim(saved, claim), _time_claim(current, claim)
        if saved_time is not None and current_time is not None:
            return saved_time > current_time
    return True


def _set_tokens(config: ClientConfigV1Alpha1, token: str, refresh_token: str | None) -> None:
    """Replace the config's tokens, or raise ValueError and keep them when the new token's expiry cannot be read."""
    get_token_expiry(token)
    config.token, config.refresh_token = token, refresh_token


def _take_newer_saved_tokens(config: ClientConfigV1Alpha1, path: Path) -> str | None:
    """Take the access and refresh tokens saved in *path* when they are newer; return the access token taken."""
    saved = ClientConfigV1Alpha1.from_file(path)
    if saved.token is None or not _newer(saved.token, config.token):
        return None
    _set_tokens(config, saved.token, saved.refresh_token)
    return saved.token


class TokenNotSavedError(click.ClickException):
    """The config holds a refreshed token, but it could not be saved to the config's file."""


def _save_tokens(config: ClientConfigV1Alpha1, path: Path) -> None:
    """Save the config's refreshed tokens to *path*, or raise TokenNotSavedError."""
    try:
        # Only the tokens: the rest of the file may have been edited since this config was loaded
        saved = ClientConfigV1Alpha1.from_file(path)
        saved.token, saved.refresh_token = config.token, config.refresh_token
        ClientConfigV1Alpha1.save(saved, path)
    except OSError as e:
        raise TokenNotSavedError(f"Refreshed the access token, but could not save it to {path}: {e}") from e


# One refresh at a time in this process, so concurrent callers spend the
# refresh token once: the ones that waited use the token it got.
_refresh_lock = Lock()


async def take_newer_saved_tokens(config: ClientConfigV1Alpha1) -> None:
    """Take the tokens saved in the config's file when they are newer than its own.

    'jmp login' or another jmp process may have saved them. A config without a
    file has none to take.
    """
    if config.path is None:
        return
    async with _refresh_lock:
        _take_newer_saved_tokens(config, config.path)


async def refresh_client_token(config: ClientConfigV1Alpha1) -> None:
    """Replace the client's access token with a new one, and save it to the config's file.

    Newer tokens in the file (from 'jmp login' or another jmp process) are taken
    first. If that access token has not expired, it is the new one; otherwise the
    refresh token from the file is spent, since the other process rotated ours
    away when it refreshed. Issuers that rotate refresh tokens can revoke a
    session whose refresh token is used twice. On failure the config keeps the
    tokens it had, except that a new token which cannot be saved is kept, and
    TokenNotSavedError is raised.
    """
    stale = config.token
    async with _refresh_lock:
        if config.token != stale:
            return
        if config.path is not None:
            taken = _take_newer_saved_tokens(config, config.path)
            if taken is not None and _unexpired(taken):
                return
        token = config.token
        if not config.refresh_token:
            raise click.ClickException("No refresh token found. Run 'jmp login --offline-access'.")
        if token is None:
            raise click.ClickException("No access token found. Run 'jmp login --offline-access'.")
        try:
            issuer = decode_jwt_issuer(token)
        except ValueError as e:
            raise click.ClickException(f"Failed to decode JWT issuer: {e}") from e
        if issuer is None:
            raise click.ClickException("Failed to determine issuer from access token.")
        tokens = await Config(issuer=issuer, client_id="jumpstarter-cli").refresh_token_grant(config.refresh_token)
        try:
            # Issuers may keep the refresh token and leave it out of the response
            _set_tokens(config, tokens["access_token"], tokens.get("refresh_token") or config.refresh_token)
        except ValueError as e:
            raise click.ClickException(f"The issuer returned an unreadable access token: {e}") from e
        if config.path is not None:
            _save_tokens(config, config.path)


# A monitored token is refreshed when less than this many seconds remain
TOKEN_REFRESH_THRESHOLD_SECONDS = 120


class TokenEvent(IntEnum):
    """What monitor_client_token reports, ordered by severity.

    Each warning is reported once. REFRESHED is reported when the token is
    renewed (refreshed, or replaced by a login) while a warning stands.
    """

    REFRESHED = 0
    EXPIRING = 1  # within TOKEN_EXPIRY_WARNING_SECONDS; it will be refreshed
    REFRESH_FAILED = 2
    EXPIRED = 3  # and refreshing it failed


async def _refresh(config: ClientConfigV1Alpha1, remaining: float) -> TokenEvent:
    try:
        await refresh_client_token(config)
    except TokenNotSavedError as e:
        # This process goes on with the new token; the next one reads the old one from the file
        logger.warning("%s", e.message)
    except Exception:  # retried on the next check
        logger.debug("Token refresh failed", exc_info=True)
        return TokenEvent.EXPIRED if remaining <= 0 else TokenEvent.REFRESH_FAILED
    return TokenEvent.REFRESHED


def _seconds_left(config: ClientConfigV1Alpha1) -> float:
    """Seconds until the config's token expires; infinite without a token or an expiry, as neither needs refreshing."""
    remaining = get_token_remaining_seconds(config.token) if config.token else None
    return math.inf if remaining is None else remaining


async def _check_token(
    config: ClientConfigV1Alpha1, last: TokenEvent, report: Callable[[TokenEvent, float], None]
) -> tuple[TokenEvent, float]:
    """One check of monitor_client_token, given the state the last one left: the state now, and the seconds left."""
    try:
        await take_newer_saved_tokens(config)
    except (OSError, ValueError, yaml.YAMLError):
        # The token in memory still works. Once it needs refreshing, the same read
        # fails the refresh, and the user is told to log in again.
        logger.debug("Could not read newer tokens from %s", config.path, exc_info=True)
    remaining = _seconds_left(config)
    if remaining > TOKEN_EXPIRY_WARNING_SECONDS:
        state = TokenEvent.REFRESHED
    elif remaining > TOKEN_REFRESH_THRESHOLD_SECONDS:
        state = TokenEvent.EXPIRING
    else:
        state = await _refresh(config, remaining)

    clears_warning = state is TokenEvent.REFRESHED and last is not TokenEvent.REFRESHED
    if state > last or clears_warning:
        report(state, remaining)
    return state, remaining


async def monitor_client_token(
    config: ClientConfigV1Alpha1,
    report: Callable[[TokenEvent, float], None],
    *,
    task_status: TaskStatus[None] = TASK_STATUS_IGNORED,
) -> None:
    """Refresh the config's token before it expires, for as long as this runs.

    Every check first takes newer tokens from the config's file, so a login
    (or another jmp's refresh) reaches the config within one check, even while
    its own token is unexpired, or when it has no token, or none that expires.
    *report* gets each event with the seconds the token had left when it was
    checked. A failed refresh is retried on the next check. The monitor counts
    as started once its first check is done: a caller that starts it with
    TaskGroup.start() does not go on with a token that check refreshes.
    """
    state, remaining = await _check_token(config, TokenEvent.REFRESHED, report)
    task_status.started()
    while True:
        await sleep(30 if remaining > TOKEN_REFRESH_THRESHOLD_SECONDS else 5)
        state, remaining = await _check_token(config, state, report)


def format_duration(seconds: float) -> str:
    """Format a duration in seconds as a human-readable string.

    Args:
        seconds: Duration in seconds (can be negative for past times)

    Returns:
        Formatted string like "2h 30m" or "5m 10s"
    """
    abs_seconds = abs(seconds)
    hours = int(abs_seconds // 3600)
    mins = int((abs_seconds % 3600) // 60)
    secs = int(abs_seconds % 60)

    if hours > 0:
        return f"{hours}h {mins}m"
    if mins > 0:
        return f"{mins}m {secs}s"
    return f"{secs}s"
