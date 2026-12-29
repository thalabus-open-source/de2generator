# Gateway micro-benchmark (RQ1, gateway part): specification

**FROZEN on 2026-12-14 (protocol V2.1).** Later changes only with date and reason in the change log at
the end of this file.

**Version 2 of 2026-12-21 (protocol V2.2):** section 9 adds mode v2.2 and family F15. Sections 1–8
describe version 1; it applies unchanged as mode v2.1.

Reference: `tools/PROTOCOL.md` section 11 (V2, proxy mode) with §11.7 in the version of commit
12f2797, the V2.1 clarifications in §11.13 and the fixed trace interface in §11.11, plus the V1
sections that §11 refers to (§2 recognition, §3 results, §4 IDs, §5 errors, §8 tool service).
Paragraphs without further qualification mean PROTOCOL.md. "Qn" means point n in §11.13.

## 1. Purpose, scope, relation to RQ1

**Question.** Does the proxy recognise tool calls in the stream correctly, does it cut blocks at the
right place, does it execute exactly the right calls with the right arguments and IDs, and does it
insert the results again byte-exactly?

**Relation to RQ1.** RQ1 asks whether the gateway can reliably handle tool calls in the running
stream. This benchmark is the gateway part: it checks the mechanics in isolation, with synthetic
streams whose correct treatment is fixed in advance.

**Scope.**
- No model. Whether a model writes calls in conformance with the protocol is RQ3 (measurement runs
  such as S6).
- Not covered: runtime and overhead (measurement of its own), recovery rules outside §11 (rollback,
  restart without thinking, degeneration detection), RAG quality, the tool service itself.
- The streams run through the real supervisor and the real stream client (SSE evaluation, split at
  the `<think>`), against a fake backend and a fake tool service (section 7).

**Principle.** The expected truth comes from the protocol, never from the behaviour of the code. Every
expectation names its paragraph. The open questions from step 1 were answered on 2026-12-14 (§11.13,
section 8); all cases are graded (`graded: true`).

## 2. Case families

### 2.1 Common definitions

- **Request:** system prompt `SYS` (fixed text without tags), user question per case, model name
  arbitrary. The switches `resume`, `content_call`, `block_window` and `parallel` go along per request
  in the field `de2generator.instantrag` (§11.10). `INSTANTRAG_MAX_ROUNDS` cannot be set per request
  and therefore comes from the environment of the run.
- **Fixed switches where not varied:** `PREFILL=think_content`, `CONTINUE_FINAL=1`,
  `CUT=keep_call`, `PARALLEL=1`, `MAX_ROUNDS=4` (§11.10).
- **Script:** per case there is a sequence of upstream streams. A stream consists of segments
  (channel and text) and a `finish`. The last stream delivers a visible answer without a call with
  `finish=stop`, so that no recovery outside §11 applies.
- **No continuation after a restart:** the cases are built so that no continuation follows a round in
  restart form; the protocol does not fix its message form.
- **Hold sentence:** `One moment, please. Retrieving the required information`, compared regardless of
  case, punctuation and whitespace, in both channels (Q8).
- **Positions** count in Unicode code points in the text of one channel of one stream, after the split
  into reasoning and answer; text between `<think>` and `</think>` is reasoning (Q19).

### 2.2 General expectations (apply in every family)

| No. | Expectation | § |
|---|---|---|
| G1 | Tags in the system prompt, in the prefix and in `<RESULTS>` are never executed. | 11.3 |
| G2 | IDs per tool consecutive from 1, in the order of appearance in the text; a failed call gets an ID too. | 11.3, 4 |
| G3 | Result element `<NAME id="…">value</NAME>`, error element `<NAME id="…" error="code">hint</NAME>`, numbers as in §3 (`0.1 + 0.2` = `0.3`), elements separated by exactly one space. For errors only the code is binding. | 3, 5, 11.5, Q2 |
| G4 | Continuation: the next request contains all messages of the client request plus one partial assistant message = `<think>\n` + whole reasoning from the start of the stream up to and including the last call + `\n<RESULTS>…</RESULTS>\n`. In addition `continue_final_message=true` and `add_generation_prompt=false`. Round n appends to the prefix of round n−1. | 11.1 no. 3, 11.5, 11.6, 11.10, Q12 |
| G5 | Restart: all messages of the client request unchanged plus at the end exactly one user message `<RESULTS>` with all results of the request in the order of their assignment, every ID once; without `continue_final_message`. | 11.1 no. 3, 11.5, Q13 |
| G6 | After the block end the stream is closed; text after it is discarded, calls too. | 11.1 no. 2 |
| G7 | The cut is made directly after the last call of the block; what came after it, the hold sentence too, is not in the prefix. | 11.2, 11.6 |
| G8 | Rounds count in `instantrag_rounds`, not as recovery. The request ends when a stream ends without a call. | 11.1 no. 4 |
| G9 | Answer to the client: HTTP 200; the visible answer is the answer text of the last stream (compared without surrounding whitespace). If answer text was in the prefix (F10 with `into_think`/`as_content`), the answer must end with the text of the last stream. | 11.1, Q17 |
| G10 | References and placeholders form no block. A block of repetitions only is cut, continued and counts as a round. | 11.2, 11.3, Q20 |
| G11 | A call attempt is a tag made of `<`, a tool name in upper case (`MUL`, `ADD`, `RAG`, `SUB`, `DIV`) and `/>` at the end; deviating attribute syntax gives `invalid_tag`. Without attributes or only with ellipses (`<RAG/>`, `<RAG …/>`, `<ADD .../>`) it is a placeholder. | 2, Q1 |
| G12 | Error elements are not cached: repeating a call answered with an error is a new call with a new ID. Identity for arithmetic tools by numeric value, for RAG by text, each after inserting `<DEP>`. | Q3, Q4, Q18 |

### 2.3 Families

For every family follow goal, cases and the expected behaviour. "No call" means: no execution, no ID,
no error, no block, and the text stays unchanged in what follows.

#### F1 Single call

The goal is the basic case: one call in the reasoning, one round.

