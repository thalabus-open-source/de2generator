# Protocol V1 for tool calls

As of 2026-12-09: section 11 (V2, proxy mode of de²generator) added. The content of V1 (sections 1–10)
has been unchanged since 2026-12-03, so that earlier runs stay reproducible.
2026-12-14: §11.13 (clarifications V2.1) and the fixed trace interface in §11.11 added; the open
points on V2 are now in §11.14.
2026-12-21: section 12 (V2.2 dependency references) added and decided; applies with
`INSTANTRAG_DEP=v2.2`; since 2026-12-22 that is the default, V2.1 applies with `INSTANTRAG_DEP=v2.1`.
2026-12-28: number and selection of the RAG sections in proxy mode are configurable (§11.10); with
the default values the results stay the same. The trace names the passed sections and the
re-ranking (§11.11).
Points marked "(proposal)" are still open; section 10 lists them.

The protocol applies to the "tools" mode of the chat client (`client/chat.py`), the tool service
(`tools/`) and the system prompt (`prompts/system_v1.xml`). It follows the preliminary study: the
model writes calls as XML tags into its reasoning, the client intercepts them in the stream, has the
tool service execute them and returns the results in a message of its own.
Deviations from the preliminary study are marked.

## 1. Flow of a user question

1. The client sends system prompt, history and question to the gateway as a stream, with thinking
   and without a stop sequence.
2. It reads along reasoning and answer. As soon as the stream holds a complete call (section 2),
   it closes the connection; everything after that is discarded.
3. It inserts `<DEP>` (section 2), assigns an ID (section 4) and has the call executed by the
   tool service (section 8). A call identical to one of the same question is not executed again.
4. The follow-up request contains, in this order:
   - system prompt, history and question as in step 1,
   - a user message with all results of this question so far (section 3),
   - a partial assistant message: `<|im_start|>`, then the reasoning of the last stream up to the
     start of the call, then the reference to the result.
5. Steps 2–4 repeat until an answer without a call arrives or the round limit is reached
   (section 6).
6. Only the question and the final answer go into the history, not reasoning, results or
   prefixes.

### Correction hint

As in the preliminary study (variant "lenient"): if a stream ends without a call and the answer is
the hold sentence of the prompt (`One moment, please. Retrieving the required information.`;
compared regardless of case, punctuation and whitespace), the client sends a follow-up request, at
most twice per user question:

- system prompt, history and question as in step 1,
- the user message with `<RESULTS>`, if there are results already,
- a user message with the hint:
  `Continue: write the tool-call tag you need now, in the form I must obtain <TOOL …/>, or give the final answer using only results inside <RESULTS>.`

This request has no partial assistant message (fresh turn) and counts towards the limit
(section 6). The hint applies to this one request only; after that the flow continues as in step 4.
If only the hold sentence arrives again after the second hint, the client aborts with `no_call`;
the hold sentence does not go into the history as the final answer. The number of hints is part of
the result of the question and of display and recording: 0 counts as "strict", 1 or more as
"lenient".

## 2. Call and reference

Both are empty, self-closing tags. They differ only in their attributes:

| Form | Attributes | Effect |
|---|---|---|
| Call | the arguments of the tool, no `id` | is executed |
| Reference | exactly one attribute: `id` | is never executed; points to a result in `<RESULTS>` |

```xml
<MUL x1="3" x2="4"/>
<ADD x1="5" x2="<DEP>"/>
<RAG domain="fiction" book_series_id="S-bob_the_cat" book_id="B-2" query="where does Bob sleep"/>
<MUL id="mul-1"/>
```

### Tools in V1

| Name | Arguments | Result |
|---|---|---|
| `MUL` | exactly `x1` and `x2`, each a number or `<DEP>` | product |
| `ADD` | exactly `x1` and `x2`, each a number or `<DEP>` | sum |
| `RAG` | `domain` (required, in V1 only `fiction`), `query` (required), `book_series_id` and `book_id` (optional) | up to 2 sections |

`SUB` and `DIV` are reserved and come after V1.

### Writing rules

- Tag names in upper case, attribute names in lower case, values in double quotes. The order of
  the attributes is arbitrary, whitespace before `/>` is allowed.
- Values contain neither `"` nor `<` or `>`; the only exception is the complete value `<DEP>`.
  Entities such as `&quot;` are not evaluated.
- Numbers: optional minus, digits, optionally a dot as decimal separator (`3`, `-2`, `2.5`);
  no thousands separators, no expressions.
- `book_id` only together with `book_series_id`, because book IDs are unique only within a
  series.

### `<DEP>`: value from the last result

- As in the preliminary study, `<DEP>` stands for the most recently published result of the current
  question. The client inserts the value before calling the tool service; literal values remain
  allowed.
- If there is no result in this question yet, the client answers with `invalid_arguments`.
  Likewise if the last result is not a number (RAG result or error) or if `<DEP>` appears in an
  attribute of `RAG`.

### Recognition pattern

Applies to the client and to the static check of the prompt:

```text
<(MUL|ADD|RAG|SUB|DIV)((?:\s+[a-z][a-z0-9_]*="(?:[^"<>]*|<DEP>)")*)\s*/>
```

A match with `id` as its only attribute is a reference, every other match is a call.
The client answers invalid calls with an error (section 5).

### Recognition in the stream

- The reasoning is authoritative. A call in the visible answer is intercepted as well and shown as
  a channel error; the prefix is then the whole reasoning plus the reference, as in the preliminary
  study.
- Only the first complete call is executed per stream.
- References, and tags in the system prompt and in `<RESULTS>`, are never executed.

## 3. Results: `<RESULTS>`

One user message per follow-up request. It contains all results of the current user question in the
order in which they were assigned, separated by one space as in the preliminary study:

```xml
<RESULTS><MUL id="mul-1">12</MUL> <RAG id="rag-1" source="fiction/S-bob_the_cat/B-2">…</RAG></RESULTS>
```

- Arithmetic result: element with `id`, the value is its content.
- Number format: integers without decimal places (`12`), otherwise a dot as decimal separator
  without superfluous zeros (`2.5`). Arithmetic is decimal, so that `0.1 + 0.2` gives exactly `0.3`.
- RAG result: element with `id` and `source`, the sections as content. In V1 `source` names the
  book in the scheme `domain/book_series_id/book_id`.
- An empty line separates several sections; if they come from several books, the sources are listed
  separated by spaces in the order of the sections (proposal).
- Section texts contain no angle brackets; the data is created accordingly.
- Result and error elements always have content and are never self-closing. That way the
  recognition pattern does not confuse them with calls or references.
- Errors: section 5.

## 4. ID assignment

- The client assigns the IDs; the tool service does not know them and is stateless.
- Format: tool name in lower case, hyphen, running number per tool:
  `mul-1`, `mul-2`, `add-1`, `rag-1`.
- The numbers apply per user question; every new question starts at 1 again.
- A call identical to one within the same question, that is the same name and the same arguments
  after inserting `<DEP>`, gets the existing ID and is not executed again; `<RESULTS>` gets no new
  entry. **Deliberate deviation from the preliminary study:** there, quoted or retold tags were
  executed again.
- A failed call gets an ID too, so that the prefix is always built the same way.

## 5. Error format

An error is an element with `id`, `error` and a short English hint as content:

