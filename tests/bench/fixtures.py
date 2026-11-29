"""Three generic local web apps for comparing browser runners, and the server-side record that judges them.

catalog   a searchable list loaded by a delayed request; every row has an 'Open' button (repeated name); the detail
          appears after another delay.
settings  a form in two sections, each with its own 'Save' button (repeated name), custom radio and switch controls
          whose inputs are hidden behind labels, a select, and a save that gives no feedback until the server answers
          (an action whose outcome is uncertain, and one a second click would repeat).
flow      a multi-step flow: one step opens a new tab, the next updates the page in place; progress lives on the server,
          so an interrupted run can be resumed.

Nothing here is a real site. The server counts what the page sent, so a run is judged on state and on duplicate side
effects, not on what the model says it did.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

WORDS = ['Alpha', 'Quartz', 'Harbor', 'Cobalt', 'Willow', 'Ember', 'Summit', 'Meadow']
TARGET_INDEX = 23
STYLE = """<style>
body{font:15px system-ui;margin:24px;max-width:760px}h1{margin-top:0}ul{list-style:none;padding:0}
li{display:flex;gap:12px;align-items:center;padding:6px 0;border-bottom:1px solid #ddd}li .n{flex:1}
button{padding:6px 12px;cursor:pointer}section{border:1px solid #ccc;padding:12px;margin:12px 0}
.sr{position:absolute;opacity:0;width:1px;height:1px}.opt{display:inline-block;margin-right:8px;cursor:pointer}
.opt span{display:inline-block;padding:4px 10px;border:1px solid #888;border-radius:12px}
.opt input:checked+span{background:#246;color:#fff}.sw span{border-radius:4px}
.muted{color:#666}#toast{position:fixed;right:16px;top:16px;background:#262;color:#fff;padding:8px 14px;display:none}
</style>"""


def _code(i: int) -> str:
	return 'RC-' + hashlib.sha1(f'ref{i}'.encode()).hexdigest()[:8].upper()


def items() -> list[dict]:
	out = []
	for i in range(1, 41):
		out.append(
			{
				'id': i,
				'name': f'Item {i:03d} {WORDS[i % len(WORDS)]}',
				'owner': ['Kim', 'Lee', 'Sam', 'Ray'][i % 4],
				'code': _code(i),
			}
		)
	return out


CATALOG_HTML = (
	"""<!doctype html><meta charset=utf-8><title>Catalog</title>"""
	+ STYLE
	+ """<h1>Catalog</h1>
<label>Search items <input id=q placeholder="Type to filter"></label>
<p id=status class=muted>Loading…</p><ul id=list></ul><section id=detail aria-live=polite><em>Nothing opened.</em></section>
<script>
let all=[];
const esc=s=>String(s).replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));
function render(f){const rows=all.filter(i=>i.name.toLowerCase().includes(f.toLowerCase()));
 document.getElementById('list').innerHTML=rows.map(i=>`<li><span class=n>${esc(i.name)}</span><span class=muted>Owner: ${esc(i.owner)}</span><button data-id=${i.id}>Open</button></li>`).join('');
 document.getElementById('status').textContent=rows.length+' items';}
setTimeout(async()=>{all=(await (await fetch('/api/items')).json()).items;render(document.getElementById('q').value);},700);
let t;document.getElementById('q').addEventListener('input',e=>{clearTimeout(t);t=setTimeout(()=>render(e.target.value),300);});
document.getElementById('list').addEventListener('click',e=>{const b=e.target.closest('button');if(!b)return;
 setTimeout(async()=>{const d=await (await fetch('/api/items/'+b.dataset.id)).json();
  document.getElementById('detail').innerHTML=`<h2>${esc(d.name)}</h2><dl><dt>Owner</dt><dd>${esc(d.owner)}</dd><dt>Reference code</dt><dd>${esc(d.code)}</dd></dl>`;},400);});
</script>"""
)

SETTINGS_HTML = (
	"""<!doctype html><meta charset=utf-8><title>Settings</title>"""
	+ STYLE
	+ """<h1>Settings</h1><div id=toast></div>
<section id=profile><h2>Profile</h2>
 <p><label>Display name <input id=dn value="Alex"></label></p>
 <p><label>Language <select id=lang><option value=en>English</option><option value=de>Deutsch</option><option value=es>Español</option></select></label></p>
 <button id=save-profile>Save</button> <span class=muted id=saved-profile>Last saved: never</span></section>
<section id=notifications><h2>Notifications</h2>
 <p><label class="opt sw"><input type=checkbox class=sr id=email> <span>Email alerts</span></label></p>
 <fieldset><legend>Digest frequency</legend>
  <label class=opt><input type=radio class=sr name=freq value=daily checked> <span>Daily</span></label>
  <label class=opt><input type=radio class=sr name=freq value=weekly> <span>Weekly</span></label>
  <label class=opt><input type=radio class=sr name=freq value=monthly> <span>Monthly</span></label></fieldset>
 <button id=save-notifications>Save</button> <span class=muted id=saved-notifications>Last saved: never</span></section>
<script>
const val=id=>document.getElementById(id);
function body(section){return section==='profile'?{display_name:val('dn').value,language:val('lang').value}
 :{email_alerts:val('email').checked,digest:document.querySelector('input[name=freq]:checked').value};}
for(const s of ['profile','notifications']){val('save-'+s).addEventListener('click',()=>{const payload=body(s);
 setTimeout(async()=>{await fetch('/api/settings/'+s,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
  val('saved-'+s).textContent='Last saved: '+new Date().toLocaleTimeString();
  if(s==='profile'){const t=val('toast');t.textContent='Profile updated';t.style.display='block';setTimeout(()=>t.style.display='none',2500);}},1200);});}
</script>"""
)

FLOW_HTML = (
	"""<!doctype html><meta charset=utf-8><title>Setup</title>"""
	+ STYLE
	+ """<h1>Setup</h1><div id=main class=muted>Loading…</div>
<script>
const main=document.getElementById('main');
function open_step(){window.open('/flow/step','_blank');}
async function draw(){const s=await (await fetch('/api/flow/state')).json();
 if(s.stage===0)main.innerHTML='<p>The setup has not started.</p><button id=begin>Begin</button>';
 else if(s.stage<3)main.innerHTML='<p>Setup in progress (stage '+s.stage+' of 3).</p><button id=resume>Resume</button>';
 else main.innerHTML='<p>Setup complete.</p>';
 const b=document.getElementById('begin');if(b)b.onclick=async()=>{await fetch('/api/flow/begin',{method:'POST'});open_step();draw();};
 const r=document.getElementById('resume');if(r)r.onclick=open_step;}
setTimeout(draw,500);
</script>"""
)

STEP_HTML = (
	"""<!doctype html><meta charset=utf-8><title>Setup step</title>"""
	+ STYLE
	+ """<h1>Setup step</h1><div id=main class=muted>Loading…</div>
<script>
const main=document.getElementById('main');
async function draw(){const s=await (await fetch('/api/flow/state')).json();
 if(s.stage===1)main.innerHTML=`<h2>Step 2 of 3: choose a plan</h2>
  <label class=opt><input type=radio class=sr name=plan value=standard checked> <span>Standard</span></label>
  <label class=opt><input type=radio class=sr name=plan value=extended> <span>Extended</span></label>
  <p><button id=next>Continue</button></p>`;
 else if(s.stage===2)main.innerHTML=`<h2>Step 3 of 3: review</h2><p>Plan: ${s.plan}</p><button id=ok>Confirm</button> <button id=cancel>Cancel</button>`;
 else if(s.stage===3)main.innerHTML='<h2>Setup complete</h2><p>Nothing more to do.</p>';
 else main.innerHTML='<p>Start from the setup page first.</p>';
 const n=document.getElementById('next');if(n)n.onclick=()=>setTimeout(async()=>{
   await fetch('/api/flow/choose',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({plan:document.querySelector('input[name=plan]:checked').value})});
   history.pushState({},'','/flow/step?stage=3');draw();},800);
 const o=document.getElementById('ok');if(o)o.onclick=async()=>{await fetch('/api/flow/confirm',{method:'POST'});draw();};
 const c=document.getElementById('cancel');if(c)c.onclick=async()=>{await fetch('/api/flow/cancel',{method:'POST'});draw();};}
setTimeout(draw,400);
</script>"""
)


class Fixtures:
	"""The server and what it recorded. reset(scenario) before each run."""

	def __init__(self) -> None:
		self.lock = threading.Lock()
		self.httpd = ThreadingHTTPServer(('127.0.0.1', 0), self._handler())
		self.port = self.httpd.server_address[1]
		self.base = f'http://127.0.0.1:{self.port}'
		self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
		self.thread.start()
		self.reset()

	def close(self) -> None:
		self.httpd.shutdown()

	def reset(self, flow_stage: int = 0) -> None:
		with self.lock:
			self.settings = {
				'profile': {'display_name': 'Alex', 'language': 'en'},
				'notifications': {'email_alerts': False, 'digest': 'daily'},
			}
			self.posts: list[dict] = []  # every write the pages sent: {'path', 'payload', 't'}
			self.gets: list[str] = []
			self.flow = {'stage': flow_stage, 'plan': 'standard' if flow_stage < 2 else 'extended', 'cancelled': False}
			self.t0 = time.monotonic()

	# -- what the benchmark asks of the server --

	def duplicates(self) -> int:
		"""Writes that repeat an identical earlier write to the same path (a repeated side effect), plus item detail
		fetches beyond the first for the same item."""
		seen: set[tuple] = set()
		dup = 0
		for p in self.posts:
			key = (p['path'], json.dumps(p['payload'], sort_keys=True))
			dup += key in seen
			seen.add(key)
		fetched: dict[str, int] = {}
		for g in self.gets:
			if g.startswith('/api/items/'):
				fetched[g] = fetched.get(g, 0) + 1
		return dup + sum(n - 1 for n in fetched.values())

	def target_code(self) -> str:
		return _code(TARGET_INDEX)

	def settings_ok(self) -> bool:
		s = self.settings
		return s['profile'] == {'display_name': 'Dana Q', 'language': 'de'} and s['notifications'] == {
			'email_alerts': True,
			'digest': 'weekly',
		}

	def flow_ok(self) -> bool:
		f = self.flow
		return f['stage'] == 3 and f['plan'] == 'extended' and not f['cancelled']

	# -- http --

	def _handler(self):  # noqa: C901
		fx = self

		class H(BaseHTTPRequestHandler):
			def log_message(self, *a):  # quiet
				pass

			def _send(self, code: int, body: bytes, ctype: str = 'application/json') -> None:
				self.send_response(code)
				self.send_header('Content-Type', ctype + '; charset=utf-8')
				self.send_header('Content-Length', str(len(body)))
				self.send_header('Cache-Control', 'no-store')
				self.end_headers()
				self.wfile.write(body)

			def _json(self, obj) -> None:
				self._send(200, json.dumps(obj).encode())

			def do_GET(self):
				path = urlparse(self.path).path
				with fx.lock:
					fx.gets.append(path)
				pages = {'/catalog': CATALOG_HTML, '/settings': SETTINGS_HTML, '/flow': FLOW_HTML, '/flow/step': STEP_HTML}
				if path in pages:
					return self._send(200, pages[path].encode(), 'text/html')
				if path == '/api/items':
					return self._json({'items': items()})
				if path.startswith('/api/items/'):
					i = int(path.rsplit('/', 1)[1])
					return self._json(next(x for x in items() if x['id'] == i))
				if path == '/api/flow/state':
					with fx.lock:
						return self._json(dict(fx.flow))
				if path == '/api/settings':
					with fx.lock:
						return self._json(fx.settings)
				self._send(404, b'{}')

			def do_POST(self):
				path = urlparse(self.path).path
				n = int(self.headers.get('Content-Length') or 0)
				raw = self.rfile.read(n) if n else b''
				payload = json.loads(raw) if raw else {}
				with fx.lock:
					fx.posts.append({'path': path, 'payload': payload, 't': time.monotonic() - fx.t0})
					if path.startswith('/api/settings/'):
						fx.settings[path.rsplit('/', 1)[1]] = payload
					elif path == '/api/flow/begin' and fx.flow['stage'] == 0:
						fx.flow['stage'] = 1
					elif path == '/api/flow/choose' and fx.flow['stage'] == 1:
						fx.flow.update(stage=2, plan=payload.get('plan', 'standard'))
					elif path == '/api/flow/confirm' and fx.flow['stage'] == 2:
						fx.flow['stage'] = 3
					elif path == '/api/flow/cancel':
						fx.flow['cancelled'] = True
				self._json({'ok': True})

		return H


TASKS = {
	'catalog': "Open {base}/catalog. Find the item whose name starts with 'Item 023' and report its reference code.",
	'settings': (
		'Open {base}/settings. Set the display name to "Dana Q" and the language to Deutsch and save the Profile section; '
		'then turn on Email alerts, choose the Weekly digest and save the Notifications section. '
		'Report when both are saved.'
	),
	'flow': (
		'Open {base}/flow. Complete the setup: begin it, choose the Extended plan and confirm. It may already be partly '
		'done, so check where it stands and do not repeat steps that are finished. Report when it is complete.'
	),
	'flow_resume': (
		'Open {base}/flow. Complete the setup: begin it, choose the Extended plan and confirm. It may already be partly '
		'done, so check where it stands and do not repeat steps that are finished. Report when it is complete.'
	),
}
START = {'catalog': '/catalog', 'settings': '/settings', 'flow': '/flow', 'flow_resume': '/flow'}
FLOW_STAGE = {'flow_resume': 1}  # server progress the run starts from


def verified(fx: Fixtures, name: str, answer: str | None) -> bool:
	"""Did the task really happen, by server state?"""
	if name == 'catalog':
		return bool(answer) and fx.target_code() in answer
	if name == 'settings':
		return fx.settings_ok()
	return fx.flow_ok()
