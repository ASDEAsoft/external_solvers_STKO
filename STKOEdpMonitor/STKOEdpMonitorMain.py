"""
Entry point of the STKO EDP Monitor standalone app.

Run in the suite ROOT directory (the launcher ``cd``s there): the plot widget
polls ``.edp`` records + ``runs.json`` in ``os.getcwd()`` and aggregates them
live. Mirrors STKOMonitorMain: it finds PySide6 / matplotlib / numpy and the Qt
DLLs through ``STKO_INSTALL_DIR`` when started by STKO, and adds its own bundle
directory to ``sys.path`` so the flat imports (STKOEdpMonitorWindow,
nlth_edp_aggregate, edp_realtime) resolve regardless of the working directory.
"""
import os
import sys


def run():
    from PySide6.QtCore import QLocale
    from PySide6.QtWidgets import QApplication
    from STKOEdpMonitorWindow import STKOEdpMonitorWindow
    from stko_theme import apply_theme
    app = QApplication(sys.argv)
    apply_theme(app)                     # light or dark, from STKO_THEME
    def_locale = QLocale(QLocale.English, QLocale.AnyCountry)
    def_locale.setNumberOptions(
        QLocale.OmitGroupSeparator | QLocale.RejectGroupSeparator)
    QLocale.setDefault(def_locale)
    form = STKOEdpMonitorWindow()
    form.show()
    sys.exit(app.exec())


# PySide6's own qt.conf points at the Qt a PyPI wheel carries; STKO's PySide6
# runs on STKO's Qt, so let Qt find its plugins where it really is. Must come
# before the first PySide6 import (STKO sets it too; a manual run does not).
os.environ.setdefault('PYSIDE_DISABLE_INTERNAL_QT_CONF', '1')

# the bundle directory holds the flat-imported modules
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Find STKO's packages (PySide6, matplotlib, numpy) and the Qt DLLs they load.
# STKO_CHILD_* are set by the launcher STKO writes next to the run
# (external_solvers/stko_child_python.py) and name the very STKO that wrote it.
# STKO_INSTALL_DIR is the machine-wide fallback of older launchers and of a
# manual start: it names the STKO installed last, which may not be this one.
_dll_handles = []


def _add_dll_dirs(dirs):
    for d in dirs:
        if not d or not os.path.isdir(d):
            continue
        # Python >= 3.8 does not search PATH for the dependencies of an
        # extension module: only add_dll_directory makes them visible
        if hasattr(os, "add_dll_directory"):
            try:
                _dll_handles.append(os.add_dll_directory(d))
            except OSError:
                pass
        os.environ["PATH"] = "{}{}{}".format(d, os.pathsep, os.environ.get("PATH", ""))


if os.environ.get("STKO_CHILD_PACKAGES"):
    sys.path.insert(0, os.environ["STKO_CHILD_PACKAGES"])
    _add_dll_dirs(os.environ.get("STKO_CHILD_DLL_DIRS", "").split(os.pathsep))
elif "STKO_INSTALL_DIR" in os.environ:
    stko_dir = os.environ["STKO_INSTALL_DIR"]
    sys.path.insert(0, "{}/python_packages".format(stko_dir))
    _add_dll_dirs([stko_dir])

run()
