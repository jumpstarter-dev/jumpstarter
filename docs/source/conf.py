# Configuration file for the Sphinx documentation builder.
#
# For the full list of built-in configuration values, see the documentation:
# https://www.sphinx-doc.org/en/master/usage/configuration.html

# - Project information -----------------------------------------------------
# https://www.sphinx-doc.org/en/master/usage/configuration.html#project-information

import asyncio
import os
import sys
import tomllib
from pathlib import Path

from jumpstarter_kubernetes.controller import get_latest_compatible_controller_version

os.environ["TERM"] = "dumb"

sys.path.insert(0, os.path.abspath("../python"))
sys.path.insert(0, os.path.abspath("_ext"))

project = "jumpstarter"
copyright = "2026, Jumpstarter Contributors"
author = "Jumpstarter Contributors"

# - General configuration ---------------------------------------------------
# https://www.sphinx-doc.org/en/master/usage/configuration.html#general-configuration

extensions = [
    "sphinxcontrib.mermaid",
    "sphinxcontrib.programoutput",
    "myst_parser",
    "sphinx.ext.autodoc",
    "sphinx.ext.doctest",
    "sphinx_click",
    "sphinx_substitution_extensions",
    "sphinx_copybutton",
    "sphinx_inline_tabs",
    "typography",
    "driver_index",
]

# The autodoc rewrite in Sphinx 9 writes parsed annotations back onto
# pydantic.BaseModel, so models with extra="allow" (mcp_types, imported by
# jumpstarter_mcp) fail to import: https://github.com/sphinx-doc/sphinx/issues/14337
autodoc_use_legacy_class_based = True

templates_path = ["_templates"]

smartquotes = False

JMP_SHELL_PROMPT_GLYPHS = "\u26a1\u27a4"
README_HIGHLIGHT_ICONS = "\U0001f9ea\U0001f50c\U0001f40d\U0001f310\u2699\U0001f512\u2638\U0001f4bb\ufe0f"
SPANISH_KEYBOARD_EXAMPLE = "\u00f1"
typography_allowed = JMP_SHELL_PROMPT_GLYPHS
typography_allowed_per_document = {
    "index": README_HIGHLIGHT_ICONS,
    "reference/package-apis/drivers/nanokvm-usb": SPANISH_KEYBOARD_EXAMPLE,
}

exclude_patterns = []

mermaid_version = "10.9.1"
mermaid_init_js = ""

suppress_warnings = [
    "ref.class",
]

# - Options for HTML output -------------------------------------------------
# https://www.sphinx-doc.org/en/master/usage/configuration.html#options-for-html-output

html_theme = "furo"
html_title = "Jumpstarter Documentation"
html_logo = "_static/img/logo-light-theme.svg"
html_favicon = "_static/img/favicon.png"
html_show_sphinx = False


def get_controller_version():
    name = os.getenv("SPHINX_MULTIVERSION_NAME")
    if name == "main" or name is None:
        version = None
    elif name.startswith("release-"):
        version = name.removeprefix("release-")
    else:
        version = None

    return asyncio.run(get_latest_compatible_controller_version(client_version=version))


def get_index_url():
    name = os.getenv("SPHINX_MULTIVERSION_NAME")
    if name is None:
        return "https://pkg.jumpstarter.dev/simple"
    else:
        return "https://pkg.jumpstarter.dev/{}/simple".format(name)


myst_heading_anchors = 3
myst_enable_extensions = [
    "substitution",
]
_install_sh = Path(__file__).resolve().parents[2].joinpath("python/install.sh").read_text()
_stable_branch = next(
    line.split('"')[1]
    for line in _install_sh.splitlines()
    if line.startswith("DEFAULT_SOURCE=")
)

myst_substitutions = {
    "stable_branch": _stable_branch,
    "stable_branch_index": f"[{_stable_branch}](https://pkg.jumpstarter.dev/{_stable_branch})",
    "stable_branch_install_cmd": f"`./install.sh -s {_stable_branch}`",
    "stable_branch_code": f"`{_stable_branch}`",
    "requires_python": tomllib.loads(
        Path(__file__).resolve().parents[2]
        .joinpath("python/packages/jumpstarter/pyproject.toml")
        .read_text()
    )["project"]["requires-python"],
    "version": "latest",
    "controller_version": get_controller_version(),
    "index_url": get_index_url(),
}

doctest_test_doctest_blocks = ""

html_js_files = ["js/theme-toggle.js", "js/mermaid-theme.js", "js/glossary-tooltips.js", "js/asciinema-player.min.js", "js/version-selector.js"]
html_static_path = ["_static"]
html_css_files = ["css/custom.css", "css/asciinema-player.css"]
html_sidebars = {
    "**": [
        "sidebar/brand.html",
        "sidebar/search.html",
        "sidebar/scroll-start.html",
        "sidebar/navigation.html",
        "sidebar/scroll-end.html",
    ]
}
html_theme_options = {
    "sidebar_hide_name": True,
    "top_of_page_button": "edit",
}

# sphinx-copybutton config
copybutton_prompt_text = r">>> |\.\.\. |\$ |In \[\d*\]: | {2,5}\.\.\.: | {5,8}: "
copybutton_prompt_is_regexp = True
copybutton_only_copy_prompt_lines = True
copybutton_line_continuation_character = "\\"

# matrix.to uses client-side fragment routing; anchor checks are false positives.
linkcheck_anchors_ignore_for_url = [r"^https://matrix\.to/"]
