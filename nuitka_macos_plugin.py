"""Nuitka user plugin: bundle Homebrew dylibs linked by pycairo on macOS (T-031).

pycairo (transitive dependency of svglib -> rlpycairo) has no wheels on PyPI
and is built from sdist against Homebrew cairo on GitHub's macOS runners, so
``cairo/_cairo*.so`` links to ``/opt/homebrew/opt/cairo/lib/libcairo.2.dylib``.
Nuitka 2.8.x filters dependencies outside the Python tree, then its macOS
rpath fixup expects every referenced dylib among the standalone entry points
and aborts with "problem with dependency scan". Allowing outside dependencies
for the cairo packages keeps the dylibs in the standalone onedir bundle.
"""

from __future__ import annotations

from nuitka.plugins.PluginBase import NuitkaPluginBase

_CAIRO_PACKAGES = ("cairo", "rlpycairo")


def patch_dll_files_plugin() -> None:
    """Allow Nuitka's dll-files plugin to collect Homebrew dylibs for cairo."""
    from nuitka.plugins.standard.DllFilesPlugin import NuitkaPluginDllFiles

    original = NuitkaPluginDllFiles.decideAllowOutsideDependencies
    if getattr(original, "_imgconv_cairo_outside", False):
        return

    def decideAllowOutsideDependencies(self, module_name):
        if module_name is not None and module_name.asString().split(".", 1)[0] in _CAIRO_PACKAGES:
            return True
        return original(self, module_name)

    decideAllowOutsideDependencies._imgconv_cairo_outside = True
    NuitkaPluginDllFiles.decideAllowOutsideDependencies = decideAllowOutsideDependencies


class ImgconvMacOSDylibPlugin(NuitkaPluginBase):
    """Nuitka user plugin enabling Homebrew cairo dylib bundling on macOS."""

    plugin_name = "imgconv-macos-dylibs"
    plugin_desc = "Allow bundling Homebrew dylibs linked by pycairo on macOS"
    plugin_category = "feature"

    def __init__(self):
        patch_dll_files_plugin()
