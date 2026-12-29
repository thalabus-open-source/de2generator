# CLAUDE.md – branch dev-client-implementation

## Project
de²generator (t2b AG) is an OpenAI-compatible proxy in front of the LLM.
This branch adds a client with a tool loop, a local tool service and a mini RAG (bachelor thesis).
Mode "chat": client → de²generator → LiteLLM → model.
Mode "tools": client → LiteLLM directly; tool calls go to the tool service,
protocol in tools/PROTOCOL.md.
The repo is public: no internals, names, hosts, outages or environment details in versioned files.
Work plan and status log are in the private thesis repo under notes/de2generator-plan.md.
Read them before any work.

## Way of working
- At the start of every session: git fetch; report new commits on origin/dev, never merge without
  approval.
- One approved step per session: first the plan, then approval, then implementation.
- Mark facts with evidence (file:line) as [fact], assumptions as [assumption].
- Name checks that were not run.

## Limits
- Change t2b code only with approval (everything except new files in client/, tools/,
  prompts/, data/ and CLAUDE.md). Report anomalies, do not fix them.
- No LLM requests without approval. That also applies to /health/upstream and
  /v1/models against a real endpoint. The default is the mock.

## Secrets
- Never print or commit them; for findings name only file and line.
- Keys only in the environment or .env. Do not open llm_config.json.
- No values, local paths or internal hosts in versioned files.

## Git
- The only remote is origin (GitHub). Never create or use Bitbucket.
- Push only dev-client-implementation, only after explicit approval.
- Never push dev or main. No force push.
- Before every commit: check git status and git diff --cached --stat; never stage config, key
  or .env files.
- New folders get their own .gitignore for index, models and recordings; the .gitignore of t2b
  stays unchanged.
- Commit: subject in the imperative (max. ~60 characters), empty line,
  2–5 bullet points, no Co-Authored-By.

## Documentation
- Language: everything in English – documentation, code comments, docstrings and commit subjects.
- No status log here, but in notes/de2generator-plan.md in the private thesis repo:
  YYYY-MM-DD HH:MM (Europe/Berlin) | step | result | commit
- Propose thesis-relevant observations as finished lines.
  The thesis notes are in the private thesis repo, not here.

## Technical
- Native with .venv (py -3.13), no Docker. Start from the repo root.
- Server on all interfaces (DE2_HOST=0.0.0.0).
- PYTHONUTF8=1, VLLM_BASE_URL without /v1 and without trailing slash.
- On Windows run mock and server in two terminals instead of debug_stack.py.
- Dependencies of the new parts in tools/requirements.txt; requirements.txt stays unchanged.
- Tests with pytest in the .venv.
- Tool service only on 127.0.0.1:8357. Chroma telemetry off.
- Mode "tools": gateway address at runtime from config/llm_config.json, CA bundle via
  SSL_CERT_FILE if needed.
