"""Observe, act and verify helpers for the REPL: look(), act(), verify() and net (page-loaded requests and responses).

Task independent. The model describes a target (text, role, surrounding context), names an action and the observable
change that proves it worked. Code resolves the target in the live page, acts with real input, waits for the change and
returns a few lines of evidence. Nothing here knows a site, a URL or a page layout.

Installed into the worker namespace when BU_ACTIONS=1 (Agent(smart_actions=True), the default). With it off the worker
is exactly the one without this module.
"""

from __future__ import annotations

import collections
import json
import queue
import re
import threading
import time
from collections.abc import Callable
from typing import Any

MAX_ENTRIES = 400  # requests kept (oldest dropped)
MAX_BODY_BYTES = 1_000_000  # a response body larger than this is listed, not stored
MAX_BODY_TOTAL = 24_000_000  # characters of stored bodies; the oldest bodies go first
BODY_TYPES = {'XHR', 'Fetch', 'Other', 'Document'}
BODY_MIME = re.compile(r'json|xml|text/(plain|csv|x-|html)|javascript|x-www-form|graphql', re.I)
SKIP_TYPES = {'WebSocket', 'EventSource', 'Media', 'Ping', 'Manifest', 'SignedExchange'}
MUTATING = {'POST', 'PUT', 'PATCH', 'DELETE'}
SETTLE_MS = 300  # no change for this long counts as settled when nothing was expected
QUIET_AFTER_CLICK_S = 2.0  # without an expectation a click is watched at least this long before "no change"
REPEAT_GRACE_S = 3.0  # an identical repeat this soon waits until then, so a delayed write from the first one shows
LISTING_LINES = 12
ROLE_ALIASES = {
	'input': ('textbox', 'searchbox', 'spinbutton', 'combobox'),
	'field': ('textbox', 'searchbox', 'spinbutton', 'combobox'),
	'text': ('textbox', 'searchbox'),
	'textfield': ('textbox', 'searchbox'),
	'dropdown': ('combobox', 'listbox'),
	'select': ('combobox', 'listbox'),
	'toggle': ('switch', 'checkbox'),
	'tab': ('tab',),
	'menu item': ('menuitem',),
	'option': ('option', 'menuitemradio', 'radio'),
}

# ---------------------------------------------------------------------------------------------------------------------
# Page-side code. Arguments always travel as JSON, never spliced into code, so quotes in a description cannot break it.
# ---------------------------------------------------------------------------------------------------------------------

COMMON_JS = r"""
const norm = s => String(s == null ? '' : s).replace(/\s+/g, ' ').trim();
const low = s => norm(s).toLowerCase();
const clip = (s, n) => { s = norm(s); return s.length > n ? s.slice(0, n - 1) + '…' : s; };
const visible = el => {
  const r = el.getBoundingClientRect();
  if (r.width < 1 || r.height < 1) return false;
  const cs = getComputedStyle(el);
  return cs.visibility !== 'hidden' && cs.display !== 'none' && parseFloat(cs.opacity) !== 0;
};
const roleOf = el => {
  const r = el.getAttribute('role');
  if (r) return r.split(' ')[0];
  const t = el.tagName.toLowerCase();
  if (t === 'a') return 'link';
  if (t === 'button' || t === 'summary') return 'button';
  if (t === 'select') return el.multiple ? 'listbox' : 'combobox';
  if (t === 'textarea') return 'textbox';
  if (t === 'input') {
    const ty = (el.type || 'text').toLowerCase();
    return {button: 'button', submit: 'button', reset: 'button', image: 'button', checkbox: 'checkbox', radio: 'radio',
            range: 'slider', search: 'searchbox', number: 'spinbutton', hidden: 'hidden'}[ty] || 'textbox';
  }
  if (/^h[1-6]$/.test(t)) return 'heading';
  if (t === 'li') return 'listitem';
  if (t === 'tr') return 'row';
  if (t === 'td') return 'cell';
  if (t === 'th') return 'columnheader';
  if (t === 'option') return 'option';
  if (t === 'label') return 'label';
  if (t === 'img') return 'img';
  if (el.isContentEditable) return 'textbox';
  return 'generic';
};
const nameOf = el => {
  const al = el.getAttribute('aria-label');
  if (al && norm(al)) return norm(al);
  const lb = el.getAttribute('aria-labelledby');
  if (lb) {
    const t = lb.split(/\s+/).map(id => { const n = document.getElementById(id); return n ? (n.innerText || n.textContent) : ''; }).join(' ');
    if (norm(t)) return norm(t);
  }
  const t = el.tagName.toLowerCase();
  if (t === 'input' || t === 'select' || t === 'textarea') {
    if (el.labels && el.labels.length) {
      // a label that wraps its control: the label's own words, not the options or value inside it
      const own = x => { const c = x.cloneNode(true); c.querySelectorAll('select,input,textarea,option').forEach(n => n.remove()); return c.textContent; };
      const l = norm([...el.labels].map(own).join(' '));
      if (l) return l;
    }
    const ty = (el.type || '').toLowerCase();
    if (['button', 'submit', 'reset'].includes(ty) && norm(el.value)) return norm(el.value);
    for (const k of ['placeholder', 'title', 'name']) { const v = el.getAttribute(k); if (v && norm(v)) return norm(v); }
    return norm(el.id || '');
  }
  if (t === 'img') return norm(el.getAttribute('alt') || el.getAttribute('title'));
  const txt = norm(el.innerText || el.textContent);
  return txt || norm(el.getAttribute('title') || '');
};
const describe = el => {
  if (!el || !el.tagName) return '';
  const n = clip(nameOf(el), 40);
  return el.tagName.toLowerCase() + (n ? ' "' + n + '"' : '');
};
const stateOf = el => {
  const t = el.tagName.toLowerCase();
  const o = {};
  if (el.disabled || el.getAttribute('aria-disabled') === 'true') o.disabled = true;
  if (typeof el.checked === 'boolean' && (t === 'input')) o.checked = el.checked;
  else if (el.getAttribute('aria-checked')) o.checked = el.getAttribute('aria-checked') === 'true';
  if (el.getAttribute('aria-expanded')) o.expanded = el.getAttribute('aria-expanded') === 'true';
  if (el.getAttribute('aria-selected')) o.selected = el.getAttribute('aria-selected') === 'true';
  if (t === 'select') o.value = norm([...el.selectedOptions].map(x => x.text).join(', '));
  else if (t === 'input' || t === 'textarea') {
    const ty = (el.type || '').toLowerCase();
    if (!['checkbox', 'radio', 'button', 'submit', 'reset'].includes(ty)) o.value = ty === 'password' ? '(hidden)' : String(el.value).slice(0, 200);
  } else if (el.isContentEditable) o.value = norm(el.innerText).slice(0, 200);
  return o;
};
const allElements = root => {
  const out = [];
  const walk = r => {
    for (const el of r.querySelectorAll('*')) {
      out.push(el);
      if (el.shadowRoot) walk(el.shadowRoot);
    }
  };
  walk(root);
  return out;
};
"""

