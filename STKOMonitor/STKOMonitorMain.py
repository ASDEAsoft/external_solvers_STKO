import sys
import os

def run():
	from PySide6.QtCore import QLocale
	from PySide6.QtWidgets import QApplication
	from STKOMonitorWindow import STKOMonitorWindow
	from stko_theme import apply_theme
	# Create the Qt Application
	app = QApplication(sys.argv)
	# Light or dark, from the STKO_THEME variable STKO sets before
	# launching us. This window runs in its own process, so it has to
	# theme itself -- nothing of STKO's own styling can reach it.
	apply_theme(app)
	# Create the english QLocale
	def_locale = QLocale(QLocale.English, QLocale.AnyCountry)
	def_locale.setNumberOptions(QLocale.OmitGroupSeparator | QLocale.RejectGroupSeparator)
	QLocale.setDefault(def_locale)
	# Create and show the form
	form = STKOMonitorWindow()
	form.show()
	sys.exit(app.exec())

# PySide6's own qt.conf points at the Qt a PyPI wheel carries; STKO's PySide6
# runs on STKO's Qt, so let Qt find its plugins where it really is. Must come
# before the first PySide6 import (STKO sets it too; a manual run does not).
os.environ.setdefault('PYSIDE_DISABLE_INTERNAL_QT_CONF', '1')

# add current direcotry
sys.path.insert(0, os.path.dirname(__file__))

# Find STKO's packages (PySide6, matplotlib, ...) and the Qt DLLs they load.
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
		if hasattr(os, 'add_dll_directory'):
			try:
				_dll_handles.append(os.add_dll_directory(d))
			except OSError:
				pass
		os.environ['PATH'] = '{}{}{}'.format(d, os.pathsep, os.environ.get('PATH', ''))

if os.environ.get('STKO_CHILD_PACKAGES'):
	sys.path.insert(0, os.environ['STKO_CHILD_PACKAGES'])
	_add_dll_dirs(os.environ.get('STKO_CHILD_DLL_DIRS', '').split(os.pathsep))
elif 'STKO_INSTALL_DIR' in os.environ:
	stko_dir = os.environ['STKO_INSTALL_DIR']
	sys.path.insert(0, '{}/python_packages'.format(stko_dir))
	_add_dll_dirs([stko_dir])

run()