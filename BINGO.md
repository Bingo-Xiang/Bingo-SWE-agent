# Bingo SWE Agent

Bingo is a fork of [mini-SWE-agent](https://github.com/SWE-agent/mini-swe-agent) with Web tools for software repair. The original MIT license and `mini` CLI are included.

```powershell
uv pip install -e .
bingo-swe-agent run -m openai/<model> -t "Fix the issue in the current repository"
```

Set your model credentials and `BRAVE_SEARCH_API_KEY` in the local environment or in mini's global `.env` file. The Web tools use an exact allowlist of HTTPS documentation hosts. For example, run with `-c 'bingo.web.hosts=["docs.python.org","playwright.dev"]'` using a shell that preserves the JSON quotes, or set the list in a local YAML file. By default, the agent asks for confirmation before executing actions. Its trajectory is written to the gitignored `.bingo/` directory.

If you use the Windows development setup in this repository, run `scripts/dev.ps1` before `bingo-swe-agent` so the terminal loads the existing `.mini-config` directory.

For UI repair tasks, start the development server on a loopback address and configure that origin. The browser supports navigation, accessibility snapshots, clicking, filling inputs, reloading, and console output. Each run starts with a clean browser session. Keep assets on the same origin. The browser blocks redirects, WebSockets, and requests to other origins.

```powershell
uv pip install -e '.[browser]'
python -m playwright install --only-shell chromium
bingo-swe-agent run -c bingo.browser.origin=http://127.0.0.1:8000 -t "Fix and verify the form"
```

## Context compression and paired evaluation

Bingo estimates the input including the tool schemas before each model call. When the input reaches `bingo.context.trigger_tokens` (24,000 by default), Bingo keeps the system prompt, task, and recent complete turns, and extracts short notes from earlier history. Original messages remain in the trajectory. Extraction uses no model request. Override the setting for a single `run` with `--compression` or `--no-compression`.

`compare` uses two clean checkouts at the same Git revision and a fresh agent/browser session in each checkout. Only the compression setting changes. To keep Web inputs repeatable, `compare` requires a frozen documentation file. It runs trusted local repositories and grading commands unattended. Use a separate output directory for each comparison.

Example `tasks.json` with a repository path relative to the manifest:

```json
[
  {"id":"form-fix","repo":"../fixture-app","revision":"HEAD","task":"Fix the form and verify it.","grade":["python","-m","pytest","-q"]}
]
```

If a case uses the browser, supply a `server` argument list in its manifest entry, such as `["python","-m","http.server","8000","--bind","127.0.0.1"]`, and set `bingo.browser.origin=http://127.0.0.1:8000` for both runs. The runner starts the server from each fresh checkout and stops it after that run.

Example `docs.json`:

```json
[
  {"url":"https://example.invalid/form-guide","title":"Fixture form guide","text":"A submit button sends the form."}
]
```

```powershell
bingo-swe-agent compare tasks.json -m openai/<model> -c bingo.web.snapshot=docs.json -o .bingo/form-eval
```

The report includes grading outcomes, model steps, tool calls, provider Token usage, cost, elapsed time, and compression metrics per task and setting. A missing provider usage field is represented as `null`. The `.bingo/` output may contain task text, command output, and source code. Keep actual task manifests and documentation snapshots inside that ignored directory if they contain private data.