FIND_JS = (
	r"""(a) => {"""
	+ COMMON_JS
	+ r"""
  const STD = 'a,button,input,select,textarea,summary,label,[role],[tabindex],[onclick],[contenteditable=""],[contenteditable="true"],option';
  const TEXTY = 'h1,h2,h3,h4,h5,h6,li,tr,td,th,p,span,div,dt,dd,legend,img[alt]';
  const qName = low(a.text || ''), qNear = low(a.near || ''), qRole = low(a.role || '');
  const wantRoles = qRole ? (a.aliases[qRole] || [qRole]) : null;
  const score = name => {
    const n = low(name);
    if (!qName) return 1;
    if (n === qName) return 100;
    if (n.startsWith(qName)) return 80;
    const esc = qName.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    let s = 0;
    if (new RegExp('(^|[^a-z0-9])' + esc + '([^a-z0-9]|$)').test(n)) s = 60;
    else if (n.includes(qName)) s = 40;
    else {
      const toks = qName.split(' ').filter(Boolean);
      if (toks.length > 1) {
        const hit = toks.filter(t => n.includes(t)).length;
        if (hit === toks.length) s = 30; else if (hit >= Math.ceil(toks.length * 0.6)) s = 15;
      }
    }
    if (s && n.length > qName.length * 4 + 24) s = Math.max(5, Math.floor(s / 2));
    return s;
  };
  const nearDist = el => {
    if (!qNear) return 0;
    let n = el;
    for (let i = 0; i <= 10 && n; i++, n = n.parentElement || (n.getRootNode && n.getRootNode().host)) {
      if (low(n.innerText || n.textContent).includes(qNear)) return i;
    }
    return 99;
  };
  const ctxOf = (el, name) => {
    let n = el;
    for (let i = 0; i < 8 && n.parentElement; i++) {
      n = n.parentElement;
      const t = norm(n.innerText || n.textContent);
      if (t.length > name.length + 8) {
        const rest = norm(t.replace(name, ' '));
        return clip(rest, 70);
      }
    }
    return '';
  };
  const gather = deep => {
    const sel = deep ? STD + ',' + TEXTY : STD;
    const found = [];
    const seen = new Set();
    for (const el of allElements(document)) {
      if (!el.matches(sel) && !(deep && getComputedStyle(el).cursor === 'pointer')) continue;
      if (seen.has(el)) continue;
      seen.add(el);
      let role = roleOf(el);
      if (role === 'hidden') continue;
      if (wantRoles && !wantRoles.includes(role) && !(role === 'label' && el.control && wantRoles.includes(roleOf(el.control)))) continue;
      let click = el, vis = visible(el), via = null;
      if (!vis && (role === 'checkbox' || role === 'radio')) {
        const lab = (el.labels && el.labels[0]) || el.closest('label');
        if (lab && visible(lab)) { click = lab; vis = true; via = 'label'; }
      }
      const name = nameOf(el);
      const s = score(name);
      if (qName && !s) continue;
      if (role === 'label' && el.control) continue;  // its control is the candidate, named by this label
      const nd = nearDist(el);
      if (qNear && nd === 99) continue;
      found.push({el, click, vis, via, role, name, s, nd});
    }
    // a wrapper and the control inside it with the same name are one target: keep the innermost
    return found.filter(f => !found.some(g => g !== f && f.el !== g.el && f.el.contains(g.el) && g.s >= f.s && (f.role === 'generic' || low(g.name) === low(f.name))));
  };
  let found = gather(false);
  let pass = 1;
  if (qName && !found.some(f => f.vis)) { found = gather(true); pass = 2; }
  found.sort((x, y) => (y.vis - x.vis) || (y.s - x.s) || (x.nd - y.nd));
  const vh = innerHeight, vw = innerWidth;
  const top = found.slice(0, a.limit || 6);
  window.__bu_targets = top.map(f => f.click);
  window.__bu_described = top.map(f => f.el);
  const cands = top.map((f, i) => {
    const r = f.click.getBoundingClientRect();
    return {i, role: f.role, name: clip(f.name, 60), ctx: ctxOf(f.el, f.name), score: f.s, near: f.nd, vis: f.vis, via: f.via,
            inview: r.bottom > 0 && r.top < vh && r.right > 0 && r.left < vw, st: stateOf(f.el)};
  });
  return {cands, total: found.length, pass};
}"""
)

LIST_JS = (
	r"""(a) => {"""
	+ COMMON_JS
	+ r"""
  const STD = 'a,button,input,select,textarea,summary,[role=button],[role=link],[role=checkbox],[role=radio],[role=switch],[role=tab],[role=menuitem],[role=option],[role=combobox],[role=textbox],[contenteditable=""],[contenteditable="true"],[onclick]';
  const qNear = low(a.near || '');
  const out = [], headings = [];
  let offscreen = 0, hidden = 0;
  const vh = innerHeight;
  const scope = (() => {
    if (!qNear) return document.body;
    let best = null;
    for (const el of allElements(document)) {
      if (!visible(el)) continue;
      const t = low(el.innerText || el.textContent);
      if (t.includes(qNear) && (!best || t.length < low(best.innerText || best.textContent).length)) best = el;
    }
    return best;
  })();
  if (!scope) return {none: true};
  for (const el of allElements(scope)) {
    const role = roleOf(el);
    if (/^h[1-6]$/.test(el.tagName.toLowerCase()) && visible(el)) { headings.push(clip(el.innerText, 60)); continue; }
    if (!el.matches(STD)) continue;
    if (role === 'hidden') continue;
    const vis = visible(el) || ((role === 'checkbox' || role === 'radio') && el.labels && el.labels[0] && visible(el.labels[0]));
    if (!vis) { hidden++; continue; }
    const r = el.getBoundingClientRect();
    const inview = r.bottom > 0 && r.top < vh;
    if (!a.broad && !inview) { offscreen++; continue; }
    const name = nameOf(el);
    out.push({role, name: clip(name, 50), st: stateOf(el), ctx: ctxOf2(el, name)});
  }
  function ctxOf2(el, name) {
    let n = el;
    for (let i = 0; i < 6 && n.parentElement; i++) {
      n = n.parentElement;
      const t = norm(n.innerText || n.textContent);
      if (t.length > name.length + 8 && t.length < 400) return clip(norm(t.replace(name, ' ')), 50);
    }
    return '';
  }
  return {items: out.slice(0, a.limit), total: out.length, offscreen, hidden, headings: headings.slice(0, 8)};
}"""
)

STATE_JS = (
	r"""() => {"""
	+ COMMON_JS
	+ r"""
  const body = document.body;
  const text = body ? body.innerText : '';
  const lines = [];
  for (const raw of text.split('\n')) { const l = norm(raw); if (l) { lines.push(l.slice(0, 160)); if (lines.length >= 600) break; } }
  const dialogs = [...document.querySelectorAll('dialog[open],[role=dialog],[role=alertdialog],[aria-modal=true]')]
    .filter(visible).map(d => clip(d.innerText, 120));
  const alerts = [...document.querySelectorAll('[role=alert],[role=status],[aria-live]')]
    .map(x => clip(x.innerText, 120)).filter(Boolean);
  return {url: location.href, title: document.title, lines, nlen: text.length, dialogs: dialogs.slice(0, 2),
          alerts: alerts.slice(0, 3), ready: document.readyState};
}"""
)

TEXT_JS = (
	r"""(a) => {"""
	+ COMMON_JS
	+ r"""
  let root = document.body;
  if (a.near) {
    const q = low(a.near);
    let best = null;
    for (const el of allElements(document)) {
      if (!visible(el)) continue;
      const t = low(el.innerText || el.textContent);
      if (t.includes(q) && (!best || t.length < low(best.innerText || best.textContent).length)) best = el;
    }
    if (!best) return {none: true};
    // the region around the text, not just the label that holds it
    for (let i = 0; i < 4 && best.parentElement && norm(best.innerText).length < q.length + 40; i++) best = best.parentElement;
    root = best;
  }
  return {text: root ? root.innerText : ''};
}"""
)

PREFLIGHT_JS = r"""function() {
  const el = this;
  const norm = s => String(s == null ? '' : s).replace(/\s+/g, ' ').trim();
  const desc = e => e && e.tagName ? e.tagName.toLowerCase() + (norm(e.innerText || e.getAttribute('aria-label') || '').slice(0, 30) ? ' "' + norm(e.innerText || e.getAttribute('aria-label')).slice(0, 30) + '"' : '') : '';
  el.scrollIntoView({block: 'center', inline: 'center'});
  const r = el.getBoundingClientRect();
  const x = r.left + r.width / 2, y = r.top + r.height / 2;
  const top = document.elementFromPoint(x, y);
  let ok = !!top && (top === el || el.contains(top) || top.contains(el));
  if (!ok && top && top.closest) { const lab = top.closest('label'); if (lab && (lab === el || lab.control === el)) ok = true; }
  return {x, y, w: r.width, h: r.height, covered: !ok, by: ok ? null : desc(top),
          disabled: !!el.disabled || el.getAttribute('aria-disabled') === 'true', tag: el.tagName.toLowerCase(),
          type: (el.type || '').toLowerCase(), multiple: !!el.multiple};
}"""

