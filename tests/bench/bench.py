"""Compare the original and the modified runner (examples/simple.py, with and without --smart-actions) on the fixtures.

	uv run python tests/bench/bench.py --reps 2

Calls the configured model (LLM_MODEL on OPENAI_BASE_URL). Each run gets a fresh fixture state and a clean tab in a
dedicated Chrome (its own port and throwaway profile); completion and duplicate actions are read from the fixture server.
"""

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(HERE))
from fixtures import FLOW_STAGE, TASKS, Fixtures, verified  # noqa: E402


def _free_port() -> int:
	import socket

	with socket.socket() as s:
		s.bind(('127.0.0.1', 0))
		return s.getsockname()[1]


PORT = _free_port()  # never a fixed port: other local apps (an IDE, your own browser) listen on the usual ones


def devtools(path: str, method: str = 'GET'):
	req = urllib.request.Request(f'http://127.0.0.1:{PORT}{path}', method=method)
	with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=3) as r:
		body = r.read()
	try:
		return json.loads(body or b'null')
	except ValueError:
		return None


def start_chrome(profile: str) -> subprocess.Popen:
	"""The benchmark's own Chrome (headless, throwaway profile); simple.py finds it listening and attaches."""
	exe = r'C:\Program Files\Google\Chrome\Application\chrome.exe'
	proc = subprocess.Popen(
		[exe, '--headless=new', f'--remote-debugging-port={PORT}', f'--user-data-dir={profile}', '--no-first-run',
		 '--window-size=1280,900', 'about:blank'],
		stdout=subprocess.DEVNULL,
		stderr=subprocess.DEVNULL,
	)  # fmt: skip
	for _ in range(600):
		try:
			devtools('/json/version')
			return proc
		except Exception:
			time.sleep(0.1)
	proc.kill()
	raise SystemExit(f'Chrome did not open port {PORT}')


def clean_tabs() -> None:
	"""One blank tab left, so no run starts on what the last one left behind."""
	try:
		keep = devtools('/json/new?about:blank', 'PUT')['id']
		for t in devtools('/json/list'):
			if t.get('type') == 'page' and t['id'] != keep:
				devtools(f'/json/close/{t["id"]}')
	except Exception:  # - the browser is not up yet: simple.py starts it
		pass


def run_one(fx: Fixtures, name: str, smart: bool, profile: str, max_steps: int, out_dir: Path, rep: int) -> dict:
	fx.reset(flow_stage=FLOW_STAGE.get(name, 0))
	clean_tabs()
	metrics = out_dir / f'{name}-{"new" if smart else "orig"}-{rep}.json'
	log = metrics.with_suffix('.log')
	cmd = [
		sys.executable, str(ROOT / 'examples' / 'simple.py'), TASKS[name].format(base=fx.base),
		'--browser', 'chrome', '--port', str(PORT), '--profile-dir', profile, '--tab', 'new', '--no-judge',
		'--max-steps', str(max_steps), '--metrics-json', str(metrics),
		'--smart-actions' if smart else '--no-smart-actions',
	]  # fmt: skip
	t0 = time.monotonic()
	with open(log, 'w', encoding='utf-8') as f:
		proc = subprocess.run(
			cmd, stdout=f, stderr=subprocess.STDOUT, cwd=ROOT, env={**os.environ, 'PYTHONUTF8': '1'}, timeout=1200
		)
	wall = time.monotonic() - t0
	m = (
		json.loads(metrics.read_text(encoding='utf-8'))
		if metrics.exists()
		else {'status': 'crashed', 'error': f'exit {proc.returncode}'}
	)
	time.sleep(1.5)  # a late write from the last action still counts
	return {
		'task': name,
		'runner': 'modified' if smart else 'original',
		'rep': rep,
		'verified': verified(fx, name, m.get('answer')),
		'steps': m.get('steps'),
		'seconds': m.get('seconds', round(wall, 1)),
		'observation_chars': m.get('observation_chars'),
		'input_tokens': m.get('input_tokens'),
		'duplicates': fx.duplicates(),
		'writes': len(fx.posts),
		'status': m.get('status'),
		'error': (m.get('error') or '')[:160] or None,
		'answer': (m.get('answer') or '')[:160],
	}


def summarize(rows: list[dict]) -> str:
	out = [
		'| runner | task | runs | verified | turns per verified | mean observation chars | mean seconds | duplicates |',
		'|---|---|---|---|---|---|---|---|',
	]
	for runner in ('original', 'modified'):
		groups = [*dict.fromkeys(r['task'] for r in rows), 'ALL']
		for task in groups:
			rs = [r for r in rows if r['runner'] == runner and (task == 'ALL' or r['task'] == task)]
			if not rs:
				continue
			ok = sum(r['verified'] for r in rs)
			steps = sum(r['steps'] or 0 for r in rs)
			obs = sum(r['observation_chars'] or 0 for r in rs) / len(rs)
			secs = sum(r['seconds'] or 0 for r in rs) / len(rs)
			dup = sum(r['duplicates'] for r in rs)
			tpv = f'{steps / ok:.1f}' if ok else f'∞ ({steps} turns, 0 verified)'
			out.append(f'| {runner} | {task} | {len(rs)} | {ok}/{len(rs)} | {tpv} | {obs:,.0f} | {secs:.0f} | {dup} |')
	return '\n'.join(out)


def main() -> None:
	p = argparse.ArgumentParser()
	p.add_argument('--reps', type=int, default=1)
	p.add_argument('--tasks', default=','.join(TASKS))
	p.add_argument('--runners', default='original,modified')
	p.add_argument('--max-steps', type=int, default=25)
	p.add_argument('--out', default=str(HERE / 'results'))
	a = p.parse_args()
	out_dir = Path(a.out)
	out_dir.mkdir(exist_ok=True)
	profile = tempfile.mkdtemp(prefix='bench-chrome-')
	chrome = start_chrome(profile)
	fx = Fixtures()
	rows: list[dict] = []
	results = out_dir / 'results.jsonl'
	try:
		for rep in range(a.reps):
			for name in a.tasks.split(','):
				for runner in a.runners.split(','):
					row = run_one(fx, name, runner == 'modified', profile, a.max_steps, out_dir, rep)
					rows.append(row)
					with open(results, 'a', encoding='utf-8') as f:
						f.write(json.dumps(row) + '\n')
					print(json.dumps(row), flush=True)
	finally:
		fx.close()
		chrome.kill()
		chrome.wait()
	table = summarize(rows)
	(out_dir / 'summary.md').write_text(table + '\n', encoding='utf-8')
	print(table)


if __name__ == '__main__':
	main()
