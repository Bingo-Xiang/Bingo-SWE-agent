# Bingo SWE Agent

Bingo is a fork of [mini-SWE-agent](https://github.com/SWE-agent/mini-swe-agent) with Web tools for software repair. The original MIT license and `mini` CLI are included.

```powershell
uv pip install -e .
bingo-swe-agent run -m openai/<model> -t "Fix the issue in the current repository"
```

Set your model credentials and `BRAVE_SEARCH_API_KEY` in the local environment or in mini's global `.env` file. The Web tools use an exact allowlist of HTTPS documentation hosts. For example, run with `-c 'bingo.web.hosts=["docs.python.org","playwright.dev"]'` using a shell that preserves the JSON quotes, or set the list in a local YAML file. By default, the agent asks for confirmation before executing actions. Its trajectory is written to the gitignored `.bingo/` directory.