FILL_JS = r"""function(text, native) {
  const el = this;
  el.focus();
  const tag = el.tagName.toLowerCase();
  if (native) {
    const proto = tag === 'textarea' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    const set = Object.getOwnPropertyDescriptor(proto, 'value');
    if (set && set.set && (tag === 'input' || tag === 'textarea')) set.set.call(el, text); else el.textContent = text;
    el.dispatchEvent(new Event('input', {bubbles: true}));
    el.dispatchEvent(new Event('change', {bubbles: true}));
  } else if (tag === 'input' || tag === 'textarea') { try { el.select(); } catch (e) { el.setSelectionRange && el.setSelectionRange(0, String(el.value).length); } }
  else if (el.isContentEditable) { const r = document.createRange(); r.selectNodeContents(el); const s = getSelection(); s.removeAllRanges(); s.addRange(r); }
  return tag === 'input' || tag === 'textarea' ? String(el.value) : String(el.innerText);
}"""

READ_JS = r"""function() {
  const el = this, tag = el.tagName.toLowerCase();
  if (tag === 'select') return {value: [...el.selectedOptions].map(o => o.text.trim()).join(', ')};
  if (tag === 'input' || tag === 'textarea') {
    const ty = (el.type || '').toLowerCase();
    if (ty === 'checkbox' || ty === 'radio') return {checked: el.checked};
    return {value: String(el.value)};
  }
  const ac = el.getAttribute('aria-checked');
  if (ac !== null) return {checked: ac === 'true'};
  if (el.isContentEditable) return {value: String(el.innerText)};
  return {};
}"""

SELECT_JS = r"""function(want) {
  const el = this;
  if (el.tagName.toLowerCase() !== 'select') return {native: false};
  const w = String(want).trim().toLowerCase();
  const opts = [...el.options];
  const pick = opts.find(o => o.text.trim().toLowerCase() === w || o.value.toLowerCase() === w)
            || opts.find(o => o.text.trim().toLowerCase().includes(w));
  if (!pick) return {native: true, found: false, options: opts.map(o => o.text.trim()).slice(0, 12)};
  el.value = pick.value;
  pick.selected = true;
  el.dispatchEvent(new Event('input', {bubbles: true}));
  el.dispatchEvent(new Event('change', {bubbles: true}));
  return {native: true, found: true, value: pick.text.trim()};
}"""

CLICK_JS = r"""function() { this.click(); return true; }"""


# ---------------------------------------------------------------------------------------------------------------------
# Results: a str the REPL prints as is, carrying the same facts as attributes (r.ok, r.data).
# ---------------------------------------------------------------------------------------------------------------------


class Outcome(str):
	"""Compact text for the model plus .ok (True verified, False not met, None no expectation) and .data."""

	ok: bool | None
	data: dict

	def __new__(cls, text: str, ok: bool | None = None, **data: Any) -> Outcome:
		self = super().__new__(cls, text)
		self.ok, self.data = ok, data
		return self

	def __bool__(self) -> bool:
		return bool(self.ok)


class Table(str):
	"""A str result of net.* with the rows kept as .rows."""

	rows: list

	def __new__(cls, text: str, rows: list | None = None) -> Table:
		self = super().__new__(cls, text)
		self.rows = rows if rows is not None else []
		return self


def low(s: Any) -> str:
	return re.sub(r'\s+', ' ', str(s or '')).strip().lower()


def _clip(s: Any, n: int) -> str:
	s = re.sub(r'\s+', ' ', str(s)).strip()
	return s if len(s) <= n else s[: n - 1] + '…'


def _path(url: str, n: int = 70) -> str:
	m = re.match(r'^[a-z][a-z0-9+.-]*://[^/]+(.*)$', url, re.I)
	return _clip(m[1] or '/' if m else url, n)


# ---------------------------------------------------------------------------------------------------------------------
# Network log: what the page asked for and was answered, read from the CDP events the daemon already buffers.
# ---------------------------------------------------------------------------------------------------------------------


class Entry:
	__slots__ = (
		'n', 'rid', 'session', 'method', 'url', 'type', 'mime', 'status', 'post', 'size', 'finished', 'error',
		'body', 'body_state', 't0',
	)  # fmt: skip

	def __init__(self, n: int, rid: str, session: str | None, method: str, url: str, typ: str, post: str | None):
		self.n, self.rid, self.session, self.method, self.url, self.type, self.post = n, rid, session, method, url, typ, post
		self.mime, self.status, self.size, self.finished, self.error = '', None, None, False, None
		self.body: str | None = None
		self.body_state = 'none'  # none | pending | ok | big | gone
		self.t0 = time.monotonic()


class NetLog:
	"""Records requests and responses (never headers: no cookies or tokens) and fetches JSON/text bodies as they finish,
	so the model can read the data a page loaded without scraping the page."""

	def __init__(
		self,
		fetch_body: Callable[[str | None, str], dict],
		current_session: Callable[[], str | None],
		pump: Callable[[], None] | None = None,
	):
		self._fetch, self._session, self.pump = fetch_body, current_session, pump
		self.entries: collections.OrderedDict[str, Entry] = collections.OrderedDict()
		self.seq = 0
		self._lock = threading.RLock()
		self._work: queue.Queue[Entry] = queue.Queue()
		self._stored = 0
		threading.Thread(target=self._bodies, daemon=True, name='browser-use-net-bodies').start()

	# -- feeding (called for every CDP event, from the event pump thread or the cell) --

	def feed(self, e: dict) -> None:
		try:
			self._feed(e)
		except Exception:  # - a malformed event must never break the pump
			pass

	def _feed(self, e: dict) -> None:
		method = e.get('method') or ''
		if not method.startswith('Network.'):
			return
		p, sid = e.get('params') or {}, e.get('session_id')
		rid = p.get('requestId')
		if not rid:
			return
		with self._lock:
			if method == 'Network.requestWillBeSent':
				typ, req = p.get('type') or 'Other', p.get('request') or {}
				url = req.get('url') or ''
				if typ in SKIP_TYPES or url.startswith(('data:', 'blob:', 'chrome-extension:')):
					return
				old = self.entries.get(rid)
				if old is not None and p.get('redirectResponse'):
					old.status = (p['redirectResponse'] or {}).get('status')
					old.finished = True
				self.seq += 1
				ent = Entry(self.seq, rid, sid, req.get('method') or 'GET', url, typ, req.get('postData'))
				self.entries[rid] = ent
				while len(self.entries) > MAX_ENTRIES:
					_, dropped = self.entries.popitem(last=False)
					self._release(dropped)
				return
			ent = self.entries.get(rid)
			if ent is None:
				return
			if method == 'Network.responseReceived':
				r = p.get('response') or {}
				ent.status, ent.mime = r.get('status'), (r.get('mimeType') or '')
			elif method == 'Network.loadingFinished':
				ent.finished, ent.size = True, p.get('encodedDataLength')
				if (
					ent.type in BODY_TYPES
					and BODY_MIME.search(ent.mime or '')
					and (ent.size or 0) <= MAX_BODY_BYTES
					and not (ent.type == 'Document' and 'json' not in ent.mime)
				):
					ent.body_state = 'pending'
					self._work.put(ent)
				else:
					ent.body_state = 'big' if (ent.size or 0) > MAX_BODY_BYTES else 'none'
			elif method == 'Network.loadingFailed':
				ent.finished, ent.error = True, p.get('errorText') or 'failed'

	def _release(self, ent: Entry) -> None:
		if ent.body is not None:
			self._stored -= len(ent.body)
			ent.body = None

	def _bodies(self) -> None:
		while True:
			ent = self._work.get()
			try:
				r = self._fetch(ent.session, ent.rid)
				body = r.get('body') or ''
				if r.get('base64Encoded'):
					import base64

					body = base64.b64decode(body).decode('utf-8', 'replace')
				with self._lock:
					ent.body, ent.body_state = body, 'ok'
					self._stored += len(body)
					for old in self.entries.values():
						if self._stored <= MAX_BODY_TOTAL:
							break
						if old is not ent:
							self._release(old)
			except Exception:  # - the document it belonged to is gone, or the tab closed
				ent.body_state = 'gone'

	# -- reading --

	def refresh(self) -> None:
		if self.pump:
			try:
				self.pump()
			except Exception:  # - daemon restarting: what is recorded stays readable
				pass

	def mark(self) -> int:
		self.refresh()
		return self.seq

	def since(self, seq: int) -> list[Entry]:
		self.refresh()
		with self._lock:
			return [e for e in self.entries.values() if e.n > seq]

	def pending_since(self, seq: int) -> int:
		return sum(1 for e in self.since(seq) if not e.finished and e.type in ('XHR', 'Fetch', 'Document'))

	def wait_body(self, ent: Entry, timeout: float = 3.0) -> None:
		deadline = time.monotonic() + timeout
		while ent.body_state == 'pending' and time.monotonic() < deadline:
			time.sleep(0.05)

	def select(
		self,
		url: str | None = None,
		method: str | None = None,
		status: int | str | None = None,
		type: str | None = None,
		contains: str | None = None,
		all_tabs: bool = False,
	) -> list[Entry]:
		self.refresh()
		cur = None if all_tabs else self._session()
		out = []
		with self._lock:
			items = list(self.entries.values())
		for e in items:
			if cur and e.session and e.session != cur:
				continue
			if url and url.lower() not in e.url.lower():
				continue
			if method and e.method.upper() != method.upper():
				continue
			if status is not None and not str(e.status or '').startswith(str(status)):
				continue
			if type:
				t = type.lower()
				if t == 'json':
					if 'json' not in (e.mime or ''):
						continue
				elif t not in e.type.lower() and t not in (e.mime or '').lower():
					continue
			if contains:
				self.wait_body(e, 0.5)
				if contains.lower() not in (e.body or '').lower() and contains.lower() not in (e.post or '').lower():
					continue
			out.append(e)
		return out


