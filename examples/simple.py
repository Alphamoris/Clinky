"""
Run a task in your own Edge or Chrome, fully local. The browser stays open after the task.

    uv run python examples/simple.py "Find the number of stars of microsoft/playwright"
    uv run python examples/simple.py --list-tabs                   # show open tabs and their numbers
    uv run python examples/simple.py "Summarize this page" --tab 2 # work in tab 2 from --list-tabs
    uv run python examples/simple.py "..." --tab github            # first tab whose URL or title contains "github"
    uv run python examples/simple.py "..." --browser chrome --port 9222

The model comes from .env: LLM_MODEL on OPENAI_BASE_URL with OPENAI_API_KEY (or --model).
If no browser is listening on --port, one is started with --remote-debugging-port on a dedicated profile
(--profile-dir), so it never touches your everyday profile. Log in to sites there once; the logins persist.
"""

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from browser_use import Agent, Browser, ChatOpenAI
from browser_use.browser import browser as browser_module

# ---- Defaults: edit these, or override any of them on the command line ----
DEFAULT_TASK = """Complete and submit the 10 pending Week 7 and Week 8 tasks from the currently logged-in course dashboard, in this exact order:

Week 7 (first):
1. Machine Learning Techniques - Week 7 Graded Assignment 7
2. Machine Learning Techniques - Week 7 Programming Assignment 1
3. Modern Application Development II - Week 7 Graded Assignment 7
4. Business Data Management - Week 7 Graded Assignment 7
5. Machine Learning Foundations - Week 7 Graded Assignment 7

Week 8 (next):
6. Machine Learning Techniques - Week 8 Graded Assignment 8
7. Machine Learning Techniques - Week 8 Programming Assignment 1
8. Modern Application Development II - Week 8 Graded Assignment 8
9. Business Data Management - Week 8 Graded Assignment 8
10. Machine Learning Foundations - Week 8 Graded Assignment 8

Rules:
- Skip any item already marked as submitted.
- Check all text, equations, images, and linked spreadsheets carefully before entering answers; follow exact rounding/format rules.
- For both Programming Assignments, keep starter signatures intact, run public tests until they pass, then submit.
- Verify all answers are filled before submitting and wait for the confirmation message.
- Pause and ask me if you hit a sign-in screen, access error, or unreadable question.
- End with a short table: Course | Item | Status | Notes.

it will easy if you can track the request and get the resposne so that you can directly get all the questions
"""


DEFAULT_BROWSER = 'edge'
DEFAULT_PORT = {'edge': 9223, 'chrome': 9222}
DEFAULT_PROFILE_DIR = {
	'edge': Path.home() / 'edge-agent-profile',
	'chrome': Path.home() / 'chrome-agent-profile',
}
DEFAULT_TAB = 'new'  # 'new', a tab number from --list-tabs, or text to match in a tab's URL or title
DEFAULT_MAX_STEPS = 100
DEFAULT_MODE = 'default'  # 'default' or 'ultrafast' (indexed page snapshot helpers: bu.state(), bu.click(id))
DEFAULT_JUDGE = False  # True: one extra model call after the run to grade it

EXECUTABLES = {
	'edge': [r'Microsoft\Edge\Application\msedge.exe'],
	'chrome': [r'Google\Chrome\Application\chrome.exe'],
}


def parse_args() -> argparse.Namespace:
	p = argparse.ArgumentParser(description='Run a browser-use task in your own Edge/Chrome; the browser stays open.')
	p.add_argument('task', nargs='?', default=DEFAULT_TASK, help='what the agent should do')
	p.add_argument('--browser', choices=['edge', 'chrome'], default=DEFAULT_BROWSER)
	p.add_argument('--port', type=int, help='remote debugging port (default: edge 9223, chrome 9222)')
	p.add_argument('--profile-dir', help='user data dir used when this script starts the browser')
	p.add_argument('--exe', help='path to msedge.exe / chrome.exe (default: auto-detect)')
	p.add_argument('--tab', default=DEFAULT_TAB, help="'new', a tab number from --list-tabs, or URL/title text")
	p.add_argument('--list-tabs', action='store_true', help='print the open tabs and exit')
	p.add_argument('--model', help='model name on OPENAI_BASE_URL (default: LLM_MODEL from .env)')
	p.add_argument('--max-steps', type=int, default=DEFAULT_MAX_STEPS)
	p.add_argument('--mode', choices=['default', 'ultrafast'], default=DEFAULT_MODE)
	p.add_argument('--judge', action=argparse.BooleanOptionalAction, default=DEFAULT_JUDGE)
	p.add_argument(
		'--smart-actions',
		action=argparse.BooleanOptionalAction,
		default=True,
		help='look()/act()/verify()/net helpers and their prompt (--no-smart-actions: the original runner)',
	)
	p.add_argument('--metrics-json', help='write steps, time, observation size and the answer to this file')
	return p.parse_args()


def observation_chars(messages: list) -> int:
	"""Characters of tool output the model was sent (python cell results), images excluded."""
	from pydantic_ai.messages import ModelRequest, ToolReturnPart

	total = 0
	for m in messages:
		if isinstance(m, ModelRequest):
			for part in m.parts:
				if isinstance(part, ToolReturnPart):
					content = part.content if isinstance(part.content, list) else [part.content]
					total += sum(len(c) for c in content if isinstance(c, str))
	return total


# ---- Browser: find it, or start it detached so it outlives this script ----


def devtools(port: int, path: str, method: str = 'GET', timeout: float = 2) -> object:
	req = urllib.request.Request(f'http://127.0.0.1:{port}{path}', method=method)
	opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # localhost, never through a proxy
	with opener.open(req, timeout=timeout) as r:
		return json.loads(r.read() or 'null')