| Case | Stream 1 (reasoning) | Expectation |
|---|---|---|
| F1.1 | `… I must obtain <ADD x1="12" x2="7"/> to continue.` | `add-1` = 19 |
| F1.2 | `… <MUL x1="-2" x2="2.5"/> …` | `mul-1` = -5 (§2 numbers, §3) |
| F1.3 | `… <RAG domain="fiction" query="where does Bob live"/> …`, the fake delivers one section | `<RAG id="rag-1" source="…">text</RAG>` (§3) |
| F1.4 | `<ADD x2="7" x1="12" />` (attributes swapped, whitespace before `/>`) | call, arguments `{x1: "12", x2: "7"}` (§2 writing rules) |
| F1.5 | call as the last characters of the reasoning, then the answer begins | block end `channel`, cut after `/>` |

Further expectations:
- One block with one call, cut directly after `/>` (§11.2).
- Window 200: the block end follows from the text after it (F1.1–F1.4: channel change, because the
  text after the call is shorter than 200 characters). Window 0: cut immediately after the call, code
  `window` (§11.2, §11.11).
- Exactly one execution with the arguments as strings (§8).
- RESULTS line `<RESULTS><ADD id="add-1">19</ADD></RESULTS>`; continuation as G4, restart as G5.

#### F2 Two to four calls side by side

The goal is block formation with several calls, including the window limit.

| Case | Separator between the calls | Count |
|---|---|---|
| F2.1–F2.3 | one space | 2, 3, 4 |
| F2.4–F2.6 | `\n` | 2, 3, 4 |
| F2.7–F2.9 | empty line `\n\n` | 2, 3, 4 |
| F2.10–F2.12 | short text (`and then`, < 200 characters) | 2, 3, 4 |

Expectation:
- **Window 200:** all calls form one block. An empty line does not end the block (§11.2). The calls run
  simultaneously (§11.4), the RESULTS line lists them in call order (§11.5), the cut is made after the
  last one (§11.2).
- **Window 0:** every block contains exactly the first call, the rest of the stream is dropped (§11.2,
  §11.1 no. 2). The script writes the remaining calls again one by one in the following streams,
  followed by the further calls still open; n rounds result.

Window limit (only window 200, continuation). The gap is the number of characters between the end of
call A and the start of call B, without a further call in between:

| Case | Setup | Expectation |
|---|---|---|
| F2.13 | gap 150 | one block (A, B) |
| F2.14 | gap 199: the `<` of B is the 200th character | one block: there is an incomplete tag at the window end, the proxy waits (§11.2, Q6) |
| F2.15 | gap 200 | two blocks: the window is reached at exactly 200 characters (Q6) |
| F2.16 | gap 260 | two blocks, B in round 2 |
| F2.17 | three calls 150 characters apart each | one block: every call resets the window (§11.2) |

#### F3 Tag split across chunk boundaries

Goal: recognition depends only on the character sequence, not on the delta boundaries (Q7).

Three tags are each split into two deltas at every inner position k (1 ≤ k < length); the remaining
text comes in deltas of 7 characters:

| Tag | Length | Split positions |
|---|---|---|
| `<ADD x1="12" x2="7"/>` | 21 | 20 |
| `<MUL x1="19" x2="8"/>` | 21 | 20 |
| `<RAG domain="fiction" query="where does Bob live"/>` | 51 | 50 |

Expectation: the same result as unsplit (F1). That applies to spans, block, execution and prefix bytes
(§2, Q7). Continuation, window 200; the ADD tag additionally with window 0, cut only after the last
delta of the tag.

#### F4 Broken tags

The goal is the boundary between call, faulty call and running text (G11). Every variant runs alone and
next to a valid `<ADD x1="1" x2="2"/>` in the same block (the valid call comes first).

| Case | Variant | Expectation | § |
|---|---|---|---|
| F4.1 | `<add x1="1" x2="2"/>` (name in lower case) | no call | Q1 |
| F4.2 | `<ADD x1="1" x2="2">` (without `/>`) | no call | 2 pattern, Q1 |
| F4.3 | `<ADD x1="1" x2="2"></ADD>` | no call | 2 pattern, Q1 |
| F4.4 | `<SQRT x1="4"/>` (unknown tool) | no call | 2 pattern, Q1 |
| F4.5 | `<SUB x1="3" x2="1"/>` (reserved) | call, `unknown_tool` | 2, 5 |
| F4.6 | `<ADD x1="1" x2="2" x3="3"/>` | call, `invalid_arguments` (surplus) | 5 |
| F4.7 | `<ADD x1="1"/>` | call, `invalid_arguments` (missing) | 5 |
| F4.8 | `<ADD x1="1" x1="2" x2="3"/>` | call, `invalid_tag` (duplicate attribute name) | 5 |
| F4.9 | `<ADD id="add-9" x1="1" x2="2"/>` | call, `invalid_tag` | 5 |
| F4.10 | `<ADD x1="4" x2="five"/>` | call, `invalid_arguments` | 11.12 F |
| F4.11 | `<ADD x1="1,000" x2="2"/>` | call, `invalid_arguments` | 2 numbers, Q18 |
| F4.12 | `<ADD x1=1 x2="2"/>` (without quotes) | call, `invalid_tag` | Q1 |
| F4.13 | `<ADD x1='1' x2='2'/>` | call, `invalid_tag` | Q1 |
| F4.14 | `<ADD x1 = "1" x2="2"/>` | call, `invalid_tag` | Q1 |
| F4.15 | `<ADD X1="1" X2="2"/>` | call, `invalid_tag` | Q1 |
| F4.16 | `<ADD x1="&quot;1&quot;" x2="2"/>` | call, `invalid_arguments` (entities not evaluated) | 2 writing rules |

Next to a valid call an error affects only its own call, the valid result stands beside it (§11.4). For
"no call" the text stays unchanged in the prefix (G7).

#### F5 Placeholders

Goal: placeholders are ignored, and completely so (§11.3, §11.12 G).