def _line(e: Entry) -> str:
	st = e.status if e.status is not None else ('ERR ' + _clip(e.error, 20) if e.error else '…')
	mime = (e.mime or '').split(';')[0].split('/')[-1][:12]
	size = f' {e.size}B' if e.size is not None else ''
	body = {'ok': 'body', 'pending': 'body…', 'big': 'big', 'gone': 'no-body'}.get(e.body_state, '')
	post = f' post={_clip(e.post, 60)}' if e.post else ''
	return f'#{e.n} {e.method} {_path(e.url)} -> {st} {mime}{size} {body}{post}'.replace('  ', ' ').strip()


def _get(row: Any, dotted: str) -> Any:
	cur = row
	for part in dotted.split('.'):
		if isinstance(cur, dict):
			cur = cur.get(part)
		elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
			cur = cur[int(part)]
		else:
			return None
	return cur


def _matches(row: Any, where: Any) -> bool:
	if where is None:
		return True
	if callable(where):
		return bool(where(row))
	for key, want in where.items():
		have = _get(row, key)
		if callable(want):
			if not want(have):
				return False
		elif isinstance(want, str):
			if want.lower() not in str(have).lower():
				return False
		elif have != want:
			return False
	return True


def _rows(data: Any, path: str | None) -> list:
	if path:
		cur = _get(data, path)
		if cur is None:
			raise KeyError(f'path {path!r} not found; keys: {list(data)[:12] if isinstance(data, dict) else type(data).__name__}')
		data = cur
	if isinstance(data, list):
		return data
	if isinstance(data, dict):
		lists = [(k, v) for k, v in data.items() if isinstance(v, list) and v and isinstance(v[0], dict)]
		if lists:
			return max(lists, key=lambda kv: len(kv[1]))[1]
		return [data]
	return [data]


class NetView:
	"""`net` in the REPL: find what the page loaded, read it, filter it locally."""

	def __init__(self, log: NetLog):
		self._log = log

	def find(
		self,
		url: str | None = None,
		method: str | None = None,
		status: int | str | None = None,
		type: str | None = None,
		contains: str | None = None,
		limit: int = 12,
		all_tabs: bool = False,
		data_only: bool = True,
	) -> Table:
		"""List requests the page made (newest last). url: substring. type: 'json', 'xhr', 'fetch', 'document'.
		contains: text found in the request body or the stored response. data_only: hide documents unless asked."""
		rows = self._log.select(url, method, status, type, contains, all_tabs)
		if data_only and not type:
			rows = [e for e in rows if e.type in ('XHR', 'Fetch', 'Other') or e.method.upper() in MUTATING]
		shown = rows[-limit:]
		if not shown:
			return Table('net: no matching requests (the page may not have made one yet, or it loaded before capture began)')
		head = f'net: {len(rows)} request(s)' + (f', last {len(shown)}' if len(rows) > len(shown) else '')
		return Table('\n'.join([head, *map(_line, shown)]), [e.n for e in shown])

	def search(self, text: str, limit: int = 6) -> Table:
		"""Which captured responses contain this text (a value you can see on the page)? Finds the data endpoint."""
		hits = self._log.select(contains=text, all_tabs=False)
		out = []
		for e in hits[-limit:]:
			body = e.body or e.post or ''
			i = body.lower().find(text.lower())
			out.append(f'{_line(e)}\n    …{_clip(body[max(0, i - 40) : i + len(text) + 60], 130)}…')
		if not out:
			return Table(f'net.search: {text!r} is in no captured response; it may be rendered by the page itself')
		return Table('\n'.join(out), [e.n for e in hits[-limit:]])

	def _pick(self, src: Any) -> Entry:
		if isinstance(src, int):
			ent = self._log.entries and next((e for e in self._log.entries.values() if e.n == src), None)
			if not ent:
				raise KeyError(f'net: no request #{src}; net.find() lists them')
		else:
			rows = [e for e in self._log.select(url=str(src), all_tabs=True) if e.body_state in ('ok', 'pending')]
			if not rows:
				raise KeyError(f'net: no stored response whose URL contains {src!r}; net.find() lists them')
			ent = rows[-1]
		self._log.wait_body(ent)
		if ent.body is None:
			raise KeyError(f'net: #{ent.n} has no stored body ({ent.body_state}); read the page instead or reload it')
		return ent

	def body(self, src: Any, max_chars: int = 2500) -> str:
		"""Raw response text of request #n, or of the newest whose URL contains src (clipped)."""
		ent = self._pick(src)
		return ent.body if len(ent.body or '') <= max_chars else f'{ent.body[:max_chars]}… [{len(ent.body)} chars total]'  # type: ignore[index]

	def json(self, src: Any) -> Any:
		"""The parsed response, for your own Python."""
		return json.loads(self._pick(src).body or 'null')

	def schema(self, src: Any, path: str | None = None) -> str:
		"""Field names and types of the first record, and the record count."""
		rows = _rows(self.json(src), path)
		first = rows[0] if rows else {}

		def shape(v: Any, depth: int = 0) -> Any:
			if isinstance(v, dict) and depth < 2:
				return {k: shape(x, depth + 1) for k, x in list(v.items())[:25]}
			if isinstance(v, list):
				return [shape(v[0], depth + 1)] if v else []
			return type(v).__name__

		return f'{len(rows)} record(s); first: {json.dumps(shape(first), ensure_ascii=False)}'

	def query(
		self,
		src: Any,
		where: Any = None,
		fields: list[str] | None = None,
		limit: int = 20,
		path: str | None = None,
		max_chars: int = 3000,
	) -> Table:
		"""Filter and project a JSON response locally. where: {'field': 'substring' | value | callable}, dotted paths
		allowed. fields: dotted paths to keep. Only the matching rows reach you."""
		rows = [r for r in _rows(self.json(src), path) if _matches(r, where)]
		shown = rows[:limit]
		if fields:
			shown = [{f: _get(r, f) for f in fields} for r in shown]
		text = '\n'.join(json.dumps(r, ensure_ascii=False, default=str) for r in shown)
		note = f'{len(rows)} match(es)' + (f', first {len(shown)}' if len(rows) > len(shown) else '')
		if len(text) > max_chars:
			text = text[:max_chars] + '…'
			note += ', clipped: pass fields= or a tighter where='
		return Table(f'{note}\n{text}' if shown else f'{note}', shown)

	def clear(self) -> None:
		with self._log._lock:
			for e in self._log.entries.values():
				self._log._release(e)
			self._log.entries.clear()


