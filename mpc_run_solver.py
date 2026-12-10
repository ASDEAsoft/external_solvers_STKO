def run(wdir, command, script, np, do_pause, extra_args=''):
	# extra_args is appended verbatim after the two positional arguments every
	# solver kit agrees on ("<command>" "<script>" <np>), for flags that belong
	# to the kit rather than to the model -- today the OpenSeesMP launcher's
	# -log and -tee. It stays optional: other callers pass five arguments.
	import os
	import subprocess
	import platform

	tail = ' {}'.format(extra_args) if extra_args else ''

	def error():
		raise Exception(
			'Run Solver function not yet implemented for platform: {} - {}'.format(
				platform.system(), 
				platform.dist()))
	
	def getfiles(directory):
		return [f for f in os.listdir(directory) if os.path.isfile(os.path.join(directory, f))]

	runner_base_name = 'RunSolver'
	monitor_base_name = 'LaunchSTKOMonitor'
	
	if platform.system() == 'Linux':
		
		# create and launch solver runner script
		runner_name = '{}.sh'.format(runner_base_name)
		fname = os.path.join(wdir, runner_name)
		with open(fname, 'w+') as f:
			f.write('#!/bin/sh\n')
			f.write('"{}" "{}" {}{}\n'.format(command, script, np, tail))
			if do_pause:
				f.write('read -p "Press [Enter] key to continue..." dummy')
		os.chmod(fname, 0o777)
		#subprocess.Popen(['gnome-terminal', '--', './{}'.format(runner_name)], cwd=wdir)
		subprocess.Popen(['xterm', './{}'.format(runner_name)], cwd=wdir)
		# launch monitor
		monitor_name = '{}.sh'.format(monitor_base_name)
		if monitor_name in getfiles(wdir):
			subprocess.Popen(['sh', './{}'.format(monitor_name)], cwd=wdir)
		
		
	elif platform.system() == 'Windows':
		# create and launch solver runner script
		runner_name = '{}.bat'.format(runner_base_name)
		fname = os.path.join(wdir, runner_name)
		with open(fname, 'w+') as f:
			f.write('"{}" "{}" {}{}'.format(command.replace('/', '\\'), script.replace('/', '\\'), np, tail))
			if do_pause:
				f.write(' & pause')
			else:
				f.write('\n')
		# full paths taken before the chdir, which would change what a relative wdir means
		runner_path = os.path.abspath(fname)
		monitor_name = '{}.bat'.format(monitor_base_name)
		monitor_path = os.path.abspath(os.path.join(wdir, monitor_name))
		current_wdir = os.getcwd()
		try:
			os.chdir(wdir)
			# By full path, not by name: Windows looks for a bare name in the current
			# directory only while NoDefaultCurrentDirectoryInExePath is unset, and with
			# it set the launch failed with nothing shown and no solver started. The
			# chdir stays: the runner's script path is relative to wdir.
			subprocess.Popen(runner_path)
			# launch monitor
			if os.path.isfile(monitor_path):
				subprocess.Popen(monitor_path, creationflags=0x08000000)
		finally:
			os.chdir(current_wdir)
	
	elif platform.system() == 'Darwin':
		# macOS: same idea as Linux, but there is no xterm by default. Launch a
		# ".command" runner in Terminal.app (the macOS equivalent of the visible
		# solver-progress window). The runner cd's into wdir first so the (relative)
		# script path and the monitor launcher resolve, then invokes the solver.
		runner_name = '{}.command'.format(runner_base_name)
		fname = os.path.join(wdir, runner_name)
		with open(fname, 'w+') as f:
			f.write('#!/bin/sh\n')
			f.write('cd "{}"\n'.format(wdir))
			f.write('"{}" "{}" {}{}\n'.format(command, script, np, tail))
			if do_pause:
				f.write('read -p "Press [Enter] key to continue..." dummy\n')
		os.chmod(fname, 0o777)
		# `open -a Terminal <file>` opens a new Terminal window running the .command.
		subprocess.Popen(['open', '-a', 'Terminal', fname])
		# launch monitor (its own Qt window; no terminal needed) — same as Linux
		monitor_name = '{}.sh'.format(monitor_base_name)
		if monitor_name in getfiles(wdir):
			subprocess.Popen(['sh', './{}'.format(monitor_name)], cwd=wdir)

	else:
		# todo: implement for other platforms
		error()