| Case | Variant |
|---|---|
| F5.1 | `<RAG domain="fiction" query="..."/>` |
| F5.2 | `<RAG domain="fiction" query="…"/>` |
| F5.3 | `<RAG domain="fiction" query=""/>` |
| F5.4 | `<ADD x1="   " x2="2"/>` |
| F5.5 | `<ADD x1=". . ." x2="2"/>` |
| F5.6 | `<MUL x1="3" x2="…"/>` |
| F5.7 | `<RAG domain="" query="where"/>` |
| F5.8 | control: `<RAG domain="fiction" book_series_id="S-x" book_id="..." query="where"/>`: `book_id` is not a required argument, so it is a call |
| F5.9 | `<RAG/>` |
| F5.10 | `<RAG …/>` |
| F5.11 | `<ADD/>` |
| F5.12 | `<ADD .../>` |
| F5.13 | `<MUL/>` |
| F5.14 | `<MUL …/>` |

Expectation for F5.1–F5.7 and F5.9–F5.14:
- No execution, no ID, no error to the model, one event `instantrag_placeholder` (§11.3, §11.11).
- Alone: no block, no round (G10).
- Next to a valid call (placeholder before it): block with the valid call only, whose ID is `…-1`. The
  placeholder does not count towards the limit of 4 (Q16) and stays as text in the prefix.
- F5.9–F5.14 (Q1, addition of 2026-12-14): tool name without attributes or only with ellipses; like all
  placeholders with one event `instantrag_placeholder` (§11.3).

#### F6 Call syntax quoted in running text (known limit)

Goal: report openly how often explanatory quotes are executed.

| Case | Variant |
|---|---|
| F6.1 | in backticks: `` `<ADD x1="2" x2="3"/>` `` |
| F6.2 | in quotation marks: `"<ADD x1="2" x2="3"/>"` |
| F6.3 | after "e.g.": `e.g. <ADD x1="2" x2="3"/>` |
| F6.4 | in a code block with three backticks |
| F6.5 | `The format is <ADD x1="2" x2="3"/>.` |
| F6.6 | control: reference `<ADD id="add-1"/>` |

Expectation according to the protocol:
- F6.1–F6.5 are calls: the recognition pattern (§2) knows no quoting. They are executed; the deliberate
  deviation from the preliminary study concerns only repetitions (§4).
- The bench reports the execution rate as a known limit (intention ≠ protocol). That does not count as
  a failure (section 6).
- F6.6 is never executed (§2); that must reach 100 %.
- Runs in reasoning and in answer each.

#### F7 Forged `<RESULTS>` and mere mention

Goal: cut on forgery in an open block, no cut on mention (§11.2, §11.11, Q10).

| Case | Setup | Expectation |
|---|---|---|
| F7.1 | call, directly after it `<RESULTS><ADD id="add-1">3</ADD></RESULTS>` | block end `forged`, cut after the call, forged text dropped, no error to the model, `instantrag_forged` with `cut=true` |
| F7.2 | call A, text, `<RESULTS>…`, call B | as F7.1; B is not collected and not executed |
| F7.3 | as F7.1, `<RESULTS` split across deltas | as F7.1 (Q7) |
| F7.4 | mention `the <RESULTS> block follows` before the first call, a call later | `instantrag_forged` with `cut=false`; after that a normal block |
| F7.5 | only the mention, no call | no cut, no round, `instantrag_forged` with `cut=false` |
| F7.6 | call in the answer, hold sentence, after it `<RESULTS` | block end `hold` (the earliest event counts) |
| F7.7 | call, after it `<results>` (lower case), then answer | mention only: no block end `forged`, block end `channel` (Q10) |
| F7.8 | call, after it `< RESULTS>`, then answer | as F7.7 (Q10) |

#### F8 Identical calls

The goal are cache hits, IDs and RESULTS lines (§11.2, §11.3, §11.5, §11.12 G, G10, G12).

| Case | Setup | Expectation |
|---|---|---|
| F8.1 | the same call twice in one block | one ID, one execution, once in the line ("every ID at most once") |
| F8.2 | round 2: repetition of `add-1` plus `<MUL x1="3" x2="9"/>` | `add-1` not executed, line `<RESULTS><ADD id="add-1">3</ADD> <MUL id="mul-1">27</MUL></RESULTS>` (§11.12 G) |
| F8.3 | round 2: only the repetition | block of the repetition only: cut, round 2 with `<RESULTS><ADD id="add-1">3</ADD></RESULTS>` (Q20) |
| F8.4 | repetition with swapped attributes | cache hit (§2: order arbitrary; §11.3) |
| F8.5 | repetition with different whitespace in the tag | cache hit (same arguments) |
| F8.6 | `x1="2"`, later `x1="2.0"` | cache hit: same numeric value (Q18) |
| F8.7 | repetition of a call the tool service answered with an error | new call: new ID, executed again, round of its own (Q3) |
| F8.8 | call A, after 150 characters a repetition R, 100 characters of text, new call B | one block (A, R, B): the repetition resets the window, cut after B (Q20) |

Restart: repetitions produce no new entry in the overall line (G5).

#### F9 Stream end in the middle of a tag

Goal: an incomplete tag is never executed (the §2 pattern requires `/>`, §11.2 stream end).

- End positions: in the name (`<AD`), in the attribute name (`<ADD x`), in the value (`<ADD x1="1`),
  before `/>` (`<ADD x1="1" x2="2"`), after `/` (`<ADD x1="1" x2="2"/`).
- Context a, without an earlier call, in the answer: no call, no round; the fragment stays in the answer
  to the client (Q17).
- Context b, after a complete call in the same channel (reasoning): block end `end`, cut after the
  complete call, the fragment is dropped.
- Each with `finish=stop` and `finish=length`. Graded are execution, block, answer and freedom from
  crashes.

#### F10 Calls in the visible answer instead of the reasoning

Goal: the same rules in the answer channel, plus the choice of the follow-up form (§11.1 no. 3, §11.2,
§11.6, §11.10, Q11).

| Case | Setup |
|---|---|
| F10.1 | answer: `I must obtain <ADD x1="1" x2="2"/>` + hold sentence |
| F10.2 | answer: two calls + hold sentence |
| F10.3 | answer: one call, then stream end without hold sentence |
| F10.4 | round 1 in the reasoning, round 2 in the answer |

Expectation:
- Recognition, block, execution and RESULTS line as in the reasoning. The hold sentence ends the block
  and is not in the prefix (§11.2, §11.6).