# ---------------------------------------------------------------------------------------------------------------------
# look / act / verify
# ---------------------------------------------------------------------------------------------------------------------

KINDS = ('text', 'gone', 'url', 'title', 'value', 'checked', 'request', 'tab', 'enabled', 'disabled', 'exists', 'absent')
ACTIONS = ('click', 'fill', 'select', 'check', 'uncheck', 'press', 'hover', 'goto')


def parse_expect(expect: Any) -> list[tuple[str, str]]:
	"""'text:Saved; gone:Loading' | {'text': 'Saved'} | [('text','Saved'), ...] -> [(kind, value)]."""
	if not expect:
		return []
	if isinstance(expect, dict):
		return [(str(k).lower(), str(v)) for k, v in expect.items()]
	if isinstance(expect, (list, tuple)):
		out: list[tuple[str, str]] = []
		for item in expect:
			out += (
				parse_expect(item) if not (isinstance(item, tuple) and len(item) == 2) else [(str(item[0]).lower(), str(item[1]))]
			)
		return out
	out = []
	for part in re.split(r';\s*(?=(?:%s)\s*:)' % '|'.join(KINDS), str(expect)):
		kind, sep, val = part.partition(':')
		kind = kind.strip().lower()
		if not sep or kind not in KINDS:
			raise ValueError(f'expect {part!r}: use kind:value with kind one of {", ".join(KINDS)} (e.g. "text:Saved")')
		out.append((kind, val.strip()))
	return out