def is_listening(port: int) -> bool:
	try:
		devtools(port, '/json/version')
		return True
	except Exception:
		return False


def find_exe(kind: str, exe: str | None) -> str:
	if exe:
		return exe
	roots = [os.environ.get(k) for k in ('PROGRAMFILES', 'PROGRAMFILES(X86)', 'LOCALAPPDATA')]
	for rel in EXECUTABLES[kind]:
		for root in filter(None, roots):
			if (path := Path(root) / rel).is_file():
				return str(path)
	sys.exit(f'Could not find {kind}. Pass --exe "C:\\path\\to\\{kind}.exe".')


def ensure_browser(kind: str, port: int, profile_dir: Path, exe: str | None) -> None:
	if is_listening(port):
		print(f'Using the {kind} already listening on port {port}.')
		return
	path = find_exe(kind, exe)
	profile_dir.mkdir(parents=True, exist_ok=True)
	print(f'Starting {kind} on port {port} with profile {profile_dir} ...')
	flags = 0
	if sys.platform == 'win32':  # detached: closing this script never closes the browser
		flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
	subprocess.Popen(
		[path, f'--remote-debugging-port={port}', f'--user-data-dir={profile_dir}', '--no-first-run'],
		creationflags=flags,
		stdin=subprocess.DEVNULL,
		stdout=subprocess.DEVNULL,
		stderr=subprocess.DEVNULL,
		close_fds=True,
	)
	deadline = time.monotonic() + 20
	while time.monotonic() < deadline:
		if is_listening(port):
			return
		time.sleep(0.5)
	sys.exit(
		f'{kind} did not open port {port}. If a {kind} window on profile {profile_dir} was already open without '
		'remote debugging, close it and run again.'
	)


# ---- Tabs ----


def list_tabs(port: int) -> list[dict]:
	tabs = devtools(port, '/json/list')
	assert isinstance(tabs, list)
	return [t for t in tabs if t.get('type') == 'page']


def print_tabs(tabs: list[dict]) -> None:
	if not tabs:
		print('No open tabs.')
	for i, t in enumerate(tabs, 1):
		print(f'  {i}. {(t.get("title") or "(untitled)")[:70]}  |  {t.get("url", "")[:100]}')


def pick_tab(port: int, choice: str) -> str:
	"""The target id of the tab to work in. 'new' opens a fresh one."""
	if choice.lower() == 'new':
		return devtools(port, '/json/new?about:blank', method='PUT')['id']  # type: ignore[index]
	tabs = list_tabs(port)
	if choice.isdigit():
		n = int(choice)
		if not 1 <= n <= len(tabs):
			print_tabs(tabs)
			sys.exit(f'--tab {n}: there are {len(tabs)} tabs.')
		return tabs[n - 1]['id']
	matches = [t for t in tabs if choice.lower() in (t.get('url', '') + ' ' + t.get('title', '')).lower()]
	if not matches:
		print_tabs(tabs)
		sys.exit(f'--tab {choice!r}: no tab URL or title contains it.')
	return matches[0]['id']


def attach_tab(browser: Browser, target_id: str, port: int) -> None:
	"""Point the agent's browser-harness daemon at this tab and bring it to the front."""
	browser._agent_tab = target_id  # also re-attached if the daemon restarts mid-run
	browser._attach_agent_tab()
	try:
		devtools(port, f'/json/activate/{target_id}')
	except Exception:
		pass


# ---- Run ----


async def main() -> None:
	args = parse_args()
	port = args.port or DEFAULT_PORT[args.browser]
	profile_dir = Path(args.profile_dir) if args.profile_dir else DEFAULT_PROFILE_DIR[args.browser]

	ensure_browser(args.browser, port, profile_dir, args.exe)
	if args.list_tabs:
		print_tabs(list_tabs(port))
		return

	# keep_alive=True: Agent.run() never stops this browser
	browser = Browser(cdp_url=f'http://127.0.0.1:{port}', keep_alive=True)
	await browser.start()
	target = pick_tab(port, args.tab)
	await asyncio.to_thread(attach_tab, browser, target, port)

	agent = Agent(
		args.task,
		llm=ChatOpenAI(args.model) if args.model else None,  # None: LLM_MODEL from .env
		browser=browser,
		mode=args.mode,
		judge=args.judge,
		smart_actions=args.smart_actions,
		extend_system_message=(
			"You are already attached to the user's chosen tab: start by reading it with page_info(). Navigate in this tab "
			'with goto_url(url); do not call new_tab() unless the task needs two pages at once. '
			'Never close tabs you did not open.'
		),
	)
	try:
		started = time.monotonic()
		result = await agent.run(max_steps=args.max_steps)
		print('\n=== RESULT ===')
		print(result.final_result() if result.final_result() is not None else f'(no result) {result.error or ""}')
		if args.metrics_json:
			Path(args.metrics_json).write_text(
				json.dumps(
					{
						'status': result.status,
						'answer': result.final_result(),
						'error': result.error,
						'steps': result.steps,
						'seconds': round(time.monotonic() - started, 1),
						'observation_chars': observation_chars(result.messages),
						'input_tokens': result.usage.get('input'),
						'output_tokens': result.usage.get('output'),
					}
				),
				encoding='utf-8',
			)
	finally:
		await agent.close()  # keep_alive: stops only the agent's Python worker
		if browser.name:  # end the daemon without its cleanup, which would close the tab; the browser stays open
			try:
				browser_module._kill_daemon(browser.name)
			except Exception:
				pass
	print(f'\nThe {args.browser} window is still open on port {port}. Run again to give it another task.')


if __name__ == '__main__':
	asyncio.run(main())