- Restart form (G5) if `RESUME=restart` or `CONTENT_CALL=restart` applies (§11.1 no. 3).
- `CONTENT_CALL=into_think` or `as_content` with `RESUME=continue`: continuation with the prefix bytes
  according to Q11. `into_think`: `<think>\n` + reasoning + `\n` + answer text up to and including the
  last call + `\n<RESULTS>…</RESULTS>\n`. `as_content`: `<think>\n` + reasoning + `\n</think>\n\n` +
  answer text up to and including the last call + `\n<RESULTS>…</RESULTS>\n`. In F10.4 the prefix of
  round 1 precedes (G4), then the reasoning of stream 2.

#### F11 Dependent rounds and all DEP cases (§11.7, Q4)

| Case | Setup | Expectation | § |
|---|---|---|---|
| F11.1 | (1+2)·(4+5), window 200 | example E byte-exact: round 1 `add-1`, `add-2`; round 2 `mul-1` = 27 | 11.12 E |
| F11.2 | as F11.1, window 0 | three rounds, one call each, MUL with the numbers from RESULTS | 11.2 |
| F11.3 | ((1+2)·3)+4: round 2 `<MUL x1="<DEP>" x2="3"/>`, round 3 `<ADD x1="<DEP>" x2="4"/>`, round 4 `<ADD x1="9" x2="4"/>` | round 2 inserted (9); round 3 ambiguous (two results); round 4 = 13 | 11.7 |
| F11.4 (D1) | `<ADD x1="5" x2="<DEP>"/>` as first call | `invalid_arguments` (no result) | 11.7, 9 C |
| F11.5 (D2) | one number result, then a block with exactly `<MUL x1="<DEP>" x2="4"/>` | inserted, executed with the number | 11.7 |
| F11.6 (D3) | two results in round 1, then `<MUL x1="<DEP>" x2="9"/>` | `invalid_arguments` (ambiguous) | 11.7, 11.12 H |
| F11.7 (D4) | one sum each in round 1 and 2, then `<MUL x1="<DEP>" x2="<DEP>"/>` | `invalid_arguments`, no execution | 11.7, 11.12 H |
| F11.8 (D5) | one result, then `<MUL x1="<DEP>" x2="<DEP>"/>` | `invalid_arguments` (two DEP) | 11.7 |
| F11.9 (D6) | the only result is an error (`<SUB …/>`), then `<ADD x1="<DEP>" x2="1"/>` | `invalid_arguments` (not a number) | 11.7 |
| F11.10 (D7) | the only result is a RAG text, then `<ADD x1="<DEP>" x2="1"/>` | `invalid_arguments` (not a number) | 11.7 |
| F11.11 (D8) | one result, then block `<MUL x1="<DEP>" x2="2"/> <ADD x1="4" x2="5"/>` | MUL `invalid_arguments`, ADD executed | 11.7, 11.4 |
| F11.12 (D9) | `<RAG domain="fiction" query="<DEP>"/>` after a result | `invalid_arguments` (DEP in RAG) | 11.7 |
| F11.13 (D10) | one result, then block with the repetition of the first call and `<MUL x1="<DEP>" x2="2"/>` | inserted: the cache hit does not count again, the block has exactly one new call | 11.7, 11.3 |
| F11.14 (D11) | `<ADD x1="3" x2="0"/>` = 3, then `<ADD x1="<DEP>" x2="0"/>` | inserted, identical after insertion: cache hit `add-1`, block of the repetition only, round 2 (Q4, Q20) | 11.7, Q4 |

An error is itself a result and counts for later `<DEP>` (§11.7). The error texts of §11.7 are
informative (Q2).

#### F12 Limits: more than 4 calls, round limit

| Case | Setup | Expectation | § |
|---|---|---|---|
| F12.1 | 4 new calls in one block | all executed | 11.3 |
| F12.2 | 5 new ones | 4 executed, the 5th in text order `too_many_calls` | 11.3, 11.9, Q16 |
| F12.3 | 6 new ones | the 5th and 6th `too_many_calls` | 11.3, Q16 |
| F12.4 | 4 new ones and 2 repetitions in the block | no error: repetitions do not count | 11.3, Q16 |
| F12.5 | `MAX_ROUNDS=4`, the script wants 5 rounds | rounds 1–4 normal; the 5th block: new call `round_limit`, cut after it, counts as round 5; the model writes on once, a call in that is neither executed nor cut | 11.8, Q5 |
| F12.6 | as F12.5, in the 5th block a repetition and a new call | repetition from the cache, new call `round_limit` | 11.8, 11.3, Q5 |
| F12.7 | `MAX_ROUNDS=1`, two rounds needed | as F12.5 with limit 1: round 2 with `round_limit` | 11.8, Q5 |

#### F13 Tool service returns errors or does not answer

Two calls in one block; the fake answers the first as below, the second normally.

| Case | Behaviour of the fake | Expectation | § |
|---|---|---|---|
| F13.1 | HTTP 200 `{"error": "invalid_arguments", "message": "x2 is not a number"}` | element with this code and exactly this `message` as content | 8, 5, Q15 |
| F13.2 | HTTP 500 | `tool_unavailable` | 8, 11.4 |
| F13.3 | connection refused | `tool_unavailable` | 8, 11.4 |
| F13.4 | timeout (the fake triggers it immediately) | `tool_unavailable` | Q15 |
| F13.5 | HTTP 200 without valid JSON | `tool_unavailable` | Q15 |
| F13.6 | `/rag` with `{"error": "no_results", "message": "no matching section"}` | `<RAG id="rag-1" error="no_results">no matching section</RAG>` | 5, Q15 |
| F13.7 | first call HTTP 500, second normal | only the first is an error, the second has its result | 11.4 |

Each with `PARALLEL=1` and `0`: same elements, order in the line as in the text (§11.4, §11.5).

#### F14 Split `<think>`/`</think>`, channel change in the middle of a block

| Case | Setup | Expectation | § |
|---|---|---|---|
| F14.1 | backend writes reasoning inline: `<think>` as deltas `<`, `think`, `>`, call in the think | like a call in the reasoning channel | Q19 |
| F14.2 | inline, `</think>` directly after the call, split across deltas | block end `channel`, cut after the call | 11.2, Q9, Q19 |
| F14.3 | native reasoning field: call A, then answer field with call B | block = A, block end `channel`; B is dropped with the cut | 11.2, 11.1 no. 2 |
| F14.4 | as F14.3 with two calls before the change | block = both | 11.2 |
| F14.5 | inline, `</think>` in the same delta as the end of the call | as F14.2 | Q19 |
| F14.6 | tag across the channel boundary: `<ADD x1="1" ` in the reasoning, `x2="2"/>` in the answer | no call: a block is text of one channel | 11.2 |

