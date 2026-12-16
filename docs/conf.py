"""Sphinx configuration: the Corra SDK for Python API reference."""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.abspath(".."))

from corra import __version__  # noqa: E402

project = "Corra SDK for Python"
author = "Timefiber Co. Nigeria Limited"
copyright = "2026, Timefiber Co. Nigeria Limited"  # noqa: A001
release = __version__
version = ".".join(__version__.split(".")[:2])

extensions = [
    "sphinx.ext.autodoc",
    "sphinx.ext.napoleon",
    "sphinx.ext.intersphinx",
]
autodoc_member_order = "bysource"
autodoc_typehints = "signature"
autodoc_typehints_format = "short"
autodoc_class_signature = "separated"
autodoc_default_options = {"members": True, "show-inheritance": True}
napoleon_google_docstring = True
napoleon_numpy_docstring = False
napoleon_use_ivar = True  # attributes as fields: no duplicate objects next to the annotations
intersphinx_mapping = {"python": ("https://docs.python.org/3", None)}
intersphinx_disabled_reftypes = ["*"]
nitpicky = False
suppress_warnings = ["ref.python", "docutils"]

html_theme = "furo"
html_title = f"Corra SDK for Python {release} API reference"
html_static_path: list = []
html_show_sourcelink = False
html_copy_source = False  # the served reference needs no .rst sources
html_theme_options = {
    "light_css_variables": {"color-brand-primary": "#1263E9", "color-brand-content": "#1263E9", "color-foreground-primary": "#0A1856"},
    "dark_css_variables": {"color-brand-primary": "#08CBE9", "color-brand-content": "#08CBE9"},
}
