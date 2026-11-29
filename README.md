# Clinky

A local AI browser agent. Give it a task and it handles it in a real browser — reading the page as an accessibility tree, writing Python to act on it, and verifying the result before calling it done.

Built on [Pydantic AI](https://ai.pydantic.dev). One persistent Python REPL, raw Chrome DevTools Protocol (CDP), your own model.

---

## How it works

```
  task: "complete the Week 7 graded assignment"
  │
  observe  →  page_info() reads the accessibility tree
  │
  look("submit button", role="button")  →  resolves the element in the live page
  act(ref, "click")                     →  real input, waits for the DOM to settle
  verify("button is gone or form confirmed")
  │
  model writes the next cell  →  REPL runs it on Chrome via CDP
  │
  judge checks the result  →  finish(result)
```

**The model picks targets by description. Deterministic code performs every action. Each step is verified before the next one starts.**

---

## Setup

Python 3.11+. Copy `.env.example` to `.env` and fill in your model key.

```bash
uv sync --all-extras
```

`.env` minimum for a local model:

```env
LLM_MODEL=gpt-4o          # or any model name your server accepts
OPENAI_API_KEY=sk-...
OPENAI_BASE_URL=           # leave blank for OpenAI; set for Ollama, LM Studio, etc.
```

---

## Running the agent

```bash
uv run python examples/simple.py "summarise the top 5 Hacker News posts"
```

The browser must have remote debugging enabled. If it is not running yet, the script starts it automatically on a dedicated profile that never touches your everyday one.

```bash
# list open tabs and pick one
uv run python examples/simple.py --list-tabs
uv run python examples/simple.py "fill in the form" --tab 2

# choose browser and port
uv run python examples/simple.py "..." --browser edge --port 9223
uv run python examples/simple.py "..." --browser chrome --port 9222

# attach to a specific tab by URL or title fragment
uv run python examples/simple.py "..." --tab github
```

The browser window stays open after the run. Run again to give it another task.

---

## Options

| Flag | Default | What it does |
|---|---|---|
| `--browser` | `edge` | `edge` or `chrome` |
| `--port` | 9223 / 9222 | remote debugging port |
| `--tab` | `new` | `new`, tab number, or URL/title text to match |
| `--model` | from `.env` | override `LLM_MODEL` for this run |
| `--mode` | `default` | `ultrafast` acts on accessibility-tree ids directly |
| `--max-steps` | 100 | step budget |
| `--judge` / `--no-judge` | off | one extra model call after the run to grade it |
| `--smart-actions` / `--no-smart-actions` | on | `look()` / `act()` / `verify()` and `net` helpers |
| `--metrics-json` | — | write steps, timing, tokens and answer to a JSON file |
| `--list-tabs` | — | print open tabs and exit |

---

## Smart actions

When `--smart-actions` is on (the default), the REPL worker gets three helpers:

- **`look(description, role=None)`** — finds an element in the live page by natural description; returns a ref
- **`act(ref, action, text=None, expectation=None)`** — clicks, types or selects; waits for the page to settle; verifies the expectation if given
- **`verify(description)`** — checks that the page reflects a stated condition; raises if not

Plus **`net`** — a live log of XHR/Fetch/Document requests and responses the page made, capped at 400 entries, filtered to text bodies. Useful for reading API responses directly instead of scraping the DOM.

Turn them off with `--no-smart-actions` to get the plain REPL with only the raw CDP helpers.

---

## From code

```python
from browser_use import Agent, Browser, ChatOpenAI

agent = Agent(
    "find the total on the last invoice and put it in the notes field",
    llm=ChatOpenAI("gpt-4o"),
    browser=Browser(cdp_url="http://127.0.0.1:9222", keep_alive=True),
    mode="default",         # or "ultrafast"
    judge=False,
    smart_actions=True,
)
result = agent.run_sync()
print(result.final_result())
```

| Browser | What it drives |
|---|---|
| `Browser(cdp_url=...)` | a browser you already have open with remote debugging |
| `Browser("chromium")` | a fresh local Chrome/Chromium with a temp profile |
| `Browser("chrome")` | the Chrome you have open, with your logins |
| `Browser()` | a cloud browser (needs a Browser Use API key) |

---

## Project layout

```
browser_use/
  agent/          agent loop, prompt, judge, views
  browser/        browser startup and modes (cdp_url, chromium, chrome, cloud)
  llm/            model resolution — ChatOpenAI, ChatAnthropic, ChatGoogle, gateway
  repl/
    session.py    parent side: spawns the worker, manages cells, redacts secrets
    worker.py     runs cells in a child process; CDP helpers, screenshot, checkpoint
    actions.py    look() / act() / verify() / net — smart action helpers
  mcp/            MCP server and CLI pipe
  skills/         CLI skill installer
  ax.py           accessibility-tree snapshot helpers
examples/
  simple.py       attach to your own Edge or Chrome and run a task
tests/
  ci/             unit and integration tests (real REPL worker, scripted model)
  bench/          benchmark runner and fixtures
```

---

## Tests

```bash
uv run pytest tests/ci                   # no provider calls, no cloud
uv run pytest tests/ci -m "not chrome"  # skip tests that need a real Chrome
uv run ruff check && uv run ruff format
uv run pyright
```

---

## License

MIT