class Actions:
	def __init__(self, cdp: Callable[..., Any], helpers: Any, net: NetLog, current_session: Callable[[], str | None]):
		self.cdp, self.h, self.net, self._session = cdp, helpers, net, current_session
		self.history: dict[tuple, dict] = {}
		self.last: dict[str, Any] = {}

	# -- page access --

	def ev(self, fn_src: str, arg: Any = None, timeout: float = 15) -> Any:
		expr = f'({fn_src})({json.dumps(arg)})' if arg is not None else f'({fn_src})()'
		r = self.cdp('Runtime.evaluate', expression=expr, returnByValue=True, _response_timeout=timeout)
		if r.get('exceptionDetails'):
			d = r['exceptionDetails']
			raise RuntimeError(_clip((d.get('exception') or {}).get('description') or d.get('text') or 'page error', 300))
		return (r.get('result') or {}).get('value')

	def obj(self, idx: int, described: bool = False) -> str | None:
		name = '__bu_described' if described else '__bu_targets'
		r = self.cdp('Runtime.evaluate', expression=f'window.{name} && window.{name}[{int(idx)}]', returnByValue=False)
		return (r.get('result') or {}).get('objectId')

	def call(self, object_id: str, fn: str, *args: Any) -> Any:
		r = self.cdp(
			'Runtime.callFunctionOn',
			objectId=object_id,
			functionDeclaration=fn,
			arguments=[{'value': a} for a in args],
			returnByValue=True,
		)
		if r.get('exceptionDetails'):
			raise RuntimeError(_clip((r['exceptionDetails'].get('exception') or {}).get('description') or 'page error', 300))
		return (r.get('result') or {}).get('value')

	def state(self) -> dict:
		for _ in range(3):
			try:
				st = self.ev(STATE_JS)
				st['title'] = str(st.get('title') or '').removeprefix('\U0001f434 ')  # a shared daemon's tab marker
				return st
			except RuntimeError as e:  # a navigation destroyed the context mid-call
				if 'context' not in str(e).lower() and 'navigat' not in str(e).lower():
					raise
				time.sleep(0.15)
		return {'url': '?', 'title': '?', 'lines': [], 'nlen': 0, 'dialogs': [], 'alerts': []}

	def pages(self) -> dict[str, dict]:
		infos = self.cdp('Target.getTargets')['targetInfos']
		return {
			t['targetId']: t for t in infos if t.get('type') == 'page' and not str(t.get('url', '')).startswith(('devtools:',))
		}

	def facts(self, st: dict | None = None) -> str:
		st = st or self.state()
		extra = ''
		if st.get('dialogs'):
			extra += f' | dialog: {_clip(st["dialogs"][0], 60)}'
		return f'url={_path(st["url"], 60)} title={_clip(st["title"], 40)!r}{extra}'

	# -- target resolution --

	def find(self, spec: dict, wait: float = 0) -> dict:
		"""Resolve a description to ranked candidates; waits up to `wait` seconds for one visible to appear."""
		spec = {**spec, 'aliases': ROLE_ALIASES, 'limit': spec.get('limit', 6)}
		deadline = time.monotonic() + wait
		while True:
			try:
				res = self.ev(FIND_JS, spec)
			except RuntimeError:
				res = {'cands': [], 'total': 0, 'pass': 1}
			if any(c['vis'] for c in res['cands']) or time.monotonic() >= deadline:
				return res
			time.sleep(0.15)

	def cand_line(self, c: dict) -> str:
		st = ','.join(f'{k}={v}' for k, v in c['st'].items() if v not in ('', None, False) or k in ('checked',))
		bits = [f'[{c["i"]}] {c["role"]} "{c["name"]}"']
		if st:
			bits.append(f'({_clip(st, 50)})')
		if c.get('ctx'):
			bits.append(f'in "{c["ctx"]}"')
		if not c['vis']:
			bits.append('(hidden)')
		return ' '.join(bits)

	# -- expectations --

	def check(self, expects: list[tuple[str, str]], spec: dict, before_pages: set[str], seq0: int) -> tuple[bool, list[str]]:
		bad: list[str] = []
		st = None
		for kind, want in expects:
			ok = True
			w = want.lower()
			if kind in ('text', 'gone', 'url', 'title'):
				st = st or self.state()
				if kind in ('text', 'gone'):
					hay = '\n'.join(st['lines']).lower()
					present = w in hay or w in ' '.join(hay.split())
					ok = present if kind == 'text' else not present
				elif kind == 'url':
					ok = w in st['url'].lower()
				else:
					ok = w in st['title'].lower()
			elif kind == 'request':
				method, _, rest = want.partition(' ')
				if method.isupper() and rest:
					pat, meth = rest.strip().lower(), method
				else:
					pat, meth = w, None
				ok = any(
					pat in e.url.lower() and (meth is None or e.method == meth) and e.status is not None and 0 < e.status < 400
					for e in self.net.since(seq0)
				)
			elif kind == 'tab':
				ok = (
					bool(set(self.pages()) - before_pages)
					if w == 'new'
					else w in {t.get('url', '') + t.get('title', '') for t in self.pages().values()}
				)
			else:  # target state: value, checked, enabled, disabled, exists, absent
				res = self.find({**spec, 'limit': 6}, wait=0)
				vis = [c for c in res['cands'] if c['vis']]
				c = vis[spec.get('nth') or 0] if len(vis) > (spec.get('nth') or 0) else None
				if kind == 'absent':
					ok = c is None
				elif kind == 'exists':
					ok = c is not None
				elif c is None:
					ok = False
				elif kind == 'value':
					have = str(c['st'].get('value', '')).lower()
					ok = have == w or (w.startswith('*') and w[1:] in have)
				elif kind == 'checked':
					ok = bool(c['st'].get('checked')) == (w in ('true', '1', 'yes', 'on'))
				elif kind == 'enabled':
					ok = not c['st'].get('disabled')
				elif kind == 'disabled':
					ok = bool(c['st'].get('disabled'))
			if not ok:
				bad.append(f'{kind}:{want}')
		return not bad, bad

	# -- the diff the model reads --

	def diff(self, before: dict, after: dict) -> list[str]:
		out = []
		if before['url'] != after['url']:
			out.append(f'url {_path(before["url"], 40)} -> {_path(after["url"], 50)}')
		if before['title'] != after['title']:
			out.append(f'title -> {_clip(after["title"], 50)!r}')
		pool = collections.Counter(before['lines'])
		added = []
		for ln in after['lines']:
			if pool[ln] > 0:
				pool[ln] -= 1
			else:
				added.append(ln)
		gone = list((collections.Counter(before['lines']) - collections.Counter(after['lines'])).elements())
		if added:
			shown = added[:4]
			out.append('+ ' + ' | '.join(_clip(x, 80) for x in shown) + (f' (+{len(added) - 4} more)' if len(added) > 4 else ''))
		if gone:
			shown = gone[:3]
			out.append('- ' + ' | '.join(_clip(x, 60) for x in shown) + (f' (+{len(gone) - 3} more)' if len(gone) > 3 else ''))
		new_dialogs = [d for d in after.get('dialogs', []) if d not in before.get('dialogs', [])]
		if new_dialogs:
			out.append(f'dialog opened: {_clip(new_dialogs[0], 70)}')
		return out

	def net_lines(self, entries: list[Entry]) -> list[str]:
		data = [e for e in entries if e.type in ('XHR', 'Fetch', 'Other') or e.method.upper() in MUTATING]
		lines = [
			f'{e.method} {_path(e.url, 45)} {e.status if e.status is not None else ("ERR" if e.error else "…")}' for e in data[:4]
		]
		if len(data) > 4:
			lines.append(f'(+{len(data) - 4} more requests)')
		return lines

	def fail(self, head: str, why: str, cands: list, res: dict, tried: list[str]) -> Outcome:
		"""What was found, what was attempted, what state was observed, and where to go next."""
		if cands:
			found = f'{res["total"]} loosely matching; best: ' + ' | '.join(self.cand_line(c) for c in cands[:3])
		else:
			found = 'no element with that text/role'
		lines = [
			f'found: {found}',
			'attempted: resolved the target on the live page' + ('; ' + '; '.join(tried) if tried else ''),
			'observed: ' + self.facts(),
			'next: look(query=...) with other words, look(broad=True), net.search(<a visible value>) for data, or js() for '
			'what act cannot express.',
		]
		return Outcome(f'{head} -> FAILED: {why}\n  ' + '\n  '.join(lines), False, candidates=cands)

	# -- the action itself --

	def signature(self, action: str, spec: dict, value: Any) -> tuple:
		return (action, low(spec.get('role')), low(spec.get('text')), low(spec.get('near')), spec.get('nth'), str(value or ''))

	def act(
		self,
		action: str,
		target: str | None = None,
		*,
		role: str | None = None,
		near: str | None = None,
		value: Any = None,
		expect: Any = None,
		nth: int | None = None,
		timeout: float = 8.0,
		force: bool = False,
		follow: bool = True,
	) -> Outcome:
		action = (action or '').lower()
		if action not in ACTIONS:
			raise ValueError(f'act: action must be one of {", ".join(ACTIONS)}, not {action!r}')
		expects = parse_expect(expect)
		spec = {'text': target or '', 'role': role or '', 'near': near or '', 'nth': nth}
		started = time.monotonic()
		sig = self.signature(action, spec, value)
		before_pages = set(self.pages())
		prior = self.history.get(sig)
		head = f'act {action} ' + ' '.join(
			filter(
				None,
				[
					role,
					f'"{target}"' if target else '',
					f'near "{near}"' if near else '',
					f'value={_clip(value, 30)!r}' if value is not None else '',
				],
			)
		)

		# Already done? Check before repeating anything that may have a side effect.
		if prior and not force and action != 'goto':
			if prior['expects']:
				ok, _ = self.check(prior['expects'], spec, before_pages, prior['seq'])
				if ok:
					return Outcome(
						f'{head} -> SKIPPED, already satisfied: {prior["expect_text"]} holds. Not repeated.', True, skipped=True
					)
			# every write since the earlier identical call, including one that arrived after it returned (a slow save);
			# right after it, give a delayed effect the time to show before deciding it had none
			wait = REPEAT_GRACE_S - (time.monotonic() - prior['t'])
			if wait > 0 and action in ('click', 'press', 'select', 'check', 'uncheck'):
				time.sleep(wait)
			writes = [e for e in self.net.since(prior['seq']) if e.method.upper() in MUTATING]
			if writes:
				sent = ' ; '.join(
					f'{e.method} {_path(e.url, 45)} {e.status if e.status is not None else "pending"}' for e in writes[:3]
				)
				return Outcome(
					f'{head} -> NOT REPEATED: the earlier identical call already sent {sent}'
					+ (f' and changed: {prior["changed"]}' if prior['changed'] else '')
					+ '. It probably took effect; confirm with verify(...) or net.find(method="POST"), and pass force=True only '
					'if a second submission is intended.',
					None,
					skipped=True,
					writes=len(writes),
				)

		seq0 = self.net.mark()
		before = self.state()
		tried: list[str] = []

		if action == 'goto':
			url = str(value or target or '')
			self.h.goto_url(url)
			tried.append(f'goto {_path(url, 60)}')
			desc = f'navigated to {_path(url, 60)}'
			click_info: dict = {}
		elif action == 'press':
			keys = str(value or target or '')
			mods, key = 0, keys
			parts = keys.split('+')
			if len(parts) > 1:
				bit = {'alt': 1, 'ctrl': 2, 'control': 2, 'meta': 4, 'cmd': 4, 'shift': 8}
				mods, key = sum(bit.get(p.lower(), 0) for p in parts[:-1]), parts[-1]
			if target and value:  # focus the target first
				res = self.find({**spec, 'limit': 6}, wait=min(3, timeout / 2))
				vis = [c for c in res['cands'] if c['vis']]
				if vis:
					oid = self.obj(vis[0]['i'])
					self.call(oid, 'function(){this.focus()}')  # type: ignore[arg-type]
			self.h.press_key(key, mods)
			tried.append(f'press {keys}')
			desc = f'pressed {keys}'
			click_info = {}
		else:
			res = self.find({**spec, 'limit': 6}, wait=min(4.0, timeout / 2))
			cands = res['cands']
			vis = [c for c in cands if c['vis']]
			if not vis:
				return self.fail(head, 'no visible element matches', cands, res, tried)
			pick = vis[nth] if nth is not None and nth < len(vis) else vis[0]
			if nth is None and len(vis) > 1 and not force:
				a, b = vis[0], vis[1]
				if a['score'] == b['score'] and a['near'] == b['near']:
					lines = [self.cand_line(c) for c in vis[:5]]
					count = res['total'] if res['total'] > len(vis) else len(vis)
					return Outcome(
						f'{head} -> NOT ACTED: {count} elements match equally (first {len(lines)} shown).\n  '
						+ '\n  '.join(lines)
						+ '\n  Re-call with near="<text of the row/section it is in>" or nth=<index above>.',
						None,
						ambiguous=True,
						candidates=vis[:5],
					)
			oid = self.obj(pick['i'])
			if not oid:
				return self.fail(head, 'the element disappeared before it could be used', cands, res, tried)
			desc, click_info = self.perform(action, pick, oid, value, tried, spec, timeout)
			if click_info.get('stop'):
				return Outcome(f'{head} -> FAILED: {click_info["stop"]}', False, tried=tried)

		# Wait for the change: the expectation, or a quiet page when none was given.
		acted = time.monotonic()
		deadline = acted + (timeout if expects else min(timeout, 4.0))
		new_tab = None
		quiet_since: float | None = None
		last_sig: Any = None
		changed_once = False
		ok: bool | None = None if not expects else False
		bad: list[str] = []
		while True:
			now_pages = set(self.pages())
			fresh = now_pages - before_pages
			if fresh and new_tab is None and follow and action in ('click', 'press', 'check', 'select'):
				tid = sorted(fresh)[0]
				for _ in range(20):  # let the new tab commit its URL
					info = self.pages().get(tid, {})
					if info.get('url') and info['url'] != 'about:blank':
						break
					time.sleep(0.1)
				try:
					self.h.switch_tab(tid)
					self.h.wait_for_load(5)
				except Exception as e:  # - tab closed already
					tried.append(f'could not switch to the new tab: {_clip(e, 80)}')
				new_tab = {'id': tid, 'url': self.pages().get(tid, {}).get('url', '')}
			if expects:
				ok, bad = self.check(expects, spec, before_pages, seq0)
				if ok:
					break
			else:
				cur = self.state()
				sigv = (cur['url'], cur['nlen'], len(cur['lines']), self.net.pending_since(seq0), bool(fresh))
				if sigv == last_sig:
					quiet_since = quiet_since or time.monotonic()
					# a click with nothing to wait for still gets QUIET_AFTER_CLICK_S: pages commonly act after a delay
					floor = QUIET_AFTER_CLICK_S if action in ('click', 'press') else 0
					if (time.monotonic() - quiet_since) * 1000 >= SETTLE_MS and not sigv[3] and time.monotonic() - acted >= floor:
						break
				else:
					changed_once = changed_once or last_sig is not None
					last_sig, quiet_since = sigv, None
			if time.monotonic() >= deadline:
				break
			time.sleep(0.1)

		after = self.state()
		changed = self.diff(before, after)
		entries = self.net.since(seq0)
		netl = self.net_lines(entries)
		mutating = any(e.method.upper() in MUTATING for e in entries)

		# The expectation stayed unmet for the whole timeout and the click did nothing visible (no change, no request, no
		# new tab): one different route. Never without an expectation (a slow effect could not be told apart), never after
		# a write request fired, and the expectation is re-read first, so a late success is not repeated.
		if action == 'click' and expects and ok is False and not changed and not entries and not new_tab:
			ok, bad = self.check(expects, spec, before_pages, seq0)
			oid = self.obj(click_info['idx']) if click_info.get('idx') is not None else None
			if not ok and oid:
				try:
					self.call(oid, CLICK_JS)
					tried.append('el.click() fallback (the real click had no visible effect)')
					time.sleep(0.5)
					ok, bad = self.check(expects, spec, before_pages, seq0)
					after = self.state()
					changed = self.diff(before, after)
					entries = self.net.since(seq0)
					netl = self.net_lines(entries)
					mutating = any(e.method.upper() in MUTATING for e in entries)
				except RuntimeError:
					pass

		elapsed = time.monotonic() - started
		self.history[sig] = {
			'expects': expects, 'expect_text': '; '.join(f'{k}:{v}' for k, v in expects), 'seq': seq0, 'mutating': mutating,
			'net': netl, 'changed': '; '.join(changed)[:120], 'ok': ok, 't': time.monotonic(),
		}  # fmt: skip
		lines = [f'{desc}']
		if changed:
			lines.append('changed: ' + ' ; '.join(changed))
		if netl:
			lines.append('requests: ' + ' ; '.join(netl))
		if new_tab:
			lines.append(
				f'opened a new tab {new_tab["id"][:8]} ({_path(new_tab["url"], 50)}); now working in it. list_tabs() shows the others.'
			)
		if click_info.get('state'):
			lines.append(f'target now: {click_info["state"]}')
		if tried and any(t.startswith(('el.click', 'native', 'could not')) for t in tried):
			lines.append('tried: ' + ' ; '.join(tried))
		if expects and ok:
			verdict = f'OK ({"; ".join(f"{k}:{v}" for k, v in expects)} met in {elapsed:.1f}s)'
		elif expects:
			verdict = f'NOT VERIFIED: still unmet: {", ".join(bad)} after {elapsed:.1f}s'
			lines.append('observed: ' + self.facts(after))
			if not changed and not entries:
				lines.append(
					'nothing changed and no request fired: the action may have had no effect. Look at the page (look()) before trying a different route.'
				)
			elif mutating:
				lines.append(
					'a write request fired: it may have worked without showing the expected text. Check net.find(method="POST") and verify() before repeating.'
				)
		elif changed or entries or new_tab:
			verdict = 'DONE (no expectation given; changes above)'
		else:
			verdict = 'DONE but NO OBSERVABLE CHANGE; pass expect=... to verify it, or look()'
			lines.append('observed: ' + self.facts(after))
		return Outcome(
			f'{head} -> {verdict}\n  ' + '\n  '.join(lines),
			ok if expects else None,
			changed=changed,
			requests=netl,
			new_tab=new_tab,
			elapsed=elapsed,
		)

	def perform(
		self, action: str, pick: dict, oid: str, value: Any, tried: list[str], spec: dict, timeout: float
	) -> tuple[str, dict]:
		pf = self.call(oid, PREFLIGHT_JS)
		label = f'{pick["role"]} "{pick["name"]}"' + (f' in "{_clip(pick["ctx"], 40)}"' if pick.get('ctx') else '')
		info: dict = {'idx': pick['i']}
		if pf.get('disabled') and action in ('click', 'fill', 'select', 'check', 'uncheck'):
			info['stop'] = f'{label} is disabled. Make what enables it happen first (look() shows its state).'
			return '', info
		if pf.get('covered') and action not in ('hover',):
			time.sleep(0.4)  # animations and overlays that are leaving
			pf = self.call(oid, PREFLIGHT_JS)
			if pf.get('covered'):
				info['stop'] = f'{label} is covered by {pf.get("by") or "another element"}. Dismiss or scroll past it first.'
				return '', info
		x, y = pf['x'], pf['y']
		sid = self.obj(pick['i'], described=True) or oid  # the control itself (the click may go to its label)
		if action == 'click':
			self.h.click_at_xy(x, y)
			tried.append('click')
			st = self.call(sid, READ_JS) if pick['role'] in ('checkbox', 'radio', 'switch') or pick.get('via') else {}
			if st:
				info['state'] = json.dumps(st)
				info['hit_self_checked'] = True
			return f'clicked {label}' + (' (via its label)' if pick.get('via') else ''), info
		if action == 'hover':
			self.cdp('Input.dispatchMouseEvent', type='mouseMoved', x=x, y=y)
			tried.append('hover')
			return f'hovered {label}', info
		if action in ('check', 'uncheck'):
			want = action == 'check'
			cur = self.call(sid, READ_JS)
			have = cur.get('checked')
			if have is None:
				info['stop'] = f'{label} has no checked state (role {pick["role"]})'
				return '', info
			if bool(have) != want:
				self.h.click_at_xy(x, y)
				time.sleep(0.15)
				cur = self.call(sid, READ_JS)
				if bool(cur.get('checked')) != want:
					self.call(sid, CLICK_JS)
					tried.append('el.click() fallback (the real click left the state unchanged)')
					time.sleep(0.15)
					cur = self.call(sid, READ_JS)
			info['state'] = json.dumps(cur)
			info['hit_self_checked'] = True
			if bool(cur.get('checked')) != want:
				info['stop'] = f'{label} would not become {"checked" if want else "unchecked"} (now {cur})'
				return '', info
			return f'{"checked" if want else "unchecked"} {label}' + ('' if bool(have) != want else ' (was already so)'), info
		if action == 'fill':
			text = '' if value is None else str(value)
			self.call(oid, FILL_JS, text, False)
			if text:
				self.cdp('Input.insertText', text=text)
			else:
				self.h.press_key('Backspace')
			time.sleep(0.05)
			have = self.call(oid, READ_JS).get('value', '')
			if str(have) != text:
				self.call(oid, FILL_JS, text, True)
				tried.append('native setter (typing did not stick)')
				have = self.call(oid, READ_JS).get('value', '')
			info['state'] = f'value={_clip(have, 60)!r}'
			info['hit_self_checked'] = True
			if str(have) != text:
				info['stop'] = f'{label} holds {_clip(have, 60)!r} after filling {_clip(text, 60)!r}'
				return '', info
			return f'filled {label} with {_clip(text, 40)!r}', info
		if action == 'select':
			r = self.call(oid, SELECT_JS, '' if value is None else str(value))
			if r.get('native'):
				if not r.get('found'):
					info['stop'] = f'{label} has no option {value!r}; options: {r.get("options")}'
					return '', info
				info['state'] = f'value={r["value"]!r}'
				info['hit_self_checked'] = True
				return f'selected {r["value"]!r} in {label}', info
			self.h.click_at_xy(x, y)  # a custom dropdown: open it, then pick the option by its text
			time.sleep(0.25)
			res = self.find({'text': str(value), 'role': 'option', 'near': '', 'limit': 4}, wait=1.5)
			vis = [c for c in res['cands'] if c['vis']] or self.find(
				{'text': str(value), 'role': '', 'near': '', 'limit': 4}, wait=0.5
			)['cands']
			if not vis:
				info['stop'] = f'opened {label} but found no option {value!r}'
				return '', info
			o2 = self.obj(vis[0]['i'])
			pf2 = self.call(o2, PREFLIGHT_JS)  # type: ignore[arg-type]
			self.h.click_at_xy(pf2['x'], pf2['y'])
			tried.append('custom dropdown: opened, then clicked the option')
			info['hit_self_checked'] = True
			return f'selected {value!r} in {label}', info
		raise ValueError(action)