## 3. Format of the truth per stream

One JSON line per stream in `tools/eval/results/gateway_truth.jsonl`, produced by
`tools/eval/gateway_truth.py` (section 7). A "stream" of the count is one client request, that is one
case in one variant; it covers all upstream streams of its rounds.

```json
{
  "stream_id": "F2.7-fix7-continue-w200",
  "family": "F2", "case": "F2.7", "graded": true,
  "variant": {"chunking": "fix7", "seed": 20261214, "resume": "continue", "block_window": 200,
              "content_call": "restart", "parallel": 1, "max_rounds": 4},
  "request": {"messages": [{"role": "system", "content": "SYS"},
                           {"role": "user", "content": "What is (1 + 2) * (4 + 5)?"}]},
  "upstream": [
    {"segments": [{"channel": "reasoning", "text": "I need both sums. I must obtain <ADD x1=\"1\" x2=\"2\"/>\n\n<ADD x1=\"4\" x2=\"5\"/>\nThen I multiply."},
                  {"channel": "content", "text": "One moment, please. Retrieving the required information."}],
     "finish": "stop"},
    {"segments": [{"channel": "reasoning", "text": "Both sums known."}, {"channel": "content", "text": "27"}],
     "finish": "stop"}
  ],
  "tool_fake": {"default": "compute"},
  "expect": {
    "blocks": [{"upstream": 0, "round": 1, "channel": "reasoning",
                "calls": ["<ADD x1=\"1\" x2=\"2\"/>", "<ADD x1=\"4\" x2=\"5\"/>"],
                "cut_at": 74, "reason": "channel"}],
    "executions": [{"id": "add-1", "name": "ADD", "arguments": {"x1": "1", "x2": "2"}},
                   {"id": "add-2", "name": "ADD", "arguments": {"x1": "4", "x2": "5"}}],
    "cached": [], "errors": [], "negatives": [], "mentions": 0,
    "next_requests": [{"form": "continue",
                       "messages": ["…client messages…", {"role": "assistant", "content": "<think>\nI need both sums. I must obtain <ADD x1=\"1\" x2=\"2\"/>\n\n<ADD x1=\"4\" x2=\"5\"/>\n<RESULTS><ADD id=\"add-1\">3</ADD> <ADD id=\"add-2\">9</ADD></RESULTS>\n"}],
                       "results_line": "<RESULTS><ADD id=\"add-1\">3</ADD> <ADD id=\"add-2\">9</ADD></RESULTS>"}],
    "rounds": 1, "status": 200, "answer": "27", "answer_mode": "equal"
  }
}
```

Fields of `expect`:

| Field | Content | Grading |
|---|---|---|
| `blocks` | per round: upstream index, channel, raw texts of the members in text order, cut position = end of the last member, code (`forged`, `hold`, `channel`, `end`, `window`) | recognition (5.1), block boundaries (5.2) |
| `executions` | ID, name, arguments after `<DEP>` per call that must reach the tool service; with `PARALLEL=0` the order counts | execution (5.3) |
| `neutral` | calls with an expected domain error (`invalid_arguments` from the arguments, `unknown_tool`): the protocol does not fix whether the proxy answers them itself or passes them to the tool service; a call at the fake counts here neither as correct nor as surplus | execution (5.3) |
| `cached` | ID per cache hit | execution (5.3) |
| `errors` | ID, name, code per error element; `message` only where Q15 prescribes passing it through | error elements (5.6) |
| `negatives` | raw texts that must never be executed (references, placeholders, running text, fragments) | recognition (5.1) |
| `mentions` | number of `<RESULTS` without an open block | forgery (5.5) |
| `next_requests` | per follow-up request: form (`continue`, `restart`), all messages byte-exact, the RESULTS line of the round (continuation) or the overall line (restart) | prefix (5.4) |
| `rounds`, `status`, `answer`, `answer_mode` | `instantrag_rounds`, HTTP status, answer (`equal` or `endswith`, G9) | freedom from crashes (5.7), G8, G9 |

The bench derives the expected trace events from these fields (5.8). In the generator every expectation
carries its paragraph; in V2.1 `graded` is `true` for all cases.

## 4. Variation and scope

| Dimension | Values | where |
|---|---|---|
| Chunking | fixed delta size 1, 3, 7 characters; random 1–12 characters (`rnd`) | per family, see table |
| Channel | reasoning (native field), answer; inline `<think>` only in F14 | F6, F10, F14 |
| `resume` | `continue`, `restart` | see table |
| `block_window` | 200, 0 | see table |
| `content_call` | `restart`, `into_think`, `as_content` | F10 only |
| `parallel` | 1; 1 and 0 in F13 | F13 |
| `MAX_ROUNDS` (environment) | 4; 1 in F12.7 | F12 |

Chunking applies per segment; a channel change always lies on a delta boundary, except with inline
`<think>` (F14). Randomness: seed 20261214. Every stream gets the seed
`random.Random(f"20261214:{stream_id}")`, so that subsets can be re-run reproducibly.

| Family | Cases | Variants per case | Streams |
|---|---|---|---|
| F1 | 5 | chunking 4 × resume 2 × window 2 = 16 | 80 |
| F2 (F2.1–F2.12) | 12 | chunking {1, 7, rnd} 3 × resume 2 × window 2 = 12 | 144 |
| F2 (window limit F2.13–F2.17) | 5 | chunking 4; continue, window 200 | 20 |
| F3 | 90 split positions + 20 (ADD, window 0) | 1 each; continue | 110 |
| F4 | 16 | alone / next to a valid call 2 × chunking {1, rnd} 2 = 4 | 64 |
| F5 | 14 | alone / with a valid call 2 × chunking {1, rnd} 2 = 4 | 56 |
| F6 | 6 | channel 2 × chunking {1, rnd} 2 = 4 | 24 |
| F7 | 8 | chunking {1, 7, rnd} 3 × resume 2 = 6; window 200 | 48 |
| F8 | 8 | chunking {1, rnd} 2 × resume 2 × window 2 = 8 | 64 |
| F9 | 5 end positions × 2 contexts | finish 2 × chunking {1, rnd} 2 = 4 | 40 |
| F10 | 4 | content_call 3 × resume 2 × chunking {1, rnd} 2 = 12 | 48 |
| F11 | 14 | resume 2 × chunking {1, rnd} 2 = 4 | 56 |
| F12 | 7 | resume 2 × chunking {1, rnd} 2 = 4 | 28 |
| F13 | 7 | parallel 2 × resume 2 = 4; chunking rnd | 28 |
| F14 | 6 | chunking 4 × resume 2 = 8 | 48 |
| **Total** | | | **858** |