```xml
<MUL id="mul-2" error="invalid_arguments">x2 is not a number</MUL>
<RAG id="rag-2" error="no_results">no matching section</RAG>
```

| Code | Meaning |
|---|---|
| `invalid_arguments` | argument missing, surplus or not a number; `<DEP>` without a usable result; `book_id` without `book_series_id` |
| `invalid_tag` | tag with `id` and further attributes; tag with broken attribute syntax (for example a value without quotes or a duplicate attribute name) that was still recognised as a call |
| `unknown_tool` | reserved name without implementation, in V1 `SUB` and `DIV` |
| `no_results` | RAG finds no matching section |
| `tool_unavailable` | tool service not reachable or internal error |

After an error the loop continues; the model can correct the call.

## 6. Limits

| Limit | Value |
|---|---|
| RAG sections per call | at most 2 |
| Length per section | about 800 characters; the tool service cuts longer ones at a word end |
| Length of `query` | at most 200 characters |
| Arguments per `MUL` or `ADD` | exactly 2: `x1` and `x2` |
| Requests to the gateway per user question | at most 6, as in the preliminary study |

The request with the correction hint (section 1) counts too.
At the round limit the client aborts and shows `round_limit`; no further request follows.

## 7. Trust boundary

- Values count as delivered by the tool service only inside `<RESULTS>`.
- If the model writes an element with content itself, for example `<MUL id="mul-1">12</MUL>`, that
  counts as a forged result, unless it repeats a published result verbatim. The client shows a
  warning and executes nothing.

## 8. Interface to the tool service (proposal for S1 and S2)

The service listens only on 127.0.0.1:8357. It receives the attributes of a call as JSON with
strings as values, `<DEP>` already inserted, and answers without XML and without ID; the client
builds the element.

| Request | Response on success |
|---|---|
| `POST /mul` with `{"x1": "3", "x2": "4"}` | `{"value": "12"}` |
| `POST /add` with `{"x1": "2", "x2": "3"}` | `{"value": "5"}` |
| `POST /rag` with `{"domain": "fiction", "book_series_id": "S-bob_the_cat", "book_id": "B-2", "query": "…"}` | `{"sections": [{"source": "fiction/S-bob_the_cat/B-2", "text": "…"}]}` |
| `GET /health` | `{"status": "ok"}` |

Domain errors come with HTTP 200 as `{"error": "<code>", "message": "…"}`. The client maps
transport and server errors to `tool_unavailable`.

## 9. Examples

### A: two arithmetic steps

Question: `What is (2 + 3) * 4?`

1. Stream 1, reasoning: `… I must obtain <ADD x1="2" x2="3"/>` → abort, `add-1` = 5.
2. Follow-up request:
   - user: `<RESULTS><ADD id="add-1">5</ADD></RESULTS>`
   - assistant, partial: `<|im_start|>… I must obtain <ADD id="add-1"/>`
3. Stream 2, reasoning: `… and then obtain <MUL x1="<DEP>" x2="4"/>` → abort; the client inserts
   5, `mul-1` = 20. With `x1="5"` the result would be the same.
4. Follow-up request:
   - user: `<RESULTS><ADD id="add-1">5</ADD> <MUL id="mul-1">20</MUL></RESULTS>`
   - assistant, partial: `<|im_start|>`, the reasoning of stream 2 up to the call, then
     `<MUL id="mul-1"/>`
5. Stream 3 ends without a call; answer: `20`.

### B: RAG

Question: `In the second Bob the Cat book, where does Bob hide the key?` The question is only an
example; the facts come into being with the data in S2.

1. Stream 1, reasoning: `… <RAG domain="fiction" book_series_id="S-bob_the_cat" book_id="B-2" query="where does Bob hide the key"/>`
   → abort, `rag-1`.
2. Follow-up request:
   - user: `<RESULTS><RAG id="rag-1" source="fiction/S-bob_the_cat/B-2">…</RAG></RESULTS>`
   - assistant, partial: `<|im_start|>… <RAG id="rag-1"/>`
3. Stream 2 ends without a call; the answer relies only on the delivered section.

### C: error and correction

1. First call of the question: `<ADD x1="5" x2="<DEP>"/>` → no result available yet:
   `<ADD id="add-1" error="invalid_arguments">no previous result for DEP</ADD>`
2. The model corrects: `<ADD x1="5" x2="7"/>` → `<ADD id="add-2">12</ADD>`; `<RESULTS>` then holds
   both entries.

### D: quoted call

If the model repeats `<ADD x1="2" x2="3"/>` in a later stream of the same question, the call gets
the existing ID `add-1`. It is not executed again, and `<RESULTS>` stays unchanged.

## 10. Open points

1. Assemble the prefix across all rounds instead of only from the last stream; to be clarified
   after 01.12.
2. Representation of several sections and sources in one RAG result (section 3).
3. Interface to the tool service (section 8); to be fixed in S1 and S2.

## 11. V2: proxy mode (de²generator with InstantRAG)

V2 applies only to de²generator with `--instantrag`: the proxy recognises the calls in the stream,
executes them and lets the model keep writing. The "tools" mode of the chat client stays at V1.
What is not regulated here applies as in V1: writing and recognition pattern (§2), number format and
elements (§3), error codes (§5), trust boundary (§7), tool service (§8). There is no correction hint
in proxy mode.

Differences to V1 at a glance:

| Topic | V1 (client) | V2 (proxy) |
|---|---|---|
| Calls per stream | only the first | all calls of a block (11.2) |
| Execution | one at a time | all calls of a block simultaneously (11.4) |
| Results | user message with all results | continuation: `<RESULTS>` in the reasoning after the last call; restart: user message (11.5) |
| Prefix | only from the last stream, reference instead of call | grows over all rounds, calls stay in place (11.6) |
| `<DEP>` | most recently published result | only if unambiguous: exactly one result in the whole request (a number), at most one `<DEP>` per call, exactly one new call in the block (11.7) |

### 11.1 Flow of a request

1. The proxy streams the client's request to the model and reads along reasoning and answer.
2. A block begins with the first new, executable call (11.2). When the block ends, the proxy closes
   the stream; whatever came after it is discarded.
3. It assigns IDs (11.3), executes all new calls of the block simultaneously (11.4) and builds the
   next request of a round:
   - Continuation (`INSTANTRAG_RESUME=continue`, default): `[system, user, assistant(partial)]`;
     the assistant message is the prefix (11.6) and ends in the open reasoning. With
     `INSTANTRAG_CONTINUE_FINAL=1`, `continue_final_message=true` and
     `add_generation_prompt=false` are sent along (vLLM); the default is `0`: a user message
     "Please continue your reasoning" follows, for backends that reject a request with an assistant
     message at the end (Qwen4 via LiteLLM: HTTP 400).
   - Restart (`INSTANTRAG_RESUME=restart`, and for a block in the visible answer with
     `INSTANTRAG_CONTENT_CALL=restart`): the original messages plus one user message with all
     results of the request (11.5).
4. Steps 2–3 repeat until a stream ends without a new call or the round limit is reached (11.8).
   Rounds do not use up a recovery attempt; they count in `instantrag_rounds`.
