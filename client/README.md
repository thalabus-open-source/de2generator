# Minimal client

Small command line client for de²generator. It sends one question to de²generator via
`POST /v1/chat/completions`; de²generator passes it on to an OpenAI-compatible LLM gateway. The
client prints the answer.

- Model and bearer key come from the client; de²generator passes both through unchanged.
- de²generator answers with finished JSON, not as a token stream.
- The only dependency is `httpx` from `requirements.txt`.

## Setup

In the repository root, with Python 3.13:

```powershell
py -3.13 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

## Configuration

Only via environment variables. Values belong in the shell or in a local `.env` in the repository
root (ignored by Git), never in versioned files.

| Variable | Read by | Purpose |
|---|---|---|
| `VLLM_BASE_URL` | server | base URL of the gateway, without `/v1` and without a trailing slash |
| `DE2_HOST`, `DE2_PORT` | server | bind address and port; bind to localhost only, the server has no authentication of its own |
| `PYTHONUTF8` | Python | UTF-8 output |
| `SSL_CERT_FILE` | server | own CA bundle, only if needed |
| `DE2_BASE_URL` | client | address of de²generator |
| `LLM_MODEL` | client | model name, overridable with `--model` |
| `LLM_API_KEY` | client | bearer key; fallback: `.env` in the repository root |

## Start

Server (first terminal, repository root, stop with Ctrl+C):

```powershell
$env:DE2_HOST = "<localhost only>"
$env:PYTHONUTF8 = "<on>"
$env:VLLM_BASE_URL = "<base URL of the gateway>"
.venv\Scripts\python.exe src\de2generator.py
```

Client (second terminal):

```powershell
.venv\Scripts\python.exe client\minimal_client.py --model "<model name>" "<question>"
```

Further options: `--base-url`, `--max-tokens` (default 2048) and `--timeout` in seconds
(default 120). `--help` shows all of them.

Without a real model: first start `src/test/mock_llm_backend.py`, set `VLLM_BASE_URL` to its address
and give a mock scenario as the model. Address and scenarios are in the docstring of the mock. Set
`LLM_API_KEY` to a placeholder for this.

## Chat client with tool loop

`client/chat.py` is an interactive chat with history. It uses the functions of `minimal_client.py`;
the tool loop according to `tools/PROTOCOL.md` is in `client/toolloop.py`.

```powershell
.venv\Scripts\python.exe -m pip install -r tools/requirements.txt
.venv\Scripts\python.exe -m tools.service                     # tool service, own terminal
.venv\Scripts\python.exe client\chat.py --mode tools --model "<model name>" --system "<prompt file>"
```

- Mode `chat`: via de²generator like `minimal_client.py`.
- Mode `tools`: stream directly to the gateway, address at runtime from the local
  `config/llm_config.json`; own CA bundle via `SSL_CERT_FILE` if needed. Tool calls go to the tool
  service on `127.0.0.1:8357` and appear as a line, such as `→ [mul-1] MUL(3, 4) = 12`. At most
  6 requests per question.
- Reasoning display (mode `tools`, on by default, code in `client/live_view.py`): per round a header
  line `── Runde n/6 ──`, the reasoning live and grey, the recognised tag highlighted with
  `■ Stream angehalten`, the sent `<RESULTS>` in one line and the correction hint marked with `‼`.
  One line summarises the prefix sent along, only new deltas are shown. The answer follows in normal
  type. Switch off with `--no-show-reasoning` or `/reasoning off`; colours off with `--no-color` or
  `NO_COLOR`. Without a terminal (pipe, file) there are no colours.
- Commands: `/mode chat|tools`, `/reasoning on|off`, `/reset`, `/system load <file>`,
  `/system show`, `/help`, `/quit`.
- Only question and final answer go into the history.
- Tests without real requests: `.venv\Scripts\python.exe -m pytest client/tests tools/tests`

## Demo

Flow in mode `tools`, all commands in the repository root. Prerequisites: `.venv` with
`tools/requirements.txt`, local `config/llm_config.json`, `LLM_API_KEY` in the environment or in
`.env`. Replace the placeholders in angle brackets only in the shell.

1. Start the tool service (terminal 1, stop with Ctrl+C). It hooks in the mini RAG at start and
   listens only on `127.0.0.1:8357`:

   ```powershell
   $env:PYTHONUTF8 = "1"
   .venv\Scripts\python.exe -m tools.service
   ```

2. Check the index (terminal 2). The command rebuilds only if the data has changed, otherwise it
   reports "Index aktuell". Then check the service:

   ```powershell
   $env:PYTHONUTF8 = "1"
   .venv\Scripts\python.exe -m tools.rag.build_index
   Invoke-RestMethod http://127.0.0.1:8357/health
   ```

3. Start the chat client in mode `tools` with a prompt (terminal 2). Set `SSL_CERT_FILE` only if an
   own CA bundle is needed:

   ```powershell
   $env:SSL_CERT_FILE = "<CA bundle>"
   .venv\Scripts\python.exe client\chat.py --mode tools --model "<model name>" --system prompts\system_v1.xml
   ```

   Alternatively load the prompt in the running chat: `/system load prompts/system_v1.xml`.

4. Example questions, `/reset` before every question:

   ```text
   /reset
   What is 5 + (3 x 6)?
   /reset
   Where did Joy the Squirrel hide her hazelnuts?
   /reset
   How many sailors did Charly help rescue, and if each sailor gave him 4 biscuits, how many biscuits did he get?
   ```

   Expected: 23 (`MUL`, then `ADD`); Jane's red rain boot (`RAG` on `S-bob_the_cat/B-2`);
   3 sailors and 12 biscuits (`RAG` on `S-charly_the_dog`, then `MUL`). Tool calls appear as a line
   with `→`, a correction hint as `→ Korrekturhinweis gesendet (n/2)`.
   `/quit` ends the chat.

## Output and exit codes

The answer goes to stdout. A statistics line (duration, `recovery_attempts`, tokens) and errors go to
stderr.

| Exit | Meaning |
|---|---|
| 0 | answer received |
| 1 | configuration missing or invalid |
| 2 | de²generator not reachable or timeout |
| 3 | HTTP error or unexpected response |
| 4 | empty answer despite HTTP 200 |

de²generator passes HTTP errors of the gateway on as HTTP 500, without the original error text.

## Security

- The key is never printed, not in error messages either. Key and URLs are removed from error texts.
- Over http the key goes only to localhost.
- Requests with a key never run through a system proxy.