def verify_impl(a: Actions, expect: Any, target: str | None, role: str | None, near: str | None, nth: int | None) -> Outcome:
	expects = parse_expect(expect)
	if not expects:
		raise ValueError('verify: pass expect="kind:value" (kinds: ' + ', '.join(KINDS) + ')')
	spec = {'text': target or '', 'role': role or '', 'near': near or '', 'nth': nth}
	ok, bad = a.check(expects, spec, set(a.pages()), 0)  # request: any request this page made
	text = f'verify {"; ".join(f"{k}:{v}" for k, v in expects)} -> ' + (
		'TRUE' if ok else f'FALSE (unmet: {", ".join(bad)}); {a.facts()}'
	)
	return Outcome(text, ok)


def look_impl(
	a: Actions,
	query: str | None = None,
	role: str | None = None,
	near: str | None = None,
	limit: int = LISTING_LINES,
	broad: bool = False,
	text: bool = False,
	max_chars: int = 3000,
	chunk: int = 0,
) -> Outcome:
	st = a.state()
	tabs = len(a.pages())
	head = f'page: {a.facts(st)} | tabs={tabs}'
	if st.get('alerts'):
		head += f' | alert: {_clip(st["alerts"][0], 60)}'
	if text:
		r = a.ev(TEXT_JS, {'near': near or ''})
		if r.get('none'):
			return Outcome(f'{head}\nno visible region containing {near!r}', False)
		body = re.sub(r'\n{3,}', '\n\n', r['text']).strip()
		piece = body[chunk * max_chars : (chunk + 1) * max_chars]
		more = (
			f'\n[chunk {chunk} of {max(1, -(-len(body) // max_chars))}; look(text=True, chunk={chunk + 1}) for more]'
			if len(body) > (chunk + 1) * max_chars
			else ''
		)
		return Outcome(f'{head}\n{piece}{more}', True)
	if query or (role and not broad):
		res = a.find({'text': query or '', 'role': role or '', 'near': near or '', 'limit': limit})
		if not res['cands']:
			return Outcome(
				f'{head}\nnothing matches {query or role!r}. Try fewer words, another role, or look(broad=True).', False
			)
		more = (
			f'\n({res["total"] - len(res["cands"])} more matches; narrow with near= or role=)'
			if res['total'] > len(res['cands'])
			else ''
		)
		return Outcome(head + '\n' + '\n'.join(a.cand_line(c) for c in res['cands']) + more, True, candidates=res['cands'])
	r = a.ev(LIST_JS, {'near': near or '', 'broad': broad, 'limit': 80 if broad else limit})
	if r.get('none'):
		return Outcome(f'{head}\nno visible region containing {near!r}', False)
	lines = [head]
	if r['headings']:
		lines.append('headings: ' + ' | '.join(r['headings']))
	for it in r['items']:
		st_s = ','.join(f'{k}={v}' for k, v in it['st'].items() if v not in ('', None, False) or k == 'checked')
		lines.append(
			f'{it["role"]} "{it["name"]}"'
			+ (f' ({_clip(st_s, 40)})' if st_s else '')
			+ (f' in "{it["ctx"]}"' if it['ctx'] else '')
		)
	if r['total'] > len(r['items']):
		lines.append(f'(+{r["total"] - len(r["items"])} more here; narrow with query= or near=)')
	if r['offscreen']:
		lines.append(f'(+{r["offscreen"]} controls below/above the screen; look(broad=True) lists them)')
	return Outcome('\n'.join(lines), True, items=r['items'])