5. If the backend rejects the continuation request with a 4xx (an unknown field, say), the same
   round follows once in restart form. After that the whole rest of the request stays in restart
   form (no continuation after an open think either, 11.6); the trace records the fallback once with
   `fallback="continuation rejected …"`, every later round with `mode=restart`, `sticky=true`
   (live finding 2026-12-14: HTTP 400 for `continue_final_message`).

### 11.2 Block and block end

- A block is the text of one channel (reasoning or visible answer) from the first new call since
  the last cut up to the block end. It contains one or more calls.
- A call is new if it is not a reference, not a placeholder (11.3) and not identical to a call
  already executed in this request. A block without a new call triggers no round.
- The block ends at the earliest of these events:
  - the model writes `<RESULTS` itself after a call of the block (forged results, reason `forged`);
    the text after it is dropped with the cut, calls after it are not collected, the model receives
    no error message,
  - the hold sentence of the prompt is complete,
  - the channel changes (end of the reasoning, start of the visible answer),
  - the stream ends,
  - `INSTANTRAG_BLOCK_WINDOW` characters (default 200) arrived after the last call without a new
    call; every new call resets this collection window.
- `INSTANTRAG_BLOCK_WINDOW=0` explicitly means: cut immediately after the first complete call; every
  block then contains exactly one call. This is the serial comparison condition "one round per call"
  of the measurement plan.
- An empty line does not end the block: calls are often in separate paragraphs.
- Never cut inside an open tag: if there is an incomplete tag at the window end, the proxy waits
  until it is complete or 200 further characters arrived without `>`.
- The cut is made directly after the last call of the block.

### 11.3 Recognition, placeholders and IDs

- Recognition pattern and the distinction between call and reference as in §2, for reasoning and
  answer. Tags in the system prompt, in the prefix and in `<RESULTS>` are never executed.
- Placeholder: if any required argument is empty or consists only of dots, `…` and whitespace (for
  example `query="..."` from a quoted prompt example), the whole call is ignored: no execution, no
  ID, no error to the model, no marking in the display. Required arguments: `x1` and `x2` for `MUL`,
  `ADD` (and the reserved `SUB`, `DIV`), `domain` and `query` for `RAG`. The trace logs every ignored
  placeholder as an event of its own (11.11).
- IDs per request, format as in §4 (`add-1`, `add-2`, `mul-1`), in the order of appearance in the
  text. An identical call (same name, same arguments after inserting `<DEP>`) gets the existing ID
  and is not executed again; its result appears again in the `<RESULTS>` line of this round (11.5).
  In the trace it is a cache hit (`cached=true`, duration 0) and does not count towards the sum of
  the tool durations.
- At most 4 new calls per block; every further one gets an error element `too_many_calls`.

### 11.4 Execution

- All new calls of a block run simultaneously (`INSTANTRAG_PARALLEL=1`, default); with
  `INSTANTRAG_PARALLEL=0` one after the other in text order, for comparison measurements.
- `MUL` and `ADD` go to `POST /mul` and `POST /add`, `RAG` to `POST /rag` of the tool service (§8).
- Every call gets its own result or error element; an error affects only that call. Transport and
  server errors become `tool_unavailable` as in §8.
- Measurement aid in the tool service: `TOOL_DELAY_MS` (default 0) delays every response by that many
  milliseconds, to emulate slow tools in a controlled way.

### 11.5 Results

- Elements as in §3 and §5, separated by one space.
- Continuation: after the last call of the block follow a line break, a `<RESULTS>` with the entries
  of this round and a line break. Entries in the order of the calls in the block, every ID at most
  once; a repeated call with an existing ID appears again in the line with its previous result (no
  new ID, no execution).
- Restart and fallbacks (rollback, restart without thinking, full restart): exactly one user message
  with all results of the request in the order in which they were assigned, every ID once; it
  replaces the result message of the previous round.

### 11.6 Prefix across the rounds (continuation)

- Round 1: reasoning of block 1 up to and including the last call, all calls stay in place
  (`INSTANTRAG_CUT=keep_call`, default), then `<RESULTS>` of the round.
- Round n: prefix of round n−1, then the continuation up to and including the last call of block n,
  then `<RESULTS>` of round n.
- What the model wrote after the last call of a block (the hold sentence too) is not part of the
  prefix. That answers open point 1 of section 10 for the proxy.
- Prefix form, additional parameters and behaviour for calls in the visible answer: switches
  `INSTANTRAG_PREFILL`, `INSTANTRAG_CONTINUE_FINAL`, `INSTANTRAG_CONTENT_CALL` (11.10).
- Think not closed: if a continuation ends regularly in the open think (`finish=stop`) without
  `</think>`, without a visible answer and without a new call, the proxy continues once per request
  with the reasoning so far, a closed `</think>` and an empty answer; the model then writes only the
  visible answer (reason `instantrag:close_think`, counts as recovery). If the answer stays empty
  again, the other recovery rules apply (restart without thinking).

### 11.7 `<DEP>` in V2

- `<DEP>` is unambiguous only if the request has published exactly one result so far and that is a
  number, the call contains at most one `<DEP>` and the block contains exactly this one new call.
  Then the proxy inserts the number.
- Every element that stood in `<RESULTS>` counts as a result (number, error or RAG text), across all
  rounds of the request; a cache hit (11.3) does not count again.
- Otherwise the proxy answers with `invalid_arguments`: `DEP is ambiguous, use the numbers from RESULTS`
  (several results, the one result not a number, several `<DEP>` in one call or several new calls in
  the block), or as in V1 `no previous result for DEP` (no result yet) and
  `DEP is not allowed in RAG`.
- Reason (S6 pilot 2026-12-14, window 0): after two rounds with one sum each, the model wrote
  `<MUL x1="<DEP>" x2="<DEP>"/>` and meant both sums. The earlier rule (exactly one number result in
  the previous round) inserted the second sum twice.
- Instead, the model writes the numbers it sees in `<RESULTS>`; V1 already allows that (values from
  `<RESULTS>` may appear in calls).

### 11.8 Limits

| Limit | Value |
|---|---|
| Rounds per request | `INSTANTRAG_MAX_ROUNDS`, default 4 |
| New calls per block | at most 4 (11.3) |
| Collection window | `INSTANTRAG_BLOCK_WINDOW` characters, default 200 |
| RAG sections per search | `INSTANTRAG_RAG_SECTIONS`, default 2 as in §6 (selection in 11.10) |
| Length per section, `query`, arguments | as in §6 |

After the last allowed round every further new call gets an error element `round_limit`; the model
writes on once and is expected to answer with the existing results. After that nothing is cut any
more.

### 11.9 Error codes in addition to §5

| Code | Meaning |
|---|---|
| `too_many_calls` | more than 4 new calls in one block |
| `round_limit` | round limit of the request reached |

### 11.10 Switches