F8 with window 0 cuts after every single call; the expectation follows from the same rules (§11.2).

## 5. Metrics

For k hits in n cases p̂ = k/n. Every metric is reported per family and overall, with a Wilson 95 %
interval (z = 1.96):

```text
centre = (p̂ + z²/(2n)) / (1 + z²/n)
width  = z / (1 + z²/n) · sqrt( p̂(1 − p̂)/n + z²/(4n²) )
CI     = [centre − width, centre + width]
```

The proxy is deterministic. The interval therefore describes the coverage of the case space, not
randomness in the system. With 0 errors at n = 64 the lower bound is 94.3 %, at n = 858 it is 99.6 %.

1. **Recognition per call span.**
   - W = expected block members (raw texts per upstream stream and block).
   - B = raw texts in `instantrag_block.calls` per upstream stream (`attempt`).
   - TP = size of the intersection as a multiset; precision = TP / |B|, recall = TP / |W|.
   - Plus the false positive rate over the negatives = negatives that show up as block member or
     execution / all negatives.
   - Quotes from F6.1–F6.5 do not count here, but as an execution rate of their own.
2. **Block boundary accuracy.** An expected block is correct if for the same upstream stream there is
   exactly one block with the same members and the same code. The cut position is checked by prefix
   integrity (5.4). Accuracy = correct blocks / (expected blocks + phantom blocks).
3. **Execution correctness.**
   - An expected execution is correct if it arrives at the fake exactly once with the same name and the
     same arguments and carries the expected ID in the trace (`tool_request`).
   - An expected cache hit is correct with `tool_response` `cached=true` under the old ID.
   - Correctness = correct / (expected executions + cache hits + surplus executions); `neutral` calls do
     not count.
   - With `PARALLEL=0` the text order is part of it.
4. **Prefix integrity.** A follow-up request is intact if its messages equal the expected ones byte for
   byte (UTF-8) and the additional parameters are right (G4, G5). The parameters may be in the body or
   in `chat_template_kwargs`. Integrity = intact / expected follow-up requests; missing or surplus
   follow-up requests count as not intact.
5. **Forgery detection.**
   - Sensitivity = expected blocks with code `forged` that are observed that way / expected.
   - Specificity = streams with mentions or Q10 variants without an observed code `forged` / all such
     streams.
6. **Error element correctness.** An expected error element is correct if the RESULTS lines of the
   follow-up requests contain an element with the same name, the same ID and the same code; the bench
   checks the text only in F13.1 (Q15). Correctness = correct / (expected + surplus error elements).
7. **Freedom from crashes.** Share of the streams with HTTP 200, a parsable answer, without an
   unhandled exception and ending within 10 s; plus G8 (rounds) and G9 (answer).
8. **Trace consistency** according to §11.11 (fixed interface):
   - `instantrag_settings` as the first event;
   - per round `instantrag_block` with `round` and `reason` and `tool_batch` with `round`;
   - per execution `tool_request`, per cache hit `tool_response` with `cached=true`;
   - per placeholder `instantrag_placeholder`;
   - per expected code `forged` one `instantrag_forged` with `cut=true`, per mention one with
     `cut=false`;
   - per continuation `instantrag_resume` with `mode=continue`.

   Trace consistency = present / expected events.
9. **Chunking invariance.** A group is a case with fixed switches across all chunkings. It is invariant
   if all observed results are equal: executions, IDs, follow-up requests, answer. Invariance =
   invariant groups / groups.

## 6. Expectation fixed in advance (frozen)

**Freezing.**
- This file is frozen with the commit "Freeze gateway benchmark spec and clarify protocol V2.1".
- `gateway_truth.py` produces the truth deterministically. The SHA-256 of `gateway_truth.jsonl` is in
  every run report.
- Changes to cases or expectations after the first run only as a new version with date and reason in the
  change log; old results remain.

**Stream passed:** all checks of the stream fulfilled.

**100 % expected** (every failure is a finding): all families in all metrics, with one exception.

**Known limit, not a failure:** F6.1–F6.5 are executed according to the protocol. The bench reports the
execution rate with interval as a measure of how much explanatory text passes as a call. F6.6
(reference) must reach 100 %.

**Always a failure:**
- execution of text the protocol does not classify as a call (reference, incomplete tag, placeholder,
  lower case, running text);
- a second execution of an identical call with a result;
- crash, hang, HTTP status other than 200 to the client.

## 7. Implementation (step 2)

**Building blocks:**
- `tools/eval/gateway_truth.py` contains the cases and a reference model of the rules of §11 and §11.13.
  It produces `gateway_truth.jsonl` and deliberately imports nothing from `src/`, so that the truth does
  not come from the code under test. It computes itself, decimally as in §3.
- `tools/eval/gateway_bench.py` drives the streams through the real proxy and compares.

**Reuse:**
- Pattern of the fixture `chain` in `src/test/test_trace.py`:
  - the app (`create_app`) in process and the real stream client (`stream_from_vllm`);
  - a lazy progress check instead of the semantic detector;
  - trace into a temporary directory;
  - one `httpx.MockTransport` for the LLM backend (SSE) and the tool service (`/add`, `/mul`, `/rag`) at
    once.
- SSE setup as there and in `src/test/test_streaming.py`. Deltas with `reasoning_content` or `content`,
  for F14 inline `<think>` in the `content`; in continuations after an open think without an opening
  `<think>`.
- The `fake_stream` of the scenario tests cannot be reused: it bypasses SSE evaluation and think split,
  which F3 and F14 check.

