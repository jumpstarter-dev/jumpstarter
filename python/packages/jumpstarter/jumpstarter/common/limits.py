"""Shared JEP-0013 ``extra_fields`` limits.

Mirrors the Telemetry service (``controller/internal/service/telemetry_service.go``):
it truncates and caps server-side, so client-side handlers and the driver must
produce no more than the service will accept. Names match the service:

* ``maxExtraFields``  -> :data:`MAX_EXTRA_FIELDS`  (16)
* ``maxKeyLen``       -> :data:`MAX_KEY_LENGTH`    (64)
* ``maxValueLen``     -> :data:`MAX_VALUE_LENGTH`  (256)
"""

MAX_EXTRA_FIELDS = 16
MAX_KEY_LENGTH = 64
MAX_VALUE_LENGTH = 256
