"""Nuitka user plugin: retry Windows PE resource updates on anti-virus locks.

On Windows 11, Windows Defender and other real-time scanners routinely open
the freshly linked executable for inspection while Nuitka post-processing
patches its PE resources.  ``BeginUpdateResourceW`` then fails with WinError
110 (``ERROR_OPEN_FAILED``, reported by Nuitka as ``errno`` 22) or WinError 5
(``ERROR_ACCESS_DENIED``).  Nuitka's built-in retry wrapper only allows five
attempts one second apart, which is not enough for a large standalone GUI
executable (e.g. ``imgconv-gui.exe``); post-processing then aborts with
``Failed to add resources ... the result is unusable``.

This plugin replaces Nuitka's ``addResourceToFile`` with a version that keeps
the same Win32 resource workflow but retries with a much larger budget and
reports the underlying WinError.  Attempts and delay can be tuned through
``IMGCONV_NUITKA_RESOURCE_RETRIES`` and
``IMGCONV_NUITKA_RESOURCE_RETRY_DELAY``.
"""

from __future__ import annotations

import os
import sys
import time

from nuitka.plugins.PluginBase import NuitkaPluginBase

DEFAULT_RESOURCE_ATTEMPTS = 60
DEFAULT_RESOURCE_RETRY_DELAY = 1.0
RETRIES_ENV = "IMGCONV_NUITKA_RESOURCE_RETRIES"
DELAY_ENV = "IMGCONV_NUITKA_RESOURCE_RETRY_DELAY"


def _configured_attempts(attempts: int | None) -> int:
    if attempts is not None:
        return max(1, int(attempts))
    raw = os.environ.get(RETRIES_ENV)
    try:
        value = int(raw) if raw else DEFAULT_RESOURCE_ATTEMPTS
    except ValueError:
        value = DEFAULT_RESOURCE_ATTEMPTS
    return max(1, value)


def _configured_delay(delay: float | None) -> float:
    if delay is not None:
        return max(0.0, float(delay))
    raw = os.environ.get(DELAY_ENV)
    try:
        value = float(raw) if raw else DEFAULT_RESOURCE_RETRY_DELAY
    except ValueError:
        value = DEFAULT_RESOURCE_RETRY_DELAY
    return max(0.0, value)


def _discard_update_resource(update_handle) -> None:
    """Abandon an in-progress resource update and release the file handle."""
    import ctypes
    import ctypes.wintypes

    EndUpdateResource = ctypes.windll.kernel32.EndUpdateResourceA
    EndUpdateResource.argtypes = (ctypes.wintypes.HANDLE, ctypes.wintypes.BOOL)
    EndUpdateResource.restype = ctypes.wintypes.BOOL
    EndUpdateResource(update_handle, True)


def _format_error(exc: OSError) -> str:
    winerror = getattr(exc, "winerror", None)
    if winerror is not None:
        return f"WinError {winerror} (errno {exc.errno}): {exc}"
    return f"errno {exc.errno}: {exc}"


def add_resource_to_file(
    target_filename,
    data,
    resource_kind,
    lang_id,
    res_name,
    logger,
    attempts: int | None = None,
    delay: float | None = None,
) -> None:
    """Add one PE resource, retrying while another process scans the file."""
    if os.name == "nt":
        # Nuitka's helpers reference ``ctypes.wintypes`` without importing it;
        # other Nuitka modules usually import it first, but do not rely on it.
        import ctypes.wintypes  # noqa: F401

    from nuitka.utils import WindowsResources

    retry_attempts = _configured_attempts(attempts)
    retry_delay = _configured_delay(delay)
    for attempt in range(1, retry_attempts + 1):
        update_handle = None
        try:
            update_handle = WindowsResources._openFileWindowsResources(target_filename)
            WindowsResources._updateWindowsResource(
                update_handle, resource_kind, res_name, lang_id, data
            )
            WindowsResources._closeFileWindowsResources(update_handle)
            update_handle = None
        except OSError as exc:
            if update_handle is not None:
                try:
                    _discard_update_resource(update_handle)
                except Exception:  # noqa: BLE001 - best-effort cleanup
                    pass
            logger.warning(
                f"Failed to add resources to file '{target_filename}' in attempt "
                f"{attempt}/{retry_attempts}: {_format_error(exc)}"
            )
            if attempt >= retry_attempts:
                logger.sysexit(
                    f"Failed to add resources to file '{target_filename}', "
                    "the result is unusable."
                )
                return
            logger.warning(
                f"Retrying after {retry_delay:.1f} second(s); another process such as "
                "Windows Defender may be scanning the executable."
            )
            if retry_delay > 0:
                time.sleep(retry_delay)
            continue
        else:
            if attempt != 1:
                logger.warning(
                    f"Succeeded with add resources to file '{target_filename}' in "
                    f"attempt {attempt}."
                )
            return


def patch_add_resource_to_file() -> None:
    """Patch Nuitka's resource updater, including already-bound references."""
    from nuitka.utils import WindowsResources

    original = WindowsResources.addResourceToFile
    if getattr(original, "_imgconv_windows_retry", False):
        return
    add_resource_to_file._imgconv_windows_retry = True
    WindowsResources.addResourceToFile = add_resource_to_file
    # PostProcessing/Onefile import ``addResourceToFile`` by name; Nuitka's
    # MainControl imports PostProcessing before user plugins are loaded.
    for module in list(sys.modules.values()):
        if module is None:
            continue
        try:
            if getattr(module, "addResourceToFile", None) is original:
                setattr(module, "addResourceToFile", add_resource_to_file)
        except Exception:  # noqa: BLE001 - some proxies reject attribute access
            continue


class ImgconvWindowsResourcePlugin(NuitkaPluginBase):
    """Nuitka user plugin making Windows resource updates resilient to AV scans."""

    plugin_name = "imgconv-windows-resource-retry"
    plugin_desc = "Retry Windows PE resource updates when anti-virus locks the executable"
    plugin_category = "feature"

    def __init__(self):
        patch_add_resource_to_file()