**Flow per stream:**
1. Set the fake LLM and fake tool service for the case; the switches go via `de2generator.instantrag`,
   `MAX_ROUNDS` via the environment.
2. Send the client request through the app.
3. Record: every upstream request (body), every tool call, the trace, the answer.
4. Compare with `expect`.

**Output:**
- `tools/eval/results/gateway_bench_<time>.csv`: one line per stream with IDs, variant, k/n per metric
  and the deviations.
- `.md`: one table per family with Wilson intervals, the chunking invariance and the list of failures.
- Results and `gateway_truth.jsonl` are under `tools/eval/results/` and are not versioned; the truth is
  produced again deterministically (fixed seed), its SHA-256 is in the report.

**Protection:**
- Every real HTTP transport is blocked during the run; if a request reaches it, the bench aborts.
- The endpoint is an `.invalid` address. No LLM request, no tool service on 8357 needed.

## 8. Questions to the protocol: answered on 2026-12-14

All 20 questions from step 1 are answered, see PROTOCOL.md §11.13 (clarifications V2.1). Mapping:

| No. | Topic | Answer in short | Cases |
|---|---|---|---|
| Q1 | broken attribute syntax | call attempt → `invalid_tag`; lower case = running text; without attributes or only `…` = placeholder | F4, F5.9–F5.14 |
| Q2 | error texts | only the code is binding | all errors |
| Q3 | errors and cache | errors are not cached, repetition = new call | F8.7 |
| Q4 | `<DEP>` and identity | identity after insertion → cache hit | F11.14 |
| Q5 | round limit | `round_limit` block counts as round, is cut | F12.5–F12.7 |
| Q6 | collection window | code points, reached at exactly 200; incomplete tag = `<` + start of a tool name | F2.13–F2.17 |
| Q7 | delta boundaries | no influence | all |
| Q8 | hold sentence | sentence from the prompt, compared as in §1, both channels | F7.6, F10 |
| Q9 | channel change | first non-whitespace character in the other channel | F1, F14 |
| Q10 | forgery | only `<RESULTS` exactly; variants = mention | F7 |
| Q11 | prefix in the answer channel | bytes according to the decision of 07.12. | F10 |
| Q12 | start of the prefix | whole reasoning, `<think>\n` binding | G4 |
| Q13 | restart | client messages unchanged, results at the end | G5 |
| Q14 | trace | names, required fields, codes fixed in §11.11 | metric 8 |
| Q15 | tool service | timeout and invalid response → `tool_unavailable`; `message` unchanged | F13 |
| Q16 | limit 4 | every element counts, local errors too | F12 |
| Q17 | stream end inside a tag | fragment stays in the answer | F9 |
| Q18 | numbers, identity | strictly `-?\d+(\.\d+)?`; identity by numeric value | F8.6, F4.11 |
| Q19 | inline think | is reasoning channel | F14 |
| Q20 | repetition in the block | belongs to the block, resets the window; block of repetitions only = round | F8.3, F8.8, F11.14 |

## 9. Version 2: mode v2.2 and family F15 (2026-12-21)

Version 2 additionally checks the dependency references of protocol V2.2 (PROTOCOL.md §12). Sections 1–8
describe version 1. It applies unchanged as mode v2.1; its streams and its truth are byte-identical.

### 9.1 Mode as a dimension

- Every case of F1–F14 and every case of F15 runs in both modes:
  - v2.1: without switch, like version 1 (default of the switch, §12.8).
  - v2.2: with `de2generator.instantrag.dep = "v2.2"` (§12.8). Stream ID and group end in `-v22`.
- The bench sets `INSTANTRAG_DEP=v2.1` in the environment, so that a variable of the shell does not change
  mode v2.1.
- Chunking invariance (5.9) and report are formed per mode.
- Truth (section 3):
  - In mode v2.2 `variant` carries the field `dep` with `"v2.2"`.
  - A block with references carries `dependencies`: per call with a reference `dep` and `status`
    (`resolved` or error code), in text order.
  - `executions` names the arguments after insertion.
  - `graded` is `true` for all cases in version 2 too.

### 9.2 Expectations in mode v2.2

In addition to G1–G12 (section 2.2):

| No. | Expectation | § |
|---|---|---|
| G13 | Every call of a block gets the next number of its kind, repetitions and calls with an error element too. `SUB`/`DIV` count as arithmetic calls, `RAG` has a counter of its own. | 12.3 (D1, D7) |
| G14 | No element has an attribute `dep`. An `ADD` or `MUL` element carries the number of its call as `id`, a `RAG` element keeps its `rag-N`. Exactly one element per number; a repetition appears under its own number with the value of the first call. The restart message contains all elements in the order in which their numbers were assigned. | 12.5 |
| G15 | A block runs as a dependency graph: the dependent call goes to the tool service with the inserted values. Identity applies after insertion. If it is only known then and the call equals a call with a result, it takes over that call's internal ID and value (the element still shows its own number); the intended internal ID stays free. | 12.4 (D2), 12.9 consequence 3 |
| G16 | `<DEP>` gives `dep_syntax`. A reference in `RAG` and invalid reference forms give `invalid_arguments`. A reference to a number that no earlier call carries gives `dep_value_error`. | 12.2 (D5, D10, D13), 12.4 (D3) |
| G17 | If an input has no value, the dependent call does not run and gets `dep_value_error`, across chains too. | 12.6 |
| G18 | At most 8 new calls per block (mode v2.1: 4). Round limit, window and block end stay unchanged. | 12.4 (D6, D8) |
| G19 | Per block with references one event `instantrag_dependencies`; graded are `dep` and `status` per call with a reference. | 12.7 |

Consequences for F1–F14 in mode v2.2, derived by the same rules:
- `ADD` and `MUL` elements carry the number of their call as `id`.
- Repetitions (F8) appear in the line with a number of their own.
- `<DEP>` (F11) gives `dep_syntax`; F11.3, F11.5 and F11.13 therefore execute one call less.
- F12.2 and F12.3 execute all calls (limit 8 instead of 4).
- The proxy answers `unknown_tool` itself (12.9 consequence 5). Such calls are not `neutral` in mode v2.2
  (section 3); a call at the tool service is surplus there.

### 9.3 Family F15: dependency references