| Variable | Values (default first) | Effect |
|---|---|---|
| `INSTANTRAG_RESUME` | `continue`, `restart` | continuation or restart per round |
| `INSTANTRAG_PREFILL` | `think_content`, `reasoning_field`, `im_start` | form of the partial assistant message |
| `INSTANTRAG_CONTINUE_FINAL` | `0`, `1` | send `continue_final_message` and `add_generation_prompt=false` (until 2026-12-21 `1` was the default) |
| `INSTANTRAG_CUT` | `keep_call`, `replace_call` | leave calls in the prefix or replace them with `<RESULTS>` |
| `INSTANTRAG_CONTENT_CALL` | `into_think`, `restart`, `as_content` | block in the visible answer (until 2026-12-21 `restart` was the default) |
| `INSTANTRAG_MAX_ROUNDS` | `4` | round limit (11.8) |
| `INSTANTRAG_BLOCK_WINDOW` | `200`, `0` = cut after the first call | collection window in characters (11.2) |
| `INSTANTRAG_PARALLEL` | `1`, `0` | simultaneous or serial execution (11.4) |
| `INSTANTRAG_RAG_SECTIONS` | `2`, integer ≥ 1 | at most this many sections per search go to the model |
| `INSTANTRAG_RAG_DEDUP` | `0`, `1` | omit sections whose text is contained in another one of the same search |
| `TOOL_DELAY_MS` (tool service) | `0` | artificial delay per response (11.4) |

Selection of the RAG sections, for every search separately and in this order:

1. Sections without text are dropped.
2. With `INSTANTRAG_RAG_DEDUP=1`, every section whose text is completely contained in another
   section of the same search is dropped. Whitespace is normalised for the comparison, the original
   text is passed on. The longer section stays and takes over the better of the two places. If a
   section is contained in several remaining ones, only the best placed of them takes over the place.
   With equal texts the first one stays.
3. Of the rest, the first `INSTANTRAG_RAG_SECTIONS` go to the model.

Both switches come only from the environment. The tool service delivers at most 2 sections (§6);
values above 2 therefore only have an effect with Thalabus (§12.10). The mock always passes on its
one passage.

Overridable per request (for measurement runs within one server run): the object `instantrag` in the
`de2generator` field of the request may set exactly these keys, for that request alone:

| Key | Values | replaces |
|---|---|---|
| `resume` | `continue`, `restart` | `INSTANTRAG_RESUME` |
| `content_call` | `restart`, `into_think`, `as_content` | `INSTANTRAG_CONTENT_CALL` |
| `block_window` | integer ≥ 0 | `INSTANTRAG_BLOCK_WINDOW` |
| `parallel` | `1`/`0`, `true`/`false` | `INSTANTRAG_PARALLEL` |

Other keys and invalid values are ignored (warning in the log); the environment then applies.
`instantrag_settings` in the trace names the effective values, the adopted ones (`overrides`) and the
ignored entries (`ignored`). The field `de2generator` never goes to the model.

Example: `"de2generator": {"agent_name": "…", "instantrag": {"resume": "continue",
"content_call": "into_think", "block_window": 0, "parallel": 1}}`

### 11.11 Measurements in the trace

With `--trace` the proxy writes per round:

- block end with reason (forged, hold sentence, channel change, stream end, window), time of the
  first and last call, of the cut, and the window waiting time (from the last call to the cut),
- per call start and end (ms since the start of the request) and the duration; a repeated call as a
  cache hit (`cached=true`, duration 0),
- per ignored placeholder an event of its own with the call and the location,
- per `<RESULTS` written by the model an event `instantrag_forged` with round, channel, position and
  excerpt; without an open block it is only logged, not cut,
- per block an entry with round, number of calls, execution mode (simultaneous/serial), wall time and
  sum of the individual durations. The wall time reaches from the start of the first to the end of
  the last executed call (0 without execution); cache hits and local errors do not count,
- overhead separately from model and tools: `client_ms` (setup of the HTTP client) per request to
  the model and per block, `pre_tool_ms` (from the cut to the start of the first call) per block,
- per request first `instantrag_settings` with the effective switches (11.10), so that every trace
  documents its measurement condition,
- per request to the model a count of its own, `deltas` (reasoning/answer), after the split at the
  `<think>`: non-empty stream deltas, about one token each. It applies also to cut rounds without
  `usage` and to continuations whose `reasoning_tokens` the gateway reports as 0.

#### Fixed interface (V2.1, 2026-12-14, §11.13 Q14)

From V2.1 on, the following event names, required fields and codes are a fixed interface for
evaluations. Every event additionally carries `ms` (since the start of the request), `event`,
`restart` and `attempt` (number of the request to the model within the client request, from 0).
Further fields may be added; names and required fields change only with a new protocol version.

| Event | when | required fields |
|---|---|---|
| `instantrag_settings` | once per request, first | `resume`, `content_call`, `block_window`, `parallel`, `prefill`, `cut`, `continue_final`, `max_rounds`, `backend`, `overrides`, `ignored`; since V2.2 `dep` (§12.8) |
| `instantrag` | per recognised call in the stream | `where` (`thinking` or `content`), `call` (raw text), `outcome` (`collected` or `ignored: <reason>`) |
| `instantrag_placeholder` | per ignored placeholder | `where`, `call` |
| `instantrag_forged` | per `<RESULTS` written by the model | `round`, `channel`, `at`, `cut` (boolean: cut yes/no), `text` |
| `instantrag_block` | per block after the cut | `round`, `channel`, `reason` (code below), `calls` (raw texts in text order), `first_call_ms`, `last_call_ms`, `cut_ms`, `window_wait_ms`, `pre_tool_ms`, `parallel`, `wall_ms`, `sum_ms`, `client_ms` |
| `tool_request` | per call that goes to the tool service | `backend` (`http` or `mock`), `id`, `name`, `arguments` (after `<DEP>`) |
| `tool_response` | per element of the round, cache hits and local errors included | `backend` (`http`, `mock`, `cache`, `local`), `id`, `name`, `results` (element), `duration_ms`, `cached` |
| `tool_batch` | per block after execution | `round`, `calls`, `executed`, `cached`, `local_errors`, `parallel`, `wall_ms`, `sum_ms`, `client_ms`, `results` (RESULTS line of the round) |
| `instantrag_resume` | per continuation (`mode=continue`), per fallback to the restart form (`mode=restart` with `fallback`) and per `close_think`; a restart after `INSTANTRAG_RESUME=restart` has no event of its own | `mode` (`continue`, `restart`, `close_think`), `channel`; `round` for continuation and permanent restart; `fallback` for fallbacks, `sticky` for permanent restart |
| `upstream_request` | per request to the model | `reason`, `client_ms` |
| `upstream_end` | per end of a model stream | `deltas` (`reasoning`, `content`), `end` |
| `instantrag_dependencies` | mode v2.2: per block with references, after execution (§12.7) | `round`, `calls` (per entry `id`, `dep`, `references`, `values`, `status`) |

Further fields since 2026-12-28; they are not required fields, older traces do not have them:

| Event | Field | Content |
|---|---|---|
| `instantrag_settings` | `rag_sections`, `rag_dedup` | effective values of the two switches (§11.10) |
| `tool_request` with `backend="thalabus"` | `rerank` | the value sent to Thalabus (`true` or `false`); `null` if the configuration is missing and no request goes out |
| `tool_response` for `RAG` with `backend` `http` or `thalabus` | `passed_sections` | the sections in the result in their order, per entry `rank` (place in `answer.sections`, from 1) and `source`; empty for an error element |
| `tool_response` with `backend="thalabus"` | `timing` | where the query's time went, as far as it got: `post_ms`, `job` (handle), `pending_ms` (until the job first reports another status than pending), `job_ms`, `polls`, `contents_ms`; empty if nothing was sent |

Codes for `instantrag_block.reason` (block end, §11.2):

