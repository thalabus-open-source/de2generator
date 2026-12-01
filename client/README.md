# Minimaler Client

Kleiner Kommandozeilen-Client für de²generator. Er schickt eine Frage über
`POST /v1/chat/completions` an de²generator; der reicht sie an ein OpenAI-kompatibles
LLM-Gateway weiter. Der Client gibt die Antwort aus.

- Modell und Bearer-Key kommen vom Client; de²generator reicht beides unverändert durch.
- de²generator antwortet mit fertigem JSON, nicht als Token-Stream.
- Einzige Abhängigkeit ist `httpx` aus `requirements.txt`.

## Einrichtung

Im Repo-Root, mit Python 3.13:

```powershell
py -3.13 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

## Konfiguration

Nur über Umgebungsvariablen. Werte gehören in die Shell oder in eine lokale `.env` im
Repo-Root (von Git ignoriert), nie in versionierte Dateien.

| Variable | Gelesen von | Zweck |
|---|---|---|
| `VLLM_BASE_URL` | Server | Basis-URL des Gateways, ohne `/v1` und ohne Slash am Ende |
| `DE2_HOST`, `DE2_PORT` | Server | Bind-Adresse und Port; nur an localhost binden, der Server hat keine eigene Authentifizierung |
| `PYTHONUTF8` | Python | UTF-8-Ausgabe |
| `SSL_CERT_FILE` | Server | eigenes CA-Bundle, nur falls nötig |
| `DE2_BASE_URL` | Client | Adresse von de²generator |
| `LLM_MODEL` | Client | Modellname, überschreibbar mit `--model` |
| `LLM_API_KEY` | Client | Bearer-Key; Fallback: `.env` im Repo-Root |

## Start

Server (erstes Terminal, Repo-Root, beenden mit Strg+C):

```powershell
$env:DE2_HOST = "<nur localhost>"
$env:PYTHONUTF8 = "<an>"
$env:VLLM_BASE_URL = "<Basis-URL des Gateways>"
.venv\Scripts\python.exe src\de2generator.py
```

Client (zweites Terminal):

```powershell
.venv\Scripts\python.exe client\minimal_client.py --model "<Modellname>" "<Frage>"
```

Weitere Optionen: `--base-url`, `--max-tokens` (Standard 2048) und `--timeout` in Sekunden
(Standard 120). `--help` zeigt alle.

Ohne echtes Modell: zuerst `src/test/mock_llm_backend.py` starten, `VLLM_BASE_URL` auf
dessen Adresse setzen und als Modell ein Mock-Szenario angeben. Adresse und Szenarien stehen
im Docstring des Mocks. `LLM_API_KEY` dabei mit einem Platzhalter belegen.

## Chat-Client mit Tool-Schleife

`client/chat.py` ist ein interaktiver Chat mit Verlauf. Er nutzt die Funktionen aus
`minimal_client.py`; die Tool-Schleife nach `tools/PROTOCOL.md` steht in `client/toolloop.py`.

```powershell
.venv\Scripts\python.exe -m pip install -r tools/requirements.txt
.venv\Scripts\python.exe -m tools.service                     # Tool-Dienst, eigenes Terminal
.venv\Scripts\python.exe client\chat.py --mode tools --model "<Modellname>" --system "<Prompt-Datei>"
```

- Modus `chat`: über de²generator wie `minimal_client.py`.
- Modus `tools`: Stream direkt zum Gateway, Adresse zur Laufzeit aus der lokalen
  `config/llm_config.json`; eigenes CA-Bundle bei Bedarf über `SSL_CERT_FILE`. Tool-Aufrufe
  gehen an den Tool-Dienst auf `127.0.0.1:8357` und erscheinen als Zeile, etwa
  `→ [mul-1] MUL(3, 4) = 12`. Höchstens 6 Anfragen je Frage.
- Reasoning-Anzeige (Modus `tools`, Standard an, Code in `client/live_view.py`): je Runde eine
  Kopfzeile `── Runde n/6 ──`, das Reasoning live und grau, der erkannte Tag hervorgehoben mit
  `■ Stream angehalten`, die gesendeten `<RESULTS>` in einer Zeile und der Korrekturhinweis mit
  `‼` markiert. Den mitgeschickten Präfix fasst eine Zeile zusammen, gezeigt werden nur neue
  Deltas. Die Antwort folgt in normaler Schrift. Ausschalten mit `--no-show-reasoning` oder
  `/reasoning off`; Farben aus mit `--no-color` oder `NO_COLOR`. Ohne Terminal (Pipe, Datei)
  gibt es keine Farben.
- Befehle: `/mode chat|tools`, `/reasoning on|off`, `/reset`, `/system load <datei>`,
  `/system show`, `/help`, `/quit`.
- In den Verlauf gehen nur Frage und Endantwort.
- Tests ohne echte Anfragen: `.venv\Scripts\python.exe -m pytest client/tests tools/tests`

## Demo

Ablauf im Modus `tools`, alle Befehle im Repo-Root. Voraussetzungen: `.venv` mit
`tools/requirements.txt`, lokale `config/llm_config.json`, `LLM_API_KEY` in der Umgebung oder in
`.env`. Platzhalter in spitzen Klammern nur in der Shell ersetzen.

1. Tool-Dienst starten (Terminal 1, beenden mit Strg+C). Er hängt die Mini-RAG beim Start ein
   und lauscht nur auf `127.0.0.1:8357`:

   ```powershell
   $env:PYTHONUTF8 = "1"
   .venv\Scripts\python.exe -m tools.service
   ```

2. Index prüfen (Terminal 2). Der Befehl baut nur neu, wenn sich die Daten geändert haben,
   sonst meldet er „Index aktuell“. Danach den Dienst prüfen:

   ```powershell
   $env:PYTHONUTF8 = "1"
   .venv\Scripts\python.exe -m tools.rag.build_index
   Invoke-RestMethod http://127.0.0.1:8357/health
   ```

3. Chat-Client im Modus `tools` mit Prompt starten (Terminal 2). `SSL_CERT_FILE` nur setzen,
   wenn ein eigenes CA-Bundle nötig ist:

   ```powershell
   $env:SSL_CERT_FILE = "<CA-Bundle>"
   .venv\Scripts\python.exe client\chat.py --mode tools --model "<Modellname>" --system prompts\system_v1.xml
   ```

   Alternativ den Prompt im laufenden Chat laden: `/system load prompts/system_v1.xml`.

4. Beispielfragen, vor jeder Frage `/reset`:

   ```text
   /reset
   What is 5 + (3 x 6)?
   /reset
   Where did Joy the Squirrel hide her hazelnuts?
   /reset
   How many sailors did Charly help rescue, and if each sailor gave him 4 biscuits, how many biscuits did he get?
   ```

   Erwartet: 23 (`MUL`, dann `ADD`); Jane's red rain boot (`RAG` auf `S-bob_the_cat/B-2`);
   3 Sailors und 12 Biscuits (`RAG` auf `S-charly_the_dog`, dann `MUL`). Tool-Aufrufe erscheinen
   als Zeile mit `→`, ein Korrekturhinweis als `→ Korrekturhinweis gesendet (n/2)`.
   `/quit` beendet den Chat.

## Ausgabe und Exit-Codes

Die Antwort geht auf stdout. Eine Statistikzeile (Dauer, `recovery_attempts`, Tokens) und
Fehler gehen auf stderr.

| Exit | Bedeutung |
|---|---|
| 0 | Antwort erhalten |
| 1 | Konfiguration fehlt oder ist ungültig |
| 2 | de²generator nicht erreichbar oder Zeitüberschreitung |
| 3 | HTTP-Fehler oder unerwartete Antwort |
| 4 | leere Antwort trotz HTTP 200 |

HTTP-Fehler des Gateways gibt de²generator als HTTP 500 weiter, ohne den ursprünglichen
Fehlertext.

## Sicherheit

- Der Key wird nie ausgegeben, auch nicht in Fehlermeldungen. Key und URLs werden aus
  Fehlertexten entfernt.
- Über http geht der Key nur an localhost.
- Anfragen mit Key laufen nie über einen System-Proxy.