def install(
	ns: dict, cdp: Callable[..., Any], helpers: Any, plain: Callable[..., Any], pump: Callable[[], None] | None = None
) -> NetLog:
	"""Define look, act, verify and net in the REPL namespace. Returns the NetLog: feed it every CDP event."""

	def current_session() -> str | None:
		try:
			return helpers._send({'meta': 'session'}).get('session_id')
		except Exception:  # - daemon restarting
			return None

	def fetch_body(session: str | None, rid: str) -> dict:
		return plain('Network.getResponseBody', session, requestId=rid, _response_timeout=8)

	log = NetLog(fetch_body, current_session, pump)
	acts = Actions(cdp, helpers, log, current_session)

	def look(query=None, role=None, near=None, limit=LISTING_LINES, broad=False, text=False, max_chars=3000, chunk=0):
		"""Focused view of the page: facts plus the visible controls (or the best matches for query/role/near).
		broad=True lists the whole page; text=True returns readable text (near= scopes it to a region)."""
		return look_impl(acts, query, role, near, limit, broad, text, max_chars, chunk)

	def act(
		action, target=None, *, role=None, near=None, value=None, expect=None, nth=None, timeout=8.0, force=False, follow=True
	):
		"""Resolve a target by description, act on it with real input, wait for `expect` and return the evidence.
		action: click | fill | select | check | uncheck | press | hover | goto."""
		return acts.act(
			action, target, role=role, near=near, value=value, expect=expect, nth=nth, timeout=timeout, force=force, follow=follow
		)

	def verify(expect, target=None, *, role=None, near=None, nth=None):
		"""Check a condition on the page now, without acting. expect='text:Saved; url:/done'."""
		return verify_impl(acts, expect, target, role, near, nth)

	ns.update(look=look, act=act, verify=verify, net=NetView(log))
	return log