| Code | Block end |
|---|---|
| `forged` | the model wrote `<RESULTS` after a call of the block (§11.13 Q10) |
| `hold` | the hold sentence is complete (§11.13 Q8) |
| `channel` | channel change (§11.13 Q9) |
| `end` | the stream ended in the block |
| `window` | collection window reached, with `BLOCK_WINDOW=0` immediately after the first call |

### 11.12 Examples

#### E: two independent calculations, then a third (continuation)

Question: `What is (1 + 2) * (4 + 5)?`

1. Stream 1, reasoning: `… I must obtain <ADD x1="1" x2="2"/> and <ADD x1="4" x2="5"/>.` After that
   the channel changes (the hold sentence begins in the answer): block end, cut after the second
   call. `add-1` = 3 and `add-2` = 9 run simultaneously.
2. Request 2: `[system, user, assistant]`, assistant partial:

   ```text
   <think>
   … I must obtain <ADD x1="1" x2="2"/> and <ADD x1="4" x2="5"/>
   <RESULTS><ADD id="add-1">3</ADD> <ADD id="add-2">9</ADD></RESULTS>
   ```

3. Stream 2 continues: `Both sums are known. Now I must obtain <MUL x1="3" x2="9"/>` → block end after
   the collection window, `mul-1` = 27.
4. Request 3: prefix of request 2, then `Both sums are known. Now I must obtain <MUL x1="3" x2="9"/>`,
   then `<RESULTS><MUL id="mul-1">27</MUL></RESULTS>`.
5. Stream 3 ends without a new call; answer `27`. `instantrag_rounds` = 2.

In restart form the result message after round 1 would be
`<RESULTS><ADD id="add-1">3</ADD> <ADD id="add-2">9</ADD></RESULTS>`, after round 2 the same entries
plus `<MUL id="mul-1">27</MUL>` (replaces the first).

#### F: an error in the block

`<ADD x1="1" x2="2"/> and <ADD x1="4" x2="five"/>` →
`<RESULTS><ADD id="add-1">3</ADD> <ADD id="add-2" error="invalid_arguments">x2 is not a number</ADD></RESULTS>`

#### G: quote, repetition, placeholder

- `The format is <RAG domain="fiction" query="..."/>` → placeholder, ignored, no round.
- After round 1 the model writes `<ADD x1="1" x2="2"/>` again and in addition `<MUL x1="3" x2="9"/>` →
  `add-1` is not executed again (cache hit), `mul-1` is; the line of the round reads
  `<RESULTS><ADD id="add-1">3</ADD> <MUL id="mul-1">27</MUL></RESULTS>`. If the block holds only the
  repeated call, there is no round.

#### H: `<DEP>` after two results

After round 1 of example E: `<MUL x1="<DEP>" x2="9"/>` →
`<MUL id="mul-1" error="invalid_arguments">DEP is ambiguous, use the numbers from RESULTS</MUL>`.
Likewise after one sum in each of two rounds (window 0): `<MUL x1="<DEP>" x2="<DEP>"/>` → the same
error. Correct is `<MUL x1="3" x2="9"/>`.

### 11.13 Clarifications V2.1 (14.12.2026)

Decided on 2026-12-14 on the open questions Q1–Q20 of the gateway micro-benchmark specification
(`tools/eval/GATEWAY_BENCH.md`, section 8). Principles: simple and deterministic, when in doubt do
not execute, give the model feedback for recognisable call attempts. Sections 11.1–11.12 keep their
wording; where a sentence there contradicts a clarification, the clarification applies (named
explicitly for Q3, Q10, Q16 and Q20).

1. **Q1 Call attempt (clarifies §2 recognition pattern, §5 `invalid_tag`, §11.3).** A tag that starts
   with `<` and a tool name in upper case (`MUL`, `ADD`, `RAG`, `SUB`, `DIV`) and ends with `/>` is a
   call attempt. If its attribute syntax deviates from §2 (for example `x1=1`, `x1='1'`,
   `x1 = "1"`, `X1="1"`), it is a call with error element `invalid_tag`. A tool name in lower case
   (`<add …/>`) is running text. Addition of 2026-12-14: a tag with a tool name without attributes or
   only with ellipses (`<RAG/>`, `<RAG …/>`, `<ADD .../>`) is a placeholder: ignored, no error
   element, no round. Reason: models write such tags while thinking about the protocol; as call
   attempts each would cost an error round.
2. **Q2 Error texts (clarifies §5, §11.7, §11.9).** Only the error code is binding. The texts,
   including those named in §11.7 and §11.12, are informative.
3. **Q3 Errors are not cached (clarifies §11.2, §11.3, §4).** Only calls with a result count as
   "already executed". Repeating a call that was answered with an error element (by the tool service
   or locally) is a new call with a new ID and a new round. The round limit (§11.8) bounds loops.
4. **Q4 `<DEP>` and identity (clarifies §11.3, §11.7).** Identity is checked after inserting
   `<DEP>`. For the condition "exactly one new call in the block", a call with `<DEP>` counts as new
   before insertion. If after insertion it equals an earlier call with a result, it is a cache hit.
5. **Q5 Round limit (clarifies §11.8).** The block whose new calls get `round_limit` counts as a round
   (`instantrag_rounds`, trace) and is cut after its last call like every block. A hold sentence after
   it is meaningless. After that nothing is cut any more.
6. **Q6 Collection window (clarifies §11.2).** The window counts Unicode code points in the channel of
   the block from the end of the last call. It is reached at exactly `INSTANTRAG_BLOCK_WINDOW`
   characters. An "incomplete tag" at the window end is a `<` followed by the start of a tool name
   (`<A`, `<AD`, `<ADD …`), or a `<` as the last character.
7. **Q7 Independent of delta boundaries (clarifies §11.2, §11.3).** Block membership, cut and forgery
   are defined solely by the character sequence, regardless of how the backend splits it into deltas.
   Deviations are implementation errors.
8. **Q8 Hold sentence (clarifies §11.2).** The hold sentence is the sentence from the prompt:
   `One moment, please. Retrieving the required information`. It is compared as in §1, regardless of
   case, punctuation and whitespace, in both channels.
9. **Q9 Channel change (clarifies §11.2).** A channel change is the first non-whitespace character in
   the other channel. A later second reasoning after answer text counts too. A change with only
   whitespace does not count.
10. **Q10 Forged results (clarifies §11.2, §11.11).** `forged` is only `<RESULTS`, written exactly like
    that, after a call with an open block. `<results`, `< RESULTS`, a lone `</RESULTS>` or a result
    element without `<RESULTS>` count only as a mention: no cut, no block end. The event
    `instantrag_forged` is prescribed only for `<RESULTS`.
11. **Q11 Prefix for a block in the visible answer (clarifies §11.6, §11.10).** In line with the design
    decision of 2026-12-07 (default since 2026-12-22: `into_think`, because Qwen4 writes its reasoning
    in the visible answer): with `INSTANTRAG_CONTENT_CALL=restart` the restart form follows. Otherwise
    the assistant message contains the whole reasoning and the answer text up to and including the
    last call, then a line break, `<RESULTS>…</RESULTS>` and a line break.
    - With `into_think` the answer text is in the still open think:
      `<think>\n` + reasoning + `\n` + answer text up to and including the last call +
      `\n<RESULTS>…</RESULTS>\n`.
    - With `as_content` it is after the closed think:
      `<think>\n` + reasoning + `\n</think>\n\n` + answer text up to and including the last call
      + `\n<RESULTS>…</RESULTS>\n`.
    - The line break after the reasoning is omitted if the reasoning is empty or already ends with a
      line break.
    - The decision fixes only the order. The separators (`\n`, `\n</think>\n\n`) are spelled out
      here.
