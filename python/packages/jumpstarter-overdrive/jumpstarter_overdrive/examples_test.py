from pathlib import Path

import pytest

from .config import RunConfig
from .runner import select_scenarios

EXAMPLES = Path(__file__).parent.parent / "examples"


@pytest.mark.parametrize("path", sorted(EXAMPLES.glob("*.yaml")), ids=lambda path: path.name)
def test_example_configs_load_and_expand(path):
    config = RunConfig.load(path)
    selected = select_scenarios(config, (), ())
    assert selected
    assert all(steps for _, steps in selected)