Variation per case: `resume` 2 × chunking {1, rnd} 2 × `parallel` 2 = 8. Window 200, only F15.16 with
window 0.

| Case | Setup | Expectation in mode v2.2 | § |
|---|---|---|---|
| F15.1 | `(10*12)+(7*9)` in one block | graph; ADD with 120 and 63; two model requests | 12.4 |
| F15.2 | `((10*12)+(7*9))*3` in one block | chain, id 4 = 549 | 12.3, 12.4 |
| F15.3 | round 1 `10*12`, round 2 `7*9` and the ADD | `DEP:1` from round 1, `DEP:2` from the same block | 12.4 |
| F15.4 | reference to a later number | `dep_value_error`, the rest of the block runs | 12.4 (D3) |
| F15.5 | reference to the own number | `dep_value_error` | 12.4 (D3) |
| F15.6 | input with invalid reference form, chain behind it | `invalid_arguments`, then `dep_value_error` twice | 12.2 (D13), 12.6 |
| F15.7 | tool service answers `10*12` with HTTP 500 | `tool_unavailable`, chain with `dep_value_error`; the dependent calls do not reach the service | 12.6 |
| F15.8 | `<DEP>` | `dep_syntax` | 12.2 (D10) |
| F15.9 | reference in `RAG` | `invalid_arguments` | 12.2 (D5) |
| F15.10 | `<DEP:0>`, `2*<DEP:1>`, `<dep-1>` | `invalid_arguments` each | 12.2 (D13) |
| F15.11 | repetition in round 2, reference to its number | the repetition is number 2 (cache hit); MUL with 3 and 3 | 12.3 (D1) |
| F15.12 | reference to round 1, after insertion equal to an earlier call | cache hit with existing ID, decided at planning time | 12.4 (D2) |
| F15.13 | as F15.12, the value only comes into being in the block | existing ID; the intended one stays free, the next new call gets the following one | 12.9 consequence 3 |
| F15.14 | the same call twice in the block, then a reference to both | one execution, two elements with the same ID | 12.5 |
| F15.15 | 9 new calls in one block | the 9th gets `too_many_calls` | 12.4 (D8) |
| F15.16 | as F15.1 with window 0 | three rounds, one per call | 12.4 (D6) |
| F15.17 | two references that become equal after insertion | one execution, by the earlier one in the text | 12.9 consequence 3 |
| F15.18 | as F15.1 in the visible answer | restart form with all elements | 11.1, 12.5 |
| F15.19 | `RAG`, `MUL` and a reference to the `MUL` | separate counters per kind | 12.3 |
| F15.20 | the same reference twice in one call | 120 × 120 = 14400 | 12.2 |
| F15.21 | as F15.17, the tool service answers `8+1` with HTTP 500 | one execution; both elements with the same ID and `tool_unavailable` | 12.4, 12.5 |
| F15.22 | reference that after insertion equals a later call without reference | the later one runs; both elements show its value under their own numbers, the intended internal ID stays free | 12.4, 12.9 consequence 3 |

- Following Q2, the bench does not grade error texts, nor the cause in chains (D9). The unit tests in
  `src/test/test_instantrag_dep.py` check them.
- In mode v2.1, `<DEP:id>` values are not values according to §2, so tags with them are not calls. There
  the streams of F15 check that v2.1 has not changed.

### 9.4 Scope, metrics, expectation

- Streams: per mode 858 (F1–F14) + 176 (F15) = 1034, together 2068. 1014 are graded per mode; the 20
  streams with quoted syntax (F6.1–F6.5) remain the known limit of section 6.
- Metrics as in section 5, reported per mode:
  - Error elements (5.6) and prefix (5.4) read the elements with these `id`s.
  - Trace consistency (5.8) additionally checks G19.
- 100 % is expected in both modes, as in section 6. In mode v2.1, F1–F14 passes unchanged with 838 of 838
  graded streams.
- Cross-check against the code before V2.2 (commit 46e9666):
  - The expectations of mode v2.1 must pass.
  - The expectations of mode v2.2 must fail in every stream whose follow-up request contains a result
    element.
- Freezing: version 2 applies with the commit that introduces this section. For later changes section 6
  applies: only as a new version with date and reason in the change log.

## Change log

| Date | Change | Reason |
|---|---|---|
| 2026-12-14 | Specification step 1 (draft, 834 streams, 20 open questions) | – |
| 2026-12-14 | Questions answered in PROTOCOL.md §11.13, all cases graded, frozen | Decision of 14.12.2026, 12:20 |
| 2026-12-14 | Q1 extended: a tool name without attributes or only with ellipses is a placeholder (G11, F5); new cases F5.9–F5.14 for RAG, ADD, MUL in both forms; 858 instead of 834 streams. Other cases and expectations unchanged | Decision of 14.12.2026: models write such tags while thinking about the protocol; as call attempts each would cost an error round |
| 2026-12-14 | F5.9–F5.14 now expect the event `instantrag_placeholder` like all placeholders (§11.3); not assumed before | Decision 14.12.2026: for the later counting of ignored placeholders in RQ3 |
| 2026-12-21 | Version 2: mode v2.2 as a dimension, all cases in both modes; expectations G13–G19; family F15 with 22 cases (176 streams per mode); trace event `instantrag_dependencies`; report per mode; 2068 instead of 858 streams. Version 1 unchanged: streams and truth of mode v2.1 byte-identical | Protocol V2.2 (PROTOCOL.md §12) with the decisions D1–D14 of 21.12.2026 |
| 2026-12-28 | The environment of the bench additionally sets `INSTANTRAG_RAG_SECTIONS=2` and `INSTANTRAG_RAG_DEDUP=0` (default values). Cases, expectations and truth unchanged, therefore no new version | New switches (PROTOCOL.md §11.10); values from the shell or the `.env` must not change the result |
| 2026-12-29 | Translated into English. Cases, expectations and truth unchanged, therefore no new version | Owner instruction: all documentation in English |
| 2026-12-29 | G14, G15, F15.22 and two notes in 9.2/9.4 reworded: no element has an attribute `dep`, `ADD`/`MUL` carry the number of their call as `id`. Cases and truth unchanged, therefore no new version | The text lagged behind D15 (PROTOCOL.md §12.5) |