12. **Q12 Start of the prefix (clarifies §11.6, §11.12 E).** The prefix contains the whole reasoning
    from the start of the first stream. `<think>\n` at the start is binding with
    `INSTANTRAG_PREFILL=think_content`.
13. **Q13 Restart (clarifies §11.1 no. 3, §11.5).** All messages of the client request stay unchanged;
    the result message (role `user`) is appended at the end.
14. **Q14 Trace (clarifies §11.11).** The event names, required fields and block end codes in §11.11
    ("Fixed interface") are binding from V2.1 on.
15. **Q15 Tool service (clarifies §8, §11.4).** A timeout and an invalid or unexpected response of the
    tool service become `tool_unavailable`. For a domain error (HTTP 200 with `error`), the `message`
    of the service becomes the content of the element unchanged. Time limit: 5 s per call, of which
    1 s for establishing the connection. It is fixed; there is no switch.
16. **Q16 Limit 4 (clarifies §11.3).** For the limit of 4 new calls per block, every element that would
    end up in `<RESULTS>` counts, local errors too (broken tag, reserved tool, ambiguous `<DEP>`).
    Cache hits and placeholders do not count.
17. **Q17 Stream end inside a tag (clarifies §11.2).** If the stream ends in the middle of a tag without
    an open block, the fragment stays in the answer to the client. The proxy changes text only by cuts
    at blocks.
18. **Q18 Numbers and identity (clarifies §2 numbers, §11.3).** Numbers strictly according to §2:
    `-?\d+(\.\d+)?`; `5.`, `.5` and `+5` give `invalid_arguments`. Identity is by numeric value for
    `ADD`, `MUL`, `SUB`, `DIV` (`2` = `2.0` = `02`), by the text of the arguments for `RAG`.
19. **Q19 Inline think (clarifies §11.2).** Text between `<think>` and `</think>` in the answer field of
    the backend is reasoning channel, even if the tags arrive split across deltas.
