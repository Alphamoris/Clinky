"""Drive look/act/verify/net through a real REPL worker on headless Chrome against the fixtures. No model."""

import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from fixtures import Fixtures  # noqa: E402

CHROME = r'C:\Program Files\Google\Chrome\Application\chrome.exe'


def launch_chrome() -> tuple[subprocess.Popen, str, str]:
	"""A headless Chrome on a free port and a throwaway profile: (process, profile dir, browser websocket URL)."""
	with socket.socket() as s:
		s.bind(('127.0.0.1', 0))
		port = s.getsockname()[1]
	profile = tempfile.mkdtemp()
	args = [CHROME, '--headless=new', f'--remote-debugging-port={port}', f'--user-data-dir={profile}', '--no-first-run']
	proc = subprocess.Popen([*args, 'about:blank'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
	for _ in range(100):
		try:
			return (
				proc,
				profile,
				json.load(urllib.request.urlopen(f'http://127.0.0.1:{port}/json/version'))['webSocketDebuggerUrl'],
			)
		except OSError:
			time.sleep(0.1)
	proc.kill()
	raise SystemExit('Chrome did not start')


async def main() -> None:
	from browser_harness import admin

	from browser_use.repl.session import Repl

	proc, profile, ws = launch_chrome()
	name = f'busmoke{os.getpid()}'
	admin.ensure_daemon(name=name, env={'BU_CDP_WS': ws})
	os.environ['BU_NAME'] = name
	fx = Fixtures()
	ws_dir = Path(tempfile.mkdtemp())
	repl = Repl(ws_dir, smart_actions=True)
	b = fx.base

	async def cell(code: str, t: float = 60) -> str:
		r = await repl.call('exec', code, t)
		out = (r['output'] + (f'\nERROR: {r["error"]}' if r['error'] else '')).strip()
		print(f'>>> {code}\n{out}\n')
		return out

	try:
		await cell(f'goto_url({b + "/catalog"!r}); wait_for_load()')
		await cell("act('fill', 'Search items', value='Item 023', expect='text:1 items')")
		await cell("act('click', 'Open', role='button', expect='text:Reference code')")
		await cell("look(text=True, near='Reference code')")
		await cell('net.find()')
		await cell("net.search('Item 023')")
		await cell("net.query('/api/items', where={'name': 'Item 023'}, fields=['name', 'code'])")
		# repeated names: two Save buttons
		await cell(f'goto_url({b + "/settings"!r}); wait_for_load()')
		await cell("act('click', 'Save')")
		await cell("act('fill', 'Display name', value='Dana Q', expect='value:Dana Q')")
		await cell("act('select', 'Language', value='Deutsch', expect='value:Deutsch')")
		await cell("act('click', 'Save', near='Profile', expect='request:POST /api/settings/profile')")
		await cell("act('click', 'Save', near='Profile', expect='request:POST /api/settings/profile')")  # skipped
		await cell("act('check', 'Email alerts', expect='checked:true')")
		await cell("act('click', 'Weekly', role='radio', expect='checked:true')")
		await cell("act('click', 'Save', near='Notifications')")  # no expect: uncertain outcome, delayed request
		await cell("act('click', 'Save', near='Notifications')")  # identical: must not repeat the write
		await cell("verify('text:Last saved', 'Save', near='Notifications')")
		print('settings ok:', fx.settings_ok(), 'posts:', [p['path'] for p in fx.posts])
		# new tab flow, resumable
		fx.reset(flow_stage=0)
		await cell(f'goto_url({b + "/flow"!r}); wait_for_load()')
		await cell("act('click', 'Begin', expect='tab:new; text:choose a plan')")
		await cell("act('click', 'Extended', role='radio', expect='checked:true')")
		await cell("act('click', 'Continue', expect='text:Step 3 of 3')")
		await cell("act('click', 'Confirm', expect='text:Setup complete')")
		await cell("act('click', 'Nope')")
		print('flow ok:', fx.flow_ok(), 'duplicates:', fx.duplicates())
	finally:
		await repl.close()
		admin.restart_daemon(name)
		fx.close()
		proc.kill()
		proc.wait()
		shutil.rmtree(profile, ignore_errors=True)
		shutil.rmtree(ws_dir, ignore_errors=True)


if __name__ == '__main__':
	asyncio.run(main())
