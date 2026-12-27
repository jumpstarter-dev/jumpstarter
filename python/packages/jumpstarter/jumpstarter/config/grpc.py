from collections.abc import Callable

import grpc

from .common import ObjectMeta


def call_credentials(kind: str, metadata: ObjectMeta, token: Callable[[], str]):
    """Identify the caller, with a bearer token read from *token* for every call."""

    def metadata_call_credentials(context: grpc.AuthMetadataContext, callback: grpc.AuthMetadataPluginCallback):
        callback(
            [
                ("jumpstarter-kind", kind),
                ("jumpstarter-namespace", metadata.namespace),
                ("jumpstarter-name", metadata.name),
                ("authorization", f"Bearer {token()}"),
            ],
            None,
        )

    return grpc.metadata_call_credentials(metadata_call_credentials)