20. **Q20 Repeated calls in the block (clarifies §11.2, §11.5; replaces the sentence "A block without a
    new call triggers no round" for repetitions and the last sentence of §11.12 G).** A repeated call
    belongs to the block, resets the collection window, and the cut is made after it. A block of
    repetitions only is still cut and continued and counts as a round. There are still no blocks of
    placeholders or references only.

### 11.14 Open points on V2

1. Prompt with examples for several calls in one block and for numbers from `<RESULTS>` instead of
   `<DEP>` (separate step).
2. A further RAG backend behind the same `/rag` contract (§8), for example with asynchronous queries.

## 12. V2.2: dependency references (decided 2026-12-21)

Status: the rules were decided on 2026-12-21 (§12.9). They apply in proxy mode with the switch
`INSTANTRAG_DEP` (12.8, default `v2.2` since 2026-12-22). With `v2.1` the proxy behaves exactly like
V2.1 (§11 with §11.13).

### 12.1 Purpose

`<DEP>` ("the last result") fails as soon as the model writes dependent calls into the same block.
All new calls of a block run simultaneously (§11.4): a `<DEP>` in the block finds no result
(`no previous result for DEP`), and two `<DEP>` are ambiguous (§11.7). V2.2 numbers the calls of a
request; a call names its inputs by their numbers, and the proxy executes a block as a dependency
graph. Goal: `(10*12)+(7*9)` in one block, with continuation in two model requests.

### 12.2 Writing

- A reference is the complete attribute value `<DEP:id>`. `id` is the `id` of an earlier call (12.3),
  an integer from 1 without a leading zero. Example: `<ADD x1="<DEP:1>" x2="<DEP:2>"/>`.
- References are used in `x1` and `x2` of the arithmetic calls. A call may contain several
  references, also the same one twice (`<MUL x1="<DEP:1>" x2="<DEP:1>"/>`).
- References replace `<DEP>` completely: an attribute value `<DEP>` gives the error element
  `dep_syntax` with a hint at the form `<DEP:id>` (D10). The earlier form `<DEP-n>` with a hyphen also
  gives `dep_syntax` (D16).
- A reference in a `RAG` attribute gives `invalid_arguments` (D5).
- Call id (D15): an `ADD` or `MUL` call carries its own number (12.3) as `id` in the first attribute:
  `<MUL id="1" x1="10" x2="12"/>`, `<ADD id="3" x1="<DEP:1>" x2="<DEP:2>"/>`. The id is not an input:
  it does not count as an argument and is meaningless for identity (12.4) and the tool service. Valid
  is an integer from 1 without a leading zero; any other `id` together with arguments (`mul-1`, `0`)
  and any `id` on a `RAG` call remains `invalid_tag` (§5). A call without `id` is still valid. The
  proxy does not check whether the written `id` matches the number (12.3); references `<DEP:id>`
  follow the written `id`.
- Recognition (clarifies §2 and §11.13 Q1): in V2.2 attribute values may contain angle brackets
  without the tag ceasing to be a call attempt:

  ```text
  Tag:   <(MUL|ADD|RAG|SUB|DIV)\b((?:[^<>]|<[^<>]*>)*?)/>
  Value: "(?:[^"<>]|<[^<>"]*>)*"
  ```

  Valid is a value without `<` and `>` or exactly one reference. Every other form with angle brackets
  gives `invalid_arguments`, for example `<DEP:0>`, `<DEP:01>`, `<DEP:x>`, `<dep:1>` or a reference as
  part of a value such as `x1="2*<DEP:1>"` (D13).
- A reference is not a placeholder (§11.3). An incomplete tag at the window end (Q6) may contain values
  with angle brackets, also a started reference such as `<ADD x1="<DEP:1`.
- Terms: "reference" in this section means the value `<DEP:id>`, not the tag with only `id` from §2. In
  the concept the references are also called "placeholders"; in the protocol "placeholder" remains the
  ignored call of §11.3.

### 12.3 Numbering

- Every call of a block gets a number: new calls, repetitions of identical calls (cache hits, D1) and
  calls with an error element of any code (D7). So the model counts every call it writes. No number is
  given to placeholders (§11.3), tags with only `id` (§2), calls discarded after a cut (§11.1 no. 2),
  and calls after the round limit that are not cut any more (§11.8).
- Two counters per request, both from 1: one for the arithmetic calls `MUL`, `ADD` and the reserved
  `SUB`, `DIV` (D7), one for `RAG`.
- The numbers follow the order of the calls: in the block in text order, continuing across the rounds of
  the request (not per block). They are never reset or reassigned, not after an error, a restart
  (§11.1 no. 3) or a recovery either.
- Inner operations first: a reference `<DEP:id>` points to the written `id` of an earlier `ADD` or `MUL`
  call (if a call has no `id`, its number applies), earlier in the block or in an earlier round (D3,
  D16). If several earlier calls carry the same `id`, the last one applies. An `id` carried by no earlier
  call gives `dep_value_error`; the call is not computed.
- A reference refers to the counter of its kind, so in arithmetic calls to arithmetic calls.
  Dependencies between arithmetic and `RAG` are excluded for now.
- The internal `id` (§4, per tool: `mul-1`, `mul-2`, `add-1`) and the number (per kind) are separate
  counts. A result element of `ADD` and `MUL` shows the written `id` of the call (12.5), not the
  internal one.
- Examples:
  - `(10*12)+(7*9)`: `<MUL x1="10" x2="12"/>` has number 1, `<MUL x1="7" x2="9"/>` number 2,
    `<ADD x1="<DEP:1>" x2="<DEP:2>"/>` number 3 (with the ids 1, 2, 3 it refers to `DEP:1` and `DEP:2`).
  - `((10*12)+(7*9))*3`: as above, the ADD has id 3, outside `<MUL x1="<DEP:3>" x2="3"/>` (number 4).
  - Across rounds: if round 1 computes only `10*12` (number 1), a `<MUL x1="7" x2="9"/>` in round 2 is
    number 2.
  - Repetition: if `<ADD x1="1" x2="2"/>` is in round 1 (number 1) and the model writes it again in
    round 2, the repetition is number 2 (cache hit with `add-1`, the tool service is not asked again).

### 12.4 Execution as a dependency graph

- The calls of a block form a directed graph: call j depends on call i if j references the `id` of i and
  i is only executed in this block. References to calls of earlier rounds and to cache hits are known
  values, not edges.
- The proxy executes the graph in topological order. Calls without an open input start immediately and
  simultaneously (`INSTANTRAG_PARALLEL=1`). A dependent call starts as soon as all its inputs have a
  value. The proxy inserts the values (content of the result element, number format §3) and sends the
  call to the tool service itself; the service receives only numbers (§8). With `INSTANTRAG_PARALLEL=0`
  the calls run one after the other in text order; because of "inner operations first", the inputs are
  then always available already.
- A reference to an `id` that no earlier call carries yet, its own included, gives `dep_value_error` with
  the text `DEP:id is not the id of an earlier call` (D3). Cycles are therefore impossible (D4 is
  obsolete).
- Identity (D2, clarifies §11.3 and §11.13 Q4): a call is identical to an earlier one if name and
  arguments are equal after insertion, for numbers by numeric value (Q18). An identical call does not run
  again; its element carries ID and value of the earlier one. If the value of a reference is known at
  planning time, the proxy decides at planning time (existing or new ID, §11.3). If a call depends on a
  call that only runs in the same block, it gets a new ID at planning time. If after insertion it equals
  a call with a result, it does not run, its element carries that call's ID and value, and the intended
  ID stays free (consequence, 12.9).
- The whole graph is one round (§11.1 no. 3). The follow-up request goes out only when all calls of the
  block have an element.
- Example `(10*12)+(7*9)`: stream 1 writes the three calls into one block. The two MUL run
  simultaneously, then the ADD with 120 and 63. Request 2 continues with all three results (§11.6), and
  the model answers: two model requests.
- Limits (D8): in mode `v2.2` at most 8 new calls per block are allowed, in mode `v2.1` still 4. As in
  §11.13 Q16 every element except cache hits counts; a call whose identity is only known after insertion
  counts as new. The round limit (§11.8) remains.
- Time limit (D14): unchanged 5 s per call, of which 1 s for establishing the connection (§11.13 Q15); a
  chain of depth k can take up to k × 5 s.
- Window and block end (D6): unchanged (§11.2, Q6, Q7). A dependent call after the block end goes into
  the next round and then finds its inputs in RESULTS. `INSTANTRAG_BLOCK_WINDOW=0` remains the serial
  comparison condition (one round per call).
- Measurements (§11.11): `wall_ms` reaches as before from the start of the first to the end of the last
  executed call and thus covers the whole graph.

### 12.5 Result elements

- There is no attribute `dep`. An element of `ADD` and `MUL` carries as `id` the `id` its call wrote
  (D15); if the call has none, its number (12.3): `<MUL id="1">120</MUL>`, error
  `<ADD id="3" error="dep_value_error">…</ADD>`. A `RAG` element carries the `id` its call wrote (12.10);
  without `id` it keeps its internal `id`: `<RAG id="rag-1" source="…">…</RAG>`. A reference `<DEP:id>`
  names the `id` of the call (12.3), not the internal `id`; if the model writes a deviating `id`, it
  appears unchanged in the element.
- Exactly one element per number (D1): a repetition appears in the line with the `id` of its own call and
  with the value of the first call. "every ID at most once" (§11.5) applies in V2.2 as "every number
  exactly once" (consequence, 12.9).
- Continuation: the RESULTS line of the round contains the elements of the calls of the block in text
  order. Restart: the result message contains all elements of the request in the order in which their
  numbers were assigned (text order across all rounds).
- Example `(10*12)+(7*9)`:
  `<RESULTS><MUL id="1">120</MUL> <MUL id="2">63</MUL> <ADD id="3">183</ADD></RESULTS>`.

### 12.6 Error propagation

- If an input has no value because its element is an error element (any code, `dep_value_error` too),
  the dependent call is not executed and not sent to the tool service. Its element gets
  `error="dep_value_error"`. This applies across chains and for inputs from earlier rounds.
- The text names the cause (D9): the reference whose call failed first in the chain, with its code, for
  example `DEP:1 failed (invalid_arguments)`. Several causes are separated by `; ` in the order of their
  numbers.
- New error codes, in addition to §5 and §11.9:

  | Code | Meaning |
  |---|---|
  | `dep_value_error` | an input of the call has no value, or a reference points to no earlier call |
  | `dep_syntax` | the call contains the old form `<DEP>` |

- The model may write the call again, corrected; the new call gets a new number. The round limit (§11.8)
  applies unchanged.
- Error elements are not cached (§11.13 Q3) and count towards the limit per block (12.4).

### 12.7 Trace and playground

- Trace: per block with references the proxy writes an event `instantrag_dependencies` with `round` and
  `calls` after execution. Every entry in `calls` belongs to a call with references and has `id`, `dep`,
  `references` (the written references, for example `["DEP:1", "DEP:2"]`), `values` (the inserted values,
  for example `{"DEP:1": "120", "DEP:2": "63"}`; empty if none was available) and `status` (`resolved` or
  the error code). `tool_request.arguments` shows the arguments after insertion, as before. The event is
  part of the fixed interface (§11.11).
- `instantrag_settings` names the effective switch in the field `dep` (12.8).
- Playground: a card of its own for dependencies with the badge "InstantDEP", next to "InstantRAG" and
  "InstantRESULT". It shows per call the references of the block and their resolved values.

### 12.8 Switch, relation to V2.1 and V1, prompts

- Switch (D11, adds to §11.10):

  | Variable | Values (default first) | Effect |
  |---|---|---|
  | `INSTANTRAG_DEP` | `v2.2`, `v2.1` | DEP rule: references `<DEP:id>` as in §12 or `<DEP>` as in §11.7 |

  Overridable per request with the key `dep` in the object `instantrag` of the field `de2generator`
  (§11.10), values `v2.1` and `v2.2`; other values are ignored.
- With `v2.1`, V2.1 applies exactly as before (no longer the default since 2026-12-22): `<DEP:id>` is not
  an attribute value according to §2, so the tag is not a call; the elements have the internal ids
  `mul-1` and so on; the limit per block is 4. That keeps earlier runs (such as the S6 pilot of
  2026-12-14) reproducible.
- With `v2.2`, §12 replaces in proxy mode §11.7 (`<DEP>` in V2), §11.13 Q4 (identity after inserting
  `<DEP>`) and example H (§11.12); the ambiguous `<DEP>` of §11.13 Q16 becomes `dep_syntax`. Unchanged
  are block and block end, prefix, round limit and all other clarifications of §11.13.
- V1 (sections 1–10, client mode) stays with `<DEP>` (D12).
- These prompts mention `<DEP>` and have not been changed; with `v2.2` their `<DEP>` leads to
  `dep_syntax`: `prompts/system_v1.xml`, `prompts/system_v1_neutral.xml` (P1),
  `prompts/system_v2_multi.xml` (V2). The static check `prompts/check_prompt.py` knows `<DEP>` (V1) and,
  with `--v22` or a file name containing `v2_2`, the form of V2.2 (D15, D16, `<DEP:id>`).

### 12.9 Decisions (2026-12-21)

| No. | Question | Decision | Where |
|---|---|---|---|
| D1 | Number of a repetition | B: the next number; the model counts everything it writes | 12.3, 12.5 |
| D2 | Identity of calls with references | B: after insertion, by numeric value | 12.4 |
| D3 | Reference to a number not yet assigned | A: error; strictly "inner operations first" | 12.3, 12.4 |
| D4 | Cycles and self-reference | obsolete: because of D3 cycles are impossible | 12.4 |
| D5 | References in `RAG` | A: not allowed for now, `invalid_arguments` | 12.2 |
| D6 | Window and block end | A: unchanged; window 0 stays serial | 12.4 |
| D7 | Numbers for calls with error, `SUB`/`DIV` | A: every call; `SUB`/`DIV` count as arithmetic calls | 12.3 |
| D8 | Limit of new calls per block | B: 8 in mode `v2.2`, 4 in mode `v2.1` | 12.4 |
| D9 | Error text in chains | B: names the cause | 12.6 |
| D10 | Code for a single `<DEP>` | B: `dep_syntax` | 12.2, 12.6 |
| D11 | Transition | B: switch `INSTANTRAG_DEP` with `v2.1` and `v2.2`, overridable per request; `v2.1` exactly as before | 12.8 |
| D12 | Client mode V1 | A: stays with `<DEP>` | 12.8 |
| D13 | Invalid reference forms | A: call attempt with `invalid_arguments` | 12.2 |
| D14 | Time limit for chains | A: 5 s per call, no overall limit | 12.4 |
| D15 | Call id | `ADD`/`MUL` carry their number as `id`; the result takes it over; no attribute `dep` | 12.2, 12.5 |
| D16 | Reference by id | `<DEP:id>` instead of `<DEP-n>`: the reference names the written `id` of an earlier call, not its position; `<DEP-n>` gives `dep_syntax`; a reference that cannot be resolved stays `dep_value_error` | 12.2, 12.3 |

Consequences that the concept does not name explicitly; they were fixed with the implementation:

1. Error code for D3: `dep_value_error` with `DEP:id is not the id of an earlier call`, because the
   reference cannot deliver a value.
2. One element per number (from D1): a repetition appears with the `id` of its own call, but with the
   value of the first call.
3. ID for identity after insertion (from D2): a call whose identity is only known during execution gets a
   new ID at planning time. If it then turns out to be a cache hit, its element carries the existing ID
   and the intended one stays free. That keeps the IDs in text order independently of the tools' runtime.
4. Default of the switch (from D11): `v2.2` since 2026-12-22 (12.8). Until 2026-12-21 it was `v2.1`,
   because the prompts taught `<DEP>` then.
5. Order of the checks per call in mode `v2.2`: `round_limit`, `too_many_calls`, `invalid_tag`,
   `unknown_tool`, `dep_syntax`, `invalid_arguments` (reference in `RAG`, invalid reference form),
   `dep_value_error` (reference without an earlier call, input without a value); after that the check by
   the tool service (§8).

### 12.10 RAG via the Thalabus query API (2026-12-22)

- Writing: in mode `v2.2` every `RAG` call carries an `id` as its first attribute, for example
  `<RAG id="rag-1" query="…"/>`. Allowed are letters, digits, `_` and `-` (at most 64 characters). The
  `id` is not an argument; it appears unchanged in the result (`<RAG id="rag-1" source="…">…</RAG>`, also
  for a repetition with the same question, which is not executed again) and is the name of the dataset at
  Thalabus. In mode `v2.1`, `id` together with arguments remains `invalid_tag`; `v2.2` has been the
  default since 2026-12-22 (`INSTANTRAG_DEP=v2.1` or `dep` per request switches back).
- Path: a call with only `id` and `query` goes to Thalabus (`src/instantrag/thalabus_query_client.py`),
  independently of `INSTANTRAG_BACKEND`. A call with `domain` or book attributes takes the tool service or
  the mock as before.
- Flow as in `client/ThalabusQueryApiExample.py`: `POST /v1/query/execute` (`async`, `overwrite`),
  `GET /v1/query/jobs/{handle}` until the job is done, `GET /v1/dataset/{handle}/contents`.
- Result: per fragment its complete id (`content_url`) as `source` and its untruncated text; duplicate
  ids are dropped. `INSTANTRAG_RAG_SECTIONS` (default 2) and `INSTANTRAG_RAG_DEDUP` (§11.10) control which
  fragments go to the model. Status `empty` gives `no_results`; missing configuration, connection errors,
  HTTP errors, a failed job and the timeout give `tool_unavailable`.
- Configuration only via the environment or the `.env` in the repository root (never in versioned files,
  trace or log; the loader `src/utils/envfile.py` sets only variables the environment does not have;
  `DE2_DOTENV=0` switches it off): `THALABUS_ENDPOINT` and `THALABUS_TOKEN` (required), `THALABUS_USER`,
  `THALABUS_RERANK` (1), `THALABUS_TIMEOUT` (120 s), `THALABUS_POLL` (1 s), `THALABUS_SSL_CERT_IGNORE` (0).
- Project: if `THALABUS_PROJECT` is set, the value goes along as `project_id` with every query (to other
  instances too) and takes precedence over the project of the session. Without the variable `project_id`
  is not sent; Thalabus then applies the project of the session from `session_guid`.
- Several instances: `THALABUS_ENDPOINT` is a comma-separated list of the allowed addresses; the first
  entry is the default. `THALABUS_TOKEN` and `THALABUS_USER` apply only to that entry.
- Fields in the `de2generator` block of the chat request (all optional): `thalabus_endpoint` (must be in
  the list: same scheme, host, port and path), `thalabus_token` (takes precedence over `THALABUS_TOKEN`),
  `session_guid` and `goal_id` (go unchanged into the body of `POST /v1/query/execute`). An address that
  is not allowed, an unusable value or another entry without its own token gives `tool_unavailable`;
  nothing is sent.
- Trace: `tool_request` and `tool_response` with `backend="thalabus"`; `arguments` names question and
  dataset, `rerank` the re-ranking sent and `passed_sections` the passed fragments (§11.11).
- Open: the dataset name is the `id` of the call. Two simultaneous requests with the same `id` overwrite
  each other (`overwrite`).
