"""
stko_child_python.py
--------------------
Write the Windows launcher of a standalone Python app that STKO copies next to
an analysis (STKOMonitor, STKOEdpMonitor) so that it starts with the SAME
Python, PySide and Qt the running STKO uses.

Why the launcher is baked here and not resolved at launch time
--------------------------------------------------------------
The generic launchers (STKOMonitor.bat, STKOEdpMonitor.bat) find the
interpreter through STKO_INSTALL_DIR. That variable is machine-wide (the
installer writes it in HKLM/HKCU), not per process, so it names whichever
STKO was installed last:

* a develop build inherits the installed STKO's value and starts the monitor
  with an interpreter whose PySide does not match (Qt 5 / PySide2 against
  Qt 6 / PySide6), or with no interpreter at all;
* with STKO and STKO Pro both installed, one of them gets the other's Python.

A develop build has no python.exe next to its executable either (the embedded
interpreter is a system Python, sys.base_prefix), and its Qt DLLs live in the
Qt installation, which Python >= 3.8 does not find through PATH when it loads
an extension module: only os.add_dll_directory makes them visible.

The process that writes the launcher is the one that knows all of this, so it
writes absolute paths. The app's Main reads them back from the STKO_CHILD_*
variables the launcher sets. The macOS branch of monitor.py does the same.
"""
import os
import sys


# read by STKOMonitorMain.py / STKOEdpMonitorMain.py
ENV_PACKAGES = 'STKO_CHILD_PACKAGES'
ENV_DLL_DIRS = 'STKO_CHILD_DLL_DIRS'


def _first_existing(paths):
	for p in paths:
		if p and os.path.isfile(p):
			return os.path.normpath(p)
	return None


def _python_exe():
	# pythonw first: no console window behind the app. Next to the executable
	# in an installed STKO, in sys.base_prefix in a develop build (where
	# sys.executable is STKO itself).
	candidates = []
	for base in (os.path.dirname(sys.executable), sys.base_prefix):
		if base:
			candidates.append(os.path.join(base, 'pythonw.exe'))
			candidates.append(os.path.join(base, 'python.exe'))
	return _first_existing(candidates)


def _pyside():
	# the PySide STKO itself has imported, or can import: PySide6 on Qt 6,
	# PySide2 on Qt 5
	for name in ('PySide6', 'PySide2'):
		mod = sys.modules.get(name)
		if mod is None:
			try:
				mod = __import__(name)
			except Exception:
				continue
		return mod
	return None


def _loaded_module_dir(dll_names):
	# the directory a DLL loaded in THIS process comes from
	try:
		import ctypes
		from ctypes import wintypes
		k32 = ctypes.WinDLL('kernel32', use_last_error=True)
		k32.GetModuleHandleW.restype = wintypes.HMODULE
		k32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
		k32.GetModuleFileNameW.argtypes = [wintypes.HMODULE, wintypes.LPWSTR, wintypes.DWORD]
		for name in dll_names:
			h = k32.GetModuleHandleW(name)
			if not h:
				continue
			buf = ctypes.create_unicode_buffer(32768)
			if k32.GetModuleFileNameW(h, buf, len(buf)):
				return os.path.dirname(buf.value)
	except Exception:
		pass
	return None


def _qt_plugins_dir(pyside):
	try:
		qtcore = __import__(pyside.__name__ + '.QtCore', fromlist=['QLibraryInfo'])
		info = qtcore.QLibraryInfo
		if hasattr(info, 'path'):  # Qt 6
			p = info.path(info.LibraryPath.PluginsPath)
		else:  # Qt 5
			p = info.location(info.PluginsPath)
		if p and os.path.isdir(p):
			return os.path.normpath(p)
	except Exception:
		pass
	return None


def child_runtime():
	"""The interpreter, packages directory, DLL directories and Qt plugins
	directory of the running STKO, as a dict; None if the interpreter or the
	PySide package cannot be found (the caller then writes the generic
	launcher)."""
	if sys.platform != 'win32':
		return None
	python = _python_exe()
	pyside = _pyside()
	if python is None or pyside is None:
		return None
	packages = os.path.normpath(os.path.dirname(os.path.dirname(os.path.abspath(pyside.__file__))))
	dll_dirs = []
	for d in (_loaded_module_dir(('Qt6Core.dll', 'Qt5Core.dll')),
			  os.path.dirname(os.path.abspath(sys.executable))):
		if d:
			d = os.path.normpath(d)
			if os.path.isdir(d) and d.lower() not in [x.lower() for x in dll_dirs]:
				dll_dirs.append(d)
	return {
		'python': python,
		'packages': packages,
		'dll_dirs': dll_dirs,
		'qt_plugins': _qt_plugins_dir(pyside),
	}


def write_windows_launcher(path, app_dirname, main_py, generic_bat):
	"""Write the launcher *path* (e.g. <out>/LaunchSTKOMonitor.bat) that starts
	<out>/<app_dirname>/<main_py> with the running STKO's Python. Falls back to
	<app_dirname>/<generic_bat> when that Python is not on this machine (a run
	directory copied elsewhere), and writes only that generic call when the
	runtime cannot be resolved here."""
	generic = '.\\{}\\{}'.format(app_dirname, generic_bat)
	rt = None
	try:
		rt = child_runtime()
	except Exception:
		rt = None
	if rt is None:
		body = generic
	else:
		lines = [
			'@echo off',
			'REM written by STKO: the Python, PySide and Qt of the STKO that wrote this run',
			'REM the paths below are written in UTF-8',
			'chcp 65001 >nul',
			'set "{}={}"'.format(ENV_PACKAGES, rt['packages']),
			'set "{}={}"'.format(ENV_DLL_DIRS, os.pathsep.join(rt['dll_dirs'])),
		]
		if rt['qt_plugins']:
			lines.append('set "QT_PLUGIN_PATH={}"'.format(rt['qt_plugins']))
		lines += [
			'if exist "{}" ('.format(rt['python']),
			'\tstart "" "{}" "%~dp0{}\\{}"'.format(rt['python'], app_dirname, main_py),
			') else (',
			'\tcall "%~dp0{}\\{}"'.format(app_dirname, generic_bat),
			')',
		]
		body = '\r\n'.join(lines) + '\r\n'
	# newline='' : the CRLF above go to disk as they are
	with open(path, 'w', encoding='utf-8', newline='') as f:
		f.write(body)
	return rt is not None
