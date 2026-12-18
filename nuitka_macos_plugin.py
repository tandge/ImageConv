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


def _find_dll_files_plugin_class():
    """Return the live Nuitka dll-files plugin class.

    Nuitka loads standard plugins under bare module names (``DllFilesPlugin``),
    so importing ``nuitka.plugins.standard.DllFilesPlugin`` would yield a
    different class object whose patch never takes effect.
    """
    from nuitka.plugins import Plugins as plugins_module

    for plugin in plugins_module.getActivePlugins():
        if getattr(plugin, "plugin_name", None) == "dll-files":
            return type(plugin)
    registered = plugins_module.plugin_name2plugin_classes.get("dll-files")
    if registered is not None:
        return registered[0]
    return None


def patch_dll_files_plugin() -> None:
    """Allow Nuitka's dll-files plugin to collect Homebrew dylibs for cairo."""
    plugin_class = _find_dll_files_plugin_class()
    if plugin_class is None:
        return
    original = plugin_class.decideAllowOutsideDependencies
    if getattr(original, "_imgconv_cairo_outside", False):
        return

    def decideAllowOutsideDependencies(self, module_name):
        if module_name is not None and module_name.asString().split(".", 1)[0] in _CAIRO_PACKAGES:
            return True
        return original(self, module_name)

    decideAllowOutsideDependencies._imgconv_cairo_outside = True
    plugin_class.decideAllowOutsideDependencies = decideAllowOutsideDependencies


class ImgconvMacOSDylibPlugin(NuitkaPluginBase):
    """Nuitka user plugin enabling Homebrew cairo dylib bundling on macOS."""

    plugin_name = "imgconv-macos-dylibs"
    plugin_desc = "Allow bundling Homebrew dylibs linked by pycairo on macOS"
    plugin_category = "feature"

    def __init__(self):
        patch_dll_files_plugin()
