import pytest


def pytest_collection_modifyitems(items):
    # These fixtures pull the test flasher bundle from quay.io.
    for item in items:
        if {"complete_flasher", "new_session"} & set(getattr(item, "fixturenames", ())):
            item.add_marker(pytest.mark.internet)
