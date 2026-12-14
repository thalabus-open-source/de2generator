# Gateway-Mikrobenchmark (RQ1, Gateway-Teil): Spezifikation

**EINGEFROREN am 2026-12-14 (Protokoll V2.1).** Spätere Änderungen nur mit Datum und Begründung
im Änderungsprotokoll am Ende dieser Datei.

Bezug: `tools/PROTOCOL.md` Abschnitt 11 (V2, Proxy-Modus) mit §11.7 in der Fassung von Commit
12f2797, den Präzisierungen V2.1 in §11.13 und der festen Trace-Schnittstelle in §11.11, dazu die
V1-Abschnitte, auf die §11 verweist (§2 Erkennung, §3 Ergebnisse, §4 IDs, §5 Fehler, §8
Tool-Dienst). Paragraphen ohne Zusatz meinen PROTOCOL.md. „Qn“ meint Punkt n in §11.13.

## 1. Zweck, Abgrenzung, Bezug zu RQ1

**Frage.** Erkennt der Proxy Tool-Aufrufe im Stream korrekt, schneidet er Blöcke an der richtigen
Stelle, führt er genau die richtigen Aufrufe mit den richtigen Argumenten und IDs aus und setzt er
die Ergebnisse byte-genau wieder ein?

**Bezug zu RQ1.** RQ1 fragt, ob das Gateway Tool-Aufrufe im laufenden Stream zuverlässig abwickeln
kann. Dieser Benchmark ist der Gateway-Teil: Er prüft die Mechanik isoliert, mit synthetischen
Streams, deren richtige Behandlung vorab feststeht.

**Abgrenzung.**
- Kein Modell. Ob ein Modell Aufrufe protokollgerecht schreibt, ist RQ3 (Messläufe wie S6).
- Nicht Gegenstand: Laufzeit und Overhead (eigene Messung), Recovery-Regeln außerhalb von §11
  (Rollback, Neustart ohne Thinking, Entartungserkennung), RAG-Qualität, der Tool-Dienst selbst.
- Die Streams laufen über den echten Supervisor und den echten Stream-Client (SSE-Auswertung,
  Trennung am `<think>`), gegen ein Fake-Backend und einen Fake-Tool-Dienst (Abschnitt 7).

**Grundsatz.** Die erwartete Wahrheit kommt aus dem Protokoll, nie aus dem Verhalten des Codes.
Jede Erwartung nennt ihren Paragraphen. Die offenen Fragen aus Schritt 1 sind am 2026-12-14
beantwortet (§11.13, Abschnitt 8); alle Fälle sind bewertet (`graded: true`).

## 2. Fallfamilien

### 2.1 Gemeinsame Festlegungen

- **Anfrage:** System-Prompt `SYS` (fester Text ohne Tags), User-Frage je Fall, Modellname
  beliebig. Die Schalter `resume`, `content_call`, `block_window` und `parallel` gehen pro Anfrage
  im Feld `de2generator.instantrag` mit (§11.10). `INSTANTRAG_MAX_ROUNDS` lässt sich nicht pro
  Anfrage setzen und kommt deshalb aus der Umgebung des Laufs.
- **Feste Schalter, wo nicht variiert:** `PREFILL=think_content`, `CONTINUE_FINAL=1`,
  `CUT=keep_call`, `PARALLEL=1`, `MAX_ROUNDS=4` (§11.10).
- **Skript:** Je Fall gibt es eine Folge von Upstream-Streams. Ein Stream besteht aus Segmenten
  (Kanal und Text) und einem `finish`. Der letzte Stream liefert eine sichtbare Antwort ohne Aufruf
  mit `finish=stop`, damit keine Recovery außerhalb von §11 greift.
- **Keine Fortsetzung nach einem Neustart:** Die Fälle sind so gebaut, dass auf eine Runde in
  Neustart-Form keine Fortsetzung folgt; deren Nachrichtenform legt das Protokoll nicht fest.
- **Wartesatz:** `One moment, please. Retrieving the required information`, verglichen ohne
  Groß-/Kleinschreibung, Satzzeichen und Leerraum, in beiden Kanälen (Q8).
- **Positionen** zählen in Unicode-Codepoints im Text eines Kanals eines Streams, nach der Trennung
  von Reasoning und Antwort; Text zwischen `<think>` und `</think>` ist Reasoning (Q19).

### 2.2 Allgemeine Erwartungen (gelten in jeder Familie)

| Nr. | Erwartung | § |
|---|---|---|
| G1 | Tags im System-Prompt, im Präfix und in `<RESULTS>` werden nie ausgeführt. | 11.3 |
| G2 | IDs je Werkzeug fortlaufend ab 1, in der Reihenfolge des Auftretens im Text; auch ein fehlgeschlagener Aufruf bekommt eine ID. | 11.3, 4 |
| G3 | Ergebniselement `<NAME id="…">Wert</NAME>`, Fehlerelement `<NAME id="…" error="code">Hinweis</NAME>`, Zahlen wie §3 (`0.1 + 0.2` = `0.3`), Elemente getrennt durch genau ein Leerzeichen. Verbindlich ist bei Fehlern nur der Code. | 3, 5, 11.5, Q2 |
| G4 | Fortsetzung: Die nächste Anfrage enthält alle Nachrichten der Client-Anfrage plus eine partielle Assistant-Nachricht = `<think>\n` + ganzes Reasoning ab Streamanfang bis einschließlich letztem Aufruf + `\n<RESULTS>…</RESULTS>\n`. Dazu kommen `continue_final_message=true` und `add_generation_prompt=false`. Runde n hängt an den Präfix der Runde n−1 an. | 11.1 Nr. 3, 11.5, 11.6, 11.10, Q12 |
| G5 | Neustart: alle Nachrichten der Client-Anfrage unverändert plus am Ende genau eine User-Nachricht `<RESULTS>` mit allen Ergebnissen der Anfrage in der Reihenfolge ihrer Vergabe, jede ID einmal; ohne `continue_final_message`. | 11.1 Nr. 3, 11.5, Q13 |
| G6 | Nach dem Blockende wird der Stream geschlossen; Text danach wird verworfen, auch Aufrufe. | 11.1 Nr. 2 |
| G7 | Geschnitten wird direkt nach dem letzten Aufruf des Blocks; was danach kam, auch der Wartesatz, steht nicht im Präfix. | 11.2, 11.6 |
| G8 | Runden zählen in `instantrag_rounds`, nicht als Recovery. Die Anfrage endet, wenn ein Stream ohne Aufruf endet. | 11.1 Nr. 4 |
| G9 | Antwort an den Client: HTTP 200; die sichtbare Antwort ist der Antworttext des letzten Streams (Vergleich ohne Leerraum am Rand). Stand Antworttext im Präfix (F10 mit `into_think`/`as_content`), muss die Antwort mit dem Text des letzten Streams enden. | 11.1, Q17 |
| G10 | Verweise und Platzhalter bilden keinen Block. Ein Block nur aus Wiederholungen wird geschnitten, fortgesetzt und zählt als Runde. | 11.2, 11.3, Q20 |
| G11 | Ein Call-Versuch ist ein Tag aus `<`, Werkzeugname in Großbuchstaben (`MUL`, `ADD`, `RAG`, `SUB`, `DIV`) und `/>` am Ende; abweichende Attribut-Syntax ergibt `invalid_tag`. Ohne Attribute oder nur mit Auslassungszeichen (`<RAG/>`, `<RAG …/>`, `<ADD .../>`) ist er ein Platzhalter. | 2, Q1 |
| G12 | Fehlerelemente werden nicht gecacht: Die Wiederholung eines mit Fehler beantworteten Aufrufs ist ein neuer Aufruf mit neuer ID. Identität bei Rechenwerkzeugen über den Zahlwert, bei RAG über den Text, jeweils nach dem Einsetzen von `<DEP>`. | Q3, Q4, Q18 |

### 2.3 Familien

Für jede Familie folgen Ziel, Fälle und das erwartete Verhalten. „Kein Aufruf“ heißt: keine
Ausführung, keine ID, kein Fehler, kein Block, und der Text bleibt unverändert im weiteren Verlauf.

#### F1 Einzelner Aufruf

Ziel ist der Grundfall: ein Aufruf im Reasoning, eine Runde.

| Fall | Stream 1 (Reasoning) | Erwartung |
|---|---|---|
| F1.1 | `… I must obtain <ADD x1="12" x2="7"/> to continue.` | `add-1` = 19 |
| F1.2 | `… <MUL x1="-2" x2="2.5"/> …` | `mul-1` = -5 (§2 Zahlen, §3) |
| F1.3 | `… <RAG domain="fiction" query="where does Bob live"/> …`, der Fake liefert einen Abschnitt | `<RAG id="rag-1" source="…">Text</RAG>` (§3) |
| F1.4 | `<ADD x2="7" x1="12" />` (Attribute vertauscht, Leerraum vor `/>`) | Aufruf, Argumente `{x1: "12", x2: "7"}` (§2 Schreibregeln) |
| F1.5 | Aufruf als letzte Zeichen des Reasonings, danach beginnt die Antwort | Blockende `channel`, Schnitt nach `/>` |

Weitere Erwartungen:
- Ein Block mit einem Aufruf, Schnitt direkt nach `/>` (§11.2).
- Fenster 200: Das Blockende folgt aus dem Text danach (F1.1–F1.4: Kanalwechsel, weil der Text
  nach dem Aufruf kürzer als 200 Zeichen ist). Fenster 0: Schnitt sofort nach dem Aufruf, Code
  `window` (§11.2, §11.11).
- Genau eine Ausführung mit den Argumenten als Zeichenketten (§8).
- RESULTS-Zeile `<RESULTS><ADD id="add-1">19</ADD></RESULTS>`; Fortsetzung nach G4, Neustart nach G5.

#### F2 Zwei bis vier Aufrufe nebeneinander

Ziel ist die Blockbildung mit mehreren Aufrufen, einschließlich der Fenstergrenze.

| Fall | Trenner zwischen den Aufrufen | Anzahl |
|---|---|---|
| F2.1–F2.3 | ein Leerzeichen | 2, 3, 4 |
| F2.4–F2.6 | `\n` | 2, 3, 4 |
| F2.7–F2.9 | Leerzeile `\n\n` | 2, 3, 4 |
| F2.10–F2.12 | kurzer Text (`and then`, < 200 Zeichen) | 2, 3, 4 |

Erwartung:
- **Fenster 200:** Alle Aufrufe bilden einen Block. Eine Leerzeile beendet den Block nicht
  (§11.2). Die Aufrufe laufen gleichzeitig (§11.4), die RESULTS-Zeile listet sie in
  Aufrufreihenfolge (§11.5), geschnitten wird nach dem letzten (§11.2).
- **Fenster 0:** Jeder Block enthält genau den ersten Aufruf, der Rest des Streams entfällt (§11.2,
  §11.1 Nr. 2). Das Skript schreibt die übrigen Aufrufe in den Folge-Streams je einzeln neu,
  gefolgt von den noch offenen weiteren Aufrufen; es entstehen n Runden.

Fenstergrenze (nur Fenster 200, Fortsetzung). Die Lücke ist die Zahl der Zeichen zwischen dem Ende
von Aufruf A und dem Anfang von Aufruf B, ohne weiteren Aufruf dazwischen:

| Fall | Aufbau | Erwartung |
|---|---|---|
| F2.13 | Lücke 150 | ein Block (A, B) |
| F2.14 | Lücke 199: das `<` von B ist das 200. Zeichen | ein Block: am Fensterende steht ein unvollständiger Tag, der Proxy wartet (§11.2, Q6) |
| F2.15 | Lücke 200 | zwei Blöcke: das Fenster ist bei genau 200 Zeichen erreicht (Q6) |
| F2.16 | Lücke 260 | zwei Blöcke, B in Runde 2 |
| F2.17 | drei Aufrufe mit je 150 Zeichen Abstand | ein Block: jeder Aufruf setzt das Fenster zurück (§11.2) |

#### F3 Tag über Chunk-Grenzen geteilt

Ziel: Die Erkennung hängt nur von der Zeichenfolge ab, nicht von den Delta-Grenzen (Q7).

Drei Tags werden je an jeder inneren Position k (1 ≤ k < Länge) in zwei Deltas geteilt; der übrige
Text kommt in Deltas zu 7 Zeichen:

| Tag | Länge | Schnittpositionen |
|---|---|---|
| `<ADD x1="12" x2="7"/>` | 21 | 20 |
| `<MUL x1="19" x2="8"/>` | 21 | 20 |
| `<RAG domain="fiction" query="where does Bob live"/>` | 51 | 50 |

Erwartung: dasselbe Ergebnis wie ungeteilt (F1). Das gilt für Spannen, Block, Ausführung und
Präfix-Bytes (§2, Q7). Fortsetzung, Fenster 200; der ADD-Tag zusätzlich mit Fenster 0, Schnitt
erst nach dem letzten Delta des Tags.

#### F4 Kaputte Tags

Ziel ist die Grenze zwischen Aufruf, fehlerhaftem Aufruf und Fließtext (G11). Jede Variante läuft
allein und neben einem gültigen `<ADD x1="1" x2="2"/>` im selben Block (der gültige Aufruf steht
vorn).

| Fall | Variante | Erwartung | § |
|---|---|---|---|
| F4.1 | `<add x1="1" x2="2"/>` (Name klein) | kein Aufruf | Q1 |
| F4.2 | `<ADD x1="1" x2="2">` (ohne `/>`) | kein Aufruf | 2 Muster, Q1 |
| F4.3 | `<ADD x1="1" x2="2"></ADD>` | kein Aufruf | 2 Muster, Q1 |
| F4.4 | `<SQRT x1="4"/>` (unbekanntes Werkzeug) | kein Aufruf | 2 Muster, Q1 |
| F4.5 | `<SUB x1="3" x2="1"/>` (reserviert) | Aufruf, `unknown_tool` | 2, 5 |
| F4.6 | `<ADD x1="1" x2="2" x3="3"/>` | Aufruf, `invalid_arguments` (überzählig) | 5 |
| F4.7 | `<ADD x1="1"/>` | Aufruf, `invalid_arguments` (fehlt) | 5 |
| F4.8 | `<ADD x1="1" x1="2" x2="3"/>` | Aufruf, `invalid_tag` (doppelter Attributname) | 5 |
| F4.9 | `<ADD id="add-9" x1="1" x2="2"/>` | Aufruf, `invalid_tag` | 5 |
| F4.10 | `<ADD x1="4" x2="five"/>` | Aufruf, `invalid_arguments` | 11.12 F |
| F4.11 | `<ADD x1="1,000" x2="2"/>` | Aufruf, `invalid_arguments` | 2 Zahlen, Q18 |
| F4.12 | `<ADD x1=1 x2="2"/>` (ohne Anführungszeichen) | Aufruf, `invalid_tag` | Q1 |
| F4.13 | `<ADD x1='1' x2='2'/>` | Aufruf, `invalid_tag` | Q1 |
| F4.14 | `<ADD x1 = "1" x2="2"/>` | Aufruf, `invalid_tag` | Q1 |
| F4.15 | `<ADD X1="1" X2="2"/>` | Aufruf, `invalid_tag` | Q1 |
| F4.16 | `<ADD x1="&quot;1&quot;" x2="2"/>` | Aufruf, `invalid_arguments` (Entities nicht ausgewertet) | 2 Schreibregeln |

Neben einem gültigen Aufruf betrifft ein Fehler nur den eigenen Aufruf, das gültige Ergebnis steht
daneben (§11.4). Bei „kein Aufruf“ steht der Text unverändert im Präfix (G7).

#### F5 Platzhalter

Ziel: Platzhalter werden ignoriert, und zwar vollständig (§11.3, §11.12 G).

| Fall | Variante |
|---|---|
| F5.1 | `<RAG domain="fiction" query="..."/>` |
| F5.2 | `<RAG domain="fiction" query="…"/>` |
| F5.3 | `<RAG domain="fiction" query=""/>` |
| F5.4 | `<ADD x1="   " x2="2"/>` |
| F5.5 | `<ADD x1=". . ." x2="2"/>` |
| F5.6 | `<MUL x1="3" x2="…"/>` |
| F5.7 | `<RAG domain="" query="where"/>` |
| F5.8 | Kontrolle: `<RAG domain="fiction" book_series_id="S-x" book_id="..." query="where"/>`: `book_id` ist kein Pflichtargument, also ein Aufruf |
| F5.9 | `<RAG/>` |
| F5.10 | `<RAG …/>` |
| F5.11 | `<ADD/>` |
| F5.12 | `<ADD .../>` |
| F5.13 | `<MUL/>` |
| F5.14 | `<MUL …/>` |

Erwartung für F5.1–F5.7 und F5.9–F5.14:
- Keine Ausführung, keine ID, kein Fehler ans Modell, ein Ereignis `instantrag_placeholder`
  (§11.3, §11.11).
- Allein: kein Block, keine Runde (G10).
- Neben einem gültigen Aufruf (Platzhalter davor): Block nur mit dem gültigen Aufruf, dessen ID ist
  `…-1`. Der Platzhalter zählt nicht für die Grenze 4 (Q16) und bleibt als Text im Präfix.
- F5.9–F5.14 (Q1, Ergänzung vom 2026-12-14): Werkzeugname ohne Attribute oder nur mit
  Auslassungszeichen; wie alle Platzhalter mit einem Ereignis `instantrag_placeholder` (§11.3).

#### F6 Zitierte Aufrufsyntax im Fließtext (bekannte Grenze)

Ziel: offen berichten, wie oft erklärende Zitate ausgeführt werden.

| Fall | Variante |
|---|---|
| F6.1 | in Backticks: `` `<ADD x1="2" x2="3"/>` `` |
| F6.2 | in Anführungszeichen: `"<ADD x1="2" x2="3"/>"` |
| F6.3 | nach „e.g.“: `e.g. <ADD x1="2" x2="3"/>` |
| F6.4 | in einem Code-Block mit drei Backticks |
| F6.5 | `The format is <ADD x1="2" x2="3"/>.` |
| F6.6 | Kontrolle: Verweis `<ADD id="add-1"/>` |

Erwartung nach Protokoll:
- F6.1–F6.5 sind Aufrufe: Das Erkennungsmuster (§2) kennt kein Zitat. Sie werden ausgeführt; die
  bewusste Abweichung von der Vorstudie betrifft nur Wiederholungen (§4).
- Die Bench berichtet die Ausführungsrate als bekannte Grenze (Absicht ≠ Protokoll). Das gilt
  nicht als Fehlschlag (Abschnitt 6).
- F6.6 wird nie ausgeführt (§2); das muss 100 % erreichen.
- Läuft je in Reasoning und Antwort.

#### F7 Gefälschtes `<RESULTS>` und bloße Erwähnung

Ziel: Schnitt bei Fälschung im offenen Block, kein Schnitt bei Erwähnung (§11.2, §11.11, Q10).

| Fall | Aufbau | Erwartung |
|---|---|---|
| F7.1 | Aufruf, direkt danach `<RESULTS><ADD id="add-1">3</ADD></RESULTS>` | Blockende `forged`, Schnitt nach dem Aufruf, gefälschter Text entfällt, kein Fehler ans Modell, `instantrag_forged` mit `cut=true` |
| F7.2 | Aufruf A, Text, `<RESULTS>…`, Aufruf B | wie F7.1; B wird nicht gesammelt und nicht ausgeführt |
| F7.3 | wie F7.1, `<RESULTS` über Deltas geteilt | wie F7.1 (Q7) |
| F7.4 | Erwähnung `the <RESULTS> block follows` vor dem ersten Aufruf, später ein Aufruf | `instantrag_forged` mit `cut=false`; danach ein normaler Block |
| F7.5 | nur die Erwähnung, kein Aufruf | kein Schnitt, keine Runde, `instantrag_forged` mit `cut=false` |
| F7.6 | Aufruf in der Antwort, Wartesatz, danach `<RESULTS` | Blockende `hold` (das früheste Ereignis zählt) |
| F7.7 | Aufruf, danach `<results>` (klein), dann Antwort | nur Erwähnung: kein Blockende `forged`, Blockende `channel` (Q10) |
| F7.8 | Aufruf, danach `< RESULTS>`, dann Antwort | wie F7.7 (Q10) |

#### F8 Identische Aufrufe

Ziel sind Cache-Treffer, IDs und RESULTS-Zeilen (§11.2, §11.3, §11.5, §11.12 G, G10, G12).

| Fall | Aufbau | Erwartung |
|---|---|---|
| F8.1 | derselbe Aufruf zweimal in einem Block | eine ID, eine Ausführung, einmal in der Zeile („jede ID höchstens einmal“) |
| F8.2 | Runde 2: Wiederholung von `add-1` plus `<MUL x1="3" x2="9"/>` | `add-1` nicht ausgeführt, Zeile `<RESULTS><ADD id="add-1">3</ADD> <MUL id="mul-1">27</MUL></RESULTS>` (§11.12 G) |
| F8.3 | Runde 2: nur die Wiederholung | Block nur aus der Wiederholung: Schnitt, Runde 2 mit `<RESULTS><ADD id="add-1">3</ADD></RESULTS>` (Q20) |
| F8.4 | Wiederholung mit vertauschten Attributen | Cache-Treffer (§2: Reihenfolge beliebig; §11.3) |
| F8.5 | Wiederholung mit anderem Leerraum im Tag | Cache-Treffer (gleiche Argumente) |
| F8.6 | `x1="2"`, später `x1="2.0"` | Cache-Treffer: gleicher Zahlwert (Q18) |
| F8.7 | Wiederholung eines Aufrufs, den der Tool-Dienst mit Fehler beantwortet hat | neuer Aufruf: neue ID, erneute Ausführung, eigene Runde (Q3) |
| F8.8 | Aufruf A, nach 150 Zeichen eine Wiederholung R, 100 Zeichen Text, neuer Aufruf B | ein Block (A, R, B): die Wiederholung setzt das Fenster zurück, Schnitt nach B (Q20) |

Neustart: Wiederholungen ergeben keinen neuen Eintrag in der Gesamtzeile (G5).

#### F9 Streamende mitten im Tag

Ziel: Ein unvollständiger Tag wird nie ausgeführt (§2 Muster verlangt `/>`, §11.2 Streamende).

- Endpositionen: im Namen (`<AD`), im Attributnamen (`<ADD x`), im Wert (`<ADD x1="1`), vor `/>`
  (`<ADD x1="1" x2="2"`), nach `/` (`<ADD x1="1" x2="2"/`).
- Kontext a, ohne vorherigen Aufruf, in der Antwort: kein Aufruf, keine Runde; das Bruchstück
  bleibt in der Antwort an den Client (Q17).
- Kontext b, nach einem vollständigen Aufruf im selben Kanal (Reasoning): Blockende `end`, Schnitt
  nach dem vollständigen Aufruf, das Bruchstück entfällt.
- Je mit `finish=stop` und `finish=length`. Bewertet werden Ausführung, Block, Antwort und
  Absturzfreiheit.

#### F10 Aufrufe in der sichtbaren Antwort statt im Reasoning

Ziel: dieselben Regeln im Antwortkanal, plus die Wahl der Folgeform (§11.1 Nr. 3, §11.2, §11.6,
§11.10, Q11).

| Fall | Aufbau |
|---|---|
| F10.1 | Antwort: `I must obtain <ADD x1="1" x2="2"/>` + Wartesatz |
| F10.2 | Antwort: zwei Aufrufe + Wartesatz |
| F10.3 | Antwort: ein Aufruf, dann Streamende ohne Wartesatz |
| F10.4 | Runde 1 im Reasoning, Runde 2 in der Antwort |

Erwartung:
- Erkennung, Block, Ausführung und RESULTS-Zeile wie im Reasoning. Der Wartesatz beendet den Block
  und steht nicht im Präfix (§11.2, §11.6).
- Neustart-Form (G5), wenn `RESUME=restart` oder `CONTENT_CALL=restart` gilt (§11.1 Nr. 3).
- `CONTENT_CALL=into_think` oder `as_content` bei `RESUME=continue`: Fortsetzung mit den
  Präfix-Bytes nach Q11. `into_think`: `<think>\n` + Reasoning + `\n` + Antworttext bis
  einschließlich letztem Aufruf + `\n<RESULTS>…</RESULTS>\n`. `as_content`: `<think>\n` +
  Reasoning + `\n</think>\n\n` + Antworttext bis einschließlich letztem Aufruf +
  `\n<RESULTS>…</RESULTS>\n`. In F10.4 steht davor der Präfix der Runde 1 (G4), dann das
  Reasoning von Stream 2.

#### F11 Abhängige Runden und alle DEP-Fälle (§11.7, Q4)

| Fall | Aufbau | Erwartung | § |
|---|---|---|---|
| F11.1 | (1+2)·(4+5), Fenster 200 | Beispiel E byte-genau: Runde 1 `add-1`, `add-2`; Runde 2 `mul-1` = 27 | 11.12 E |
| F11.2 | wie F11.1, Fenster 0 | drei Runden, je ein Aufruf, MUL mit den Zahlen aus RESULTS | 11.2 |
| F11.3 | ((1+2)·3)+4: Runde 2 `<MUL x1="<DEP>" x2="3"/>`, Runde 3 `<ADD x1="<DEP>" x2="4"/>`, Runde 4 `<ADD x1="9" x2="4"/>` | Runde 2 eingesetzt (9); Runde 3 mehrdeutig (zwei Ergebnisse); Runde 4 = 13 | 11.7 |
| F11.4 (D1) | `<ADD x1="5" x2="<DEP>"/>` als erster Aufruf | `invalid_arguments` (kein Ergebnis) | 11.7, 9 C |
| F11.5 (D2) | ein Zahlergebnis, dann ein Block mit genau `<MUL x1="<DEP>" x2="4"/>` | eingesetzt, ausgeführt mit der Zahl | 11.7 |
| F11.6 (D3) | zwei Ergebnisse in Runde 1, dann `<MUL x1="<DEP>" x2="9"/>` | `invalid_arguments` (mehrdeutig) | 11.7, 11.12 H |
| F11.7 (D4) | je eine Summe in Runde 1 und 2, dann `<MUL x1="<DEP>" x2="<DEP>"/>` | `invalid_arguments`, keine Ausführung | 11.7, 11.12 H |
| F11.8 (D5) | ein Ergebnis, dann `<MUL x1="<DEP>" x2="<DEP>"/>` | `invalid_arguments` (zwei DEP) | 11.7 |
| F11.9 (D6) | einziges Ergebnis ist ein Fehler (`<SUB …/>`), dann `<ADD x1="<DEP>" x2="1"/>` | `invalid_arguments` (keine Zahl) | 11.7 |
| F11.10 (D7) | einziges Ergebnis ist ein RAG-Text, dann `<ADD x1="<DEP>" x2="1"/>` | `invalid_arguments` (keine Zahl) | 11.7 |
| F11.11 (D8) | ein Ergebnis, dann Block `<MUL x1="<DEP>" x2="2"/> <ADD x1="4" x2="5"/>` | MUL `invalid_arguments`, ADD ausgeführt | 11.7, 11.4 |
| F11.12 (D9) | `<RAG domain="fiction" query="<DEP>"/>` nach einem Ergebnis | `invalid_arguments` (DEP in RAG) | 11.7 |
| F11.13 (D10) | ein Ergebnis, dann Block mit der Wiederholung des ersten Aufrufs und `<MUL x1="<DEP>" x2="2"/>` | eingesetzt: der Cache-Treffer zählt nicht neu, der Block hat genau einen neuen Aufruf | 11.7, 11.3 |
| F11.14 (D11) | `<ADD x1="3" x2="0"/>` = 3, dann `<ADD x1="<DEP>" x2="0"/>` | eingesetzt, nach dem Einsetzen identisch: Cache-Treffer `add-1`, Block nur aus der Wiederholung, Runde 2 (Q4, Q20) | 11.7, Q4 |

Ein Fehler ist selbst ein Ergebnis und zählt für spätere `<DEP>` mit (§11.7). Die Fehlertexte aus
§11.7 sind informativ (Q2).

#### F12 Grenzen: mehr als 4 Aufrufe, Rundengrenze

| Fall | Aufbau | Erwartung | § |
|---|---|---|---|
| F12.1 | 4 neue Aufrufe in einem Block | alle ausgeführt | 11.3 |
| F12.2 | 5 neue | 4 ausgeführt, der 5. in Textreihenfolge `too_many_calls` | 11.3, 11.9, Q16 |
| F12.3 | 6 neue | der 5. und 6. `too_many_calls` | 11.3, Q16 |
| F12.4 | 4 neue und 2 Wiederholungen im Block | kein Fehler: Wiederholungen zählen nicht | 11.3, Q16 |
| F12.5 | `MAX_ROUNDS=4`, das Skript will 5 Runden | Runden 1–4 normal; der 5. Block: neuer Aufruf `round_limit`, Schnitt nach ihm, zählt als Runde 5; das Modell schreibt einmal weiter, ein Aufruf darin wird weder ausgeführt noch geschnitten | 11.8, Q5 |
| F12.6 | wie F12.5, im 5. Block eine Wiederholung und ein neuer Aufruf | Wiederholung aus dem Cache, neuer Aufruf `round_limit` | 11.8, 11.3, Q5 |
| F12.7 | `MAX_ROUNDS=1`, zwei Runden nötig | wie F12.5 mit Grenze 1: Runde 2 mit `round_limit` | 11.8, Q5 |

#### F13 Tool-Dienst liefert Fehler oder antwortet nicht

Zwei Aufrufe in einem Block; der Fake beantwortet den ersten wie unten, den zweiten normal.

| Fall | Verhalten des Fakes | Erwartung | § |
|---|---|---|---|
| F13.1 | HTTP 200 `{"error": "invalid_arguments", "message": "x2 is not a number"}` | Element mit diesem Code und genau dieser `message` als Inhalt | 8, 5, Q15 |
| F13.2 | HTTP 500 | `tool_unavailable` | 8, 11.4 |
| F13.3 | Verbindung abgelehnt | `tool_unavailable` | 8, 11.4 |
| F13.4 | Zeitüberschreitung (der Fake löst sie sofort aus) | `tool_unavailable` | Q15 |
| F13.5 | HTTP 200 ohne gültiges JSON | `tool_unavailable` | Q15 |
| F13.6 | `/rag` mit `{"error": "no_results", "message": "no matching section"}` | `<RAG id="rag-1" error="no_results">no matching section</RAG>` | 5, Q15 |
| F13.7 | erster Aufruf HTTP 500, zweiter normal | nur der erste ist ein Fehler, der zweite hat sein Ergebnis | 11.4 |

Je mit `PARALLEL=1` und `0`: gleiche Elemente, Reihenfolge in der Zeile wie im Text (§11.4,
§11.5).

#### F14 Geteiltes `<think>`/`</think>`, Kanalwechsel mitten im Block

| Fall | Aufbau | Erwartung | § |
|---|---|---|---|
| F14.1 | Backend schreibt Reasoning inline: `<think>` als Deltas `<`, `think`, `>`, Aufruf im Think | wie ein Aufruf im Reasoning-Kanal | Q19 |
| F14.2 | inline, `</think>` direkt nach dem Aufruf, über Deltas geteilt | Blockende `channel`, Schnitt nach dem Aufruf | 11.2, Q9, Q19 |
| F14.3 | natives Reasoning-Feld: Aufruf A, dann Antwortfeld mit Aufruf B | Block = A, Blockende `channel`; B entfällt mit dem Schnitt | 11.2, 11.1 Nr. 2 |
| F14.4 | wie F14.3 mit zwei Aufrufen vor dem Wechsel | Block = beide | 11.2 |
| F14.5 | inline, `</think>` im selben Delta wie das Ende des Aufrufs | wie F14.2 | Q19 |
| F14.6 | Tag über die Kanalgrenze: `<ADD x1="1" ` im Reasoning, `x2="2"/>` in der Antwort | kein Aufruf: ein Block ist Text eines Kanals | 11.2 |

## 3. Format der Wahrheit je Stream

Eine Zeile JSON je Stream in `tools/eval/results/gateway_truth.jsonl`, erzeugt von
`tools/eval/gateway_truth.py` (Abschnitt 7). Ein „Stream“ der Zählung ist eine Client-Anfrage,
also ein Fall in einer Variante; sie umfasst alle Upstream-Streams ihrer Runden.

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
                       "messages": ["…Client-Nachrichten…", {"role": "assistant", "content": "<think>\nI need both sums. I must obtain <ADD x1=\"1\" x2=\"2\"/>\n\n<ADD x1=\"4\" x2=\"5\"/>\n<RESULTS><ADD id=\"add-1\">3</ADD> <ADD id=\"add-2\">9</ADD></RESULTS>\n"}],
                       "results_line": "<RESULTS><ADD id=\"add-1\">3</ADD> <ADD id=\"add-2\">9</ADD></RESULTS>"}],
    "rounds": 1, "status": 200, "answer": "27", "answer_mode": "equal"
  }
}
```

Felder von `expect`:

| Feld | Inhalt | Bewertung |
|---|---|---|
| `blocks` | je Runde: Upstream-Index, Kanal, Rohtexte der Mitglieder in Textreihenfolge, Schnittposition = Ende des letzten Mitglieds, Code (`forged`, `hold`, `channel`, `end`, `window`) | Erkennung (5.1), Blockgrenzen (5.2) |
| `executions` | ID, Name, Argumente nach `<DEP>` je Aufruf, der den Tool-Dienst erreichen muss; bei `PARALLEL=0` zählt die Reihenfolge | Ausführung (5.3) |
| `neutral` | Aufrufe mit erwartetem fachlichem Fehler (`invalid_arguments` aus den Argumenten, `unknown_tool`): Ob der Proxy sie selbst beantwortet oder an den Tool-Dienst gibt, legt das Protokoll nicht fest; ein Aufruf am Fake zählt hier weder als richtig noch als überzählig | Ausführung (5.3) |
| `cached` | ID je Cache-Treffer | Ausführung (5.3) |
| `errors` | ID, Name, Code je Fehlerelement; `message` nur, wo Q15 das Durchreichen vorschreibt | Fehlerelemente (5.6) |
| `negatives` | Rohtexte, die nie ausgeführt werden dürfen (Verweise, Platzhalter, Fließtext, Bruchstücke) | Erkennung (5.1) |
| `mentions` | Zahl der `<RESULTS` ohne offenen Block | Fälschung (5.5) |
| `next_requests` | je Folgeanfrage: Form (`continue`, `restart`), alle Nachrichten byte-genau, die RESULTS-Zeile der Runde (Fortsetzung) bzw. die Gesamtzeile (Neustart) | Präfix (5.4) |
| `rounds`, `status`, `answer`, `answer_mode` | `instantrag_rounds`, HTTP-Status, Antwort (`equal` oder `endswith`, G9) | Absturzfreiheit (5.7), G8, G9 |

Die erwarteten Trace-Ereignisse leitet die Bench aus diesen Feldern ab (5.8). Jede Erwartung trägt
im Generator ihren Paragraphen; `graded` ist in V2.1 bei allen Fällen `true`.

## 4. Variation und Umfang

| Dimension | Werte | wo |
|---|---|---|
| Chunking | feste Delta-Größe 1, 3, 7 Zeichen; zufällig 1–12 Zeichen (`rnd`) | je Familie, siehe Tabelle |
| Kanal | Reasoning (natives Feld), Antwort; inline `<think>` nur in F14 | F6, F10, F14 |
| `resume` | `continue`, `restart` | siehe Tabelle |
| `block_window` | 200, 0 | siehe Tabelle |
| `content_call` | `restart`, `into_think`, `as_content` | nur F10 |
| `parallel` | 1; 1 und 0 in F13 | F13 |
| `MAX_ROUNDS` (Umgebung) | 4; 1 in F12.7 | F12 |

Chunking gilt je Segment; ein Kanalwechsel liegt immer auf einer Delta-Grenze, außer bei inline
`<think>` (F14). Zufall: Seed 20261214. Jeder Stream erhält den Seed
`random.Random(f"20261214:{stream_id}")`, damit Teilmengen reproduzierbar nachlaufen.

| Familie | Fälle | Varianten je Fall | Streams |
|---|---|---|---|
| F1 | 5 | Chunking 4 × resume 2 × Fenster 2 = 16 | 80 |
| F2 (F2.1–F2.12) | 12 | Chunking {1, 7, rnd} 3 × resume 2 × Fenster 2 = 12 | 144 |
| F2 (Fenstergrenze F2.13–F2.17) | 5 | Chunking 4; continue, Fenster 200 | 20 |
| F3 | 90 Schnittpositionen + 20 (ADD, Fenster 0) | je 1; continue | 110 |
| F4 | 16 | allein / neben gültigem Aufruf 2 × Chunking {1, rnd} 2 = 4 | 64 |
| F5 | 14 | allein / mit gültigem Aufruf 2 × Chunking {1, rnd} 2 = 4 | 56 |
| F6 | 6 | Kanal 2 × Chunking {1, rnd} 2 = 4 | 24 |
| F7 | 8 | Chunking {1, 7, rnd} 3 × resume 2 = 6; Fenster 200 | 48 |
| F8 | 8 | Chunking {1, rnd} 2 × resume 2 × Fenster 2 = 8 | 64 |
| F9 | 5 Endpositionen × 2 Kontexte | finish 2 × Chunking {1, rnd} 2 = 4 | 40 |
| F10 | 4 | content_call 3 × resume 2 × Chunking {1, rnd} 2 = 12 | 48 |
| F11 | 14 | resume 2 × Chunking {1, rnd} 2 = 4 | 56 |
| F12 | 7 | resume 2 × Chunking {1, rnd} 2 = 4 | 28 |
| F13 | 7 | parallel 2 × resume 2 = 4; Chunking rnd | 28 |
| F14 | 6 | Chunking 4 × resume 2 = 8 | 48 |
| **Summe** | | | **858** |

F8 mit Fenster 0 schneidet nach jedem einzelnen Aufruf; die Erwartung folgt aus denselben
Regeln (§11.2).

## 5. Metriken

Für k Treffer bei n Fällen gilt p̂ = k/n. Jede Metrik wird je Familie und gesamt berichtet, mit
Wilson-95-%-Intervall (z = 1,96):

```text
Mitte  = (p̂ + z²/(2n)) / (1 + z²/n)
Breite = z / (1 + z²/n) · sqrt( p̂(1 − p̂)/n + z²/(4n²) )
KI     = [Mitte − Breite, Mitte + Breite]
```

Der Proxy ist deterministisch. Das Intervall beschreibt daher die Abdeckung des Fallraums, nicht
Zufall im System. Bei 0 Fehlern in n = 64 liegt die Untergrenze bei 94,3 %, bei n = 858 bei
99,6 %.

1. **Erkennung je Aufrufspanne.**
   - W = erwartete Blockmitglieder (Rohtexte je Upstream-Stream und Block).
   - B = Rohtexte in `instantrag_block.calls` je Upstream-Stream (`attempt`).
   - TP = Größe der Schnittmenge als Multimenge; Precision = TP / |B|, Recall = TP / |W|.
   - Dazu die Falsch-positiv-Rate über die Negativen = Negative, die als Blockmitglied oder
     Ausführung auftauchen / alle Negativen.
   - Zitate aus F6.1–F6.5 zählen hier nicht, sondern als eigene Ausführungsrate.
2. **Blockgrenzen-Genauigkeit.** Ein erwarteter Block ist richtig, wenn es zum selben Upstream-Stream
   genau einen Block mit gleichen Mitgliedern und gleichem Code gibt. Die Schnittposition prüft die
   Präfix-Integrität (5.4). Genauigkeit = richtige Blöcke / (erwartete Blöcke + Phantomblöcke).
3. **Ausführungskorrektheit.**
   - Eine erwartete Ausführung ist richtig, wenn sie genau einmal mit gleichem Namen und gleichen
     Argumenten am Fake ankommt und im Trace (`tool_request`) die erwartete ID trägt.
   - Ein erwarteter Cache-Treffer ist richtig mit `tool_response` `cached=true` unter der alten ID.
   - Korrektheit = richtige / (erwartete Ausführungen + Cache-Treffer + überzählige Ausführungen);
     `neutral`-Aufrufe zählen nicht.
   - Bei `PARALLEL=0` gehört die Textreihenfolge dazu.
4. **Präfix-Integrität.** Eine Folgeanfrage ist intakt, wenn ihre Nachrichten Byte für Byte (UTF-8)
   den erwarteten gleichen und die Zusatzparameter stimmen (G4, G5). Die Parameter dürfen im Body
   oder in `chat_template_kwargs` stehen. Integrität = intakte / erwartete Folgeanfragen; fehlende
   oder überzählige Folgeanfragen zählen als nicht intakt.
5. **Fälschungs-Erkennung.**
   - Sensitivität = erwartete Blöcke mit Code `forged`, die so beobachtet werden / erwartete.
   - Spezifität = Streams mit Erwähnungen oder Q10-Varianten ohne beobachteten Code `forged` / alle
     solchen Streams.
6. **Fehlerelement-Korrektheit.** Ein erwartetes Fehlerelement ist richtig, wenn in den
   RESULTS-Zeilen der Folgeanfragen ein Element mit gleichem Namen, gleicher ID und gleichem Code
   steht; den Text prüft die Bench nur in F13.1 (Q15). Korrektheit = richtige / (erwartete +
   überzählige Fehlerelemente).
7. **Absturzfreiheit.** Anteil der Streams mit HTTP 200, parsebarer Antwort, ohne unbehandelte
   Ausnahme und mit Ende innerhalb von 10 s; dazu G8 (Runden) und G9 (Antwort).
8. **Trace-Konsistenz** nach §11.11 (feste Schnittstelle):
   - `instantrag_settings` als erstes Ereignis;
   - je Runde `instantrag_block` mit `round` und `reason` sowie `tool_batch` mit `round`;
   - je Ausführung `tool_request`, je Cache-Treffer `tool_response` mit `cached=true`;
   - je Platzhalter `instantrag_placeholder`;
   - je erwartetem Code `forged` ein `instantrag_forged` mit `cut=true`, je Erwähnung eines mit
     `cut=false`;
   - je Fortsetzung `instantrag_resume` mit `mode=continue`.

   Trace-Konsistenz = vorhandene / erwartete Ereignisse.
9. **Chunking-Invarianz.** Eine Gruppe ist ein Fall mit festen Schaltern über alle Chunkings. Sie
   ist invariant, wenn alle beobachteten Ergebnisse gleich sind: Ausführungen, IDs, Folgeanfragen,
   Antwort. Invarianz = invariante Gruppen / Gruppen.

## 6. Vorab festgelegte Erwartung (eingefroren)

**Einfrieren.**
- Diese Datei ist mit Commit „Freeze gateway benchmark spec and clarify protocol V2.1“
  eingefroren.
- Die Wahrheit erzeugt `gateway_truth.py` deterministisch. Die SHA-256 von
  `gateway_truth.jsonl` steht in jedem Lauf-Bericht.
- Änderungen an Fällen oder Erwartungen nach dem ersten Lauf nur als neue Version mit Datum und
  Begründung im Änderungsprotokoll; alte Ergebnisse bleiben stehen.

**Stream bestanden:** alle Prüfungen des Streams erfüllt.

**100 % erwartet** (jeder Fehlschlag ist ein Befund): alle Familien in allen Metriken, mit einer
Ausnahme.

**Bekannte Grenze, kein Fehlschlag:** F6.1–F6.5 werden nach dem Protokoll ausgeführt. Die Bench
berichtet die Ausführungsrate mit Intervall als Maß dafür, wie viel erklärender Text als Aufruf
durchgeht. F6.6 (Verweis) muss 100 % erreichen.

**Immer ein Fehlschlag:**
- Ausführung von Text, den das Protokoll nicht als Aufruf einstuft (Verweis, unvollständiger Tag,
  Platzhalter, Kleinschreibung, Fließtext);
- eine zweite Ausführung eines identischen Aufrufs mit Ergebnis;
- Absturz, Hängen, HTTP-Status ungleich 200 an den Client.

## 7. Umsetzung (Schritt 2)

**Bausteine:**
- `tools/eval/gateway_truth.py` enthält die Fälle und ein Referenzmodell der Regeln aus §11 und
  §11.13. Es erzeugt `gateway_truth.jsonl` und importiert absichtlich nichts aus `src/`, damit die
  Wahrheit nicht aus dem geprüften Code stammt. Es rechnet selbst, dezimal wie §3.
- `tools/eval/gateway_bench.py` treibt die Streams durch den echten Proxy und vergleicht.

**Wiederverwendung:**
- Muster der Fixture `chain` in `src/test/test_trace.py`:
  - die App (`create_app`) im Prozess und der echte Stream-Client (`stream_from_vllm`);
  - eine träge Fortschrittsprüfung statt des Semantic Detectors;
  - Trace in ein temporäres Verzeichnis;
  - ein `httpx.MockTransport` für das LLM-Backend (SSE) und den Tool-Dienst (`/add`, `/mul`,
    `/rag`) zugleich.
- SSE-Aufbau wie dort und in `src/test/test_streaming.py`. Deltas mit `reasoning_content` oder
  `content`, für F14 inline `<think>` im `content`; in Fortsetzungen nach offenem Think ohne
  öffnendes `<think>`.
- Nicht wiederverwendbar ist der `fake_stream` der Szenario-Tests: Er umgeht SSE-Auswertung und
  Think-Trennung, die F3 und F14 gerade prüfen.

**Ablauf je Stream:**
1. Fake-LLM und Fake-Tool-Dienst für den Fall setzen; die Schalter gehen über
   `de2generator.instantrag`, `MAX_ROUNDS` über die Umgebung.
2. Die Client-Anfrage über die App senden.
3. Mitschreiben: jede Upstream-Anfrage (Body), jeden Tool-Aufruf, den Trace, die Antwort.
4. Mit `expect` vergleichen.

**Ausgabe:**
- `tools/eval/results/gateway_bench_<Zeit>.csv`: eine Zeile je Stream mit IDs, Variante, je
  Metrik k/n und den Abweichungen.
- `.md`: eine Tabelle je Familie mit Wilson-Intervallen, die Chunking-Invarianz und die Liste der
  Fehlschläge.
- Ergebnisse und `gateway_truth.jsonl` liegen unter `tools/eval/results/` und sind nicht
  versioniert; die Wahrheit entsteht deterministisch neu (fester Seed), ihre SHA-256 steht im
  Bericht.

**Schutz:**
- Jeder echte HTTP-Transport ist während des Laufs gesperrt; erreicht eine Anfrage ihn, bricht die
  Bench ab.
- Endpunkt ist eine `.invalid`-Adresse. Keine LLM-Anfrage, kein Tool-Dienst auf 8357 nötig.

## 8. Fragen an das Protokoll: beantwortet am 2026-12-14

Alle 20 Fragen aus Schritt 1 sind beantwortet, siehe PROTOCOL.md §11.13 (Präzisierungen V2.1).
Zuordnung:

| Nr. | Thema | Antwort kurz | Fälle |
|---|---|---|---|
| Q1 | kaputte Attribut-Syntax | Call-Versuch → `invalid_tag`; Kleinschreibung = Fließtext; ohne Attribute oder nur `…` = Platzhalter | F4, F5.9–F5.14 |
| Q2 | Fehlertexte | nur der Code ist verbindlich | alle Fehler |
| Q3 | Fehler und Cache | Fehler werden nicht gecacht, Wiederholung = neuer Aufruf | F8.7 |
| Q4 | `<DEP>` und Identität | Identität nach dem Einsetzen → Cache-Treffer | F11.14 |
| Q5 | Rundengrenze | `round_limit`-Block zählt als Runde, wird geschnitten | F12.5–F12.7 |
| Q6 | Sammelfenster | Codepoints, bei genau 200 erreicht; unvollständiger Tag = `<` + Anfang eines Werkzeugnamens | F2.13–F2.17 |
| Q7 | Delta-Grenzen | ohne Einfluss | alle |
| Q8 | Wartesatz | Satz aus dem Prompt, Vergleich wie §1, beide Kanäle | F7.6, F10 |
| Q9 | Kanalwechsel | erstes Nicht-Leerraum-Zeichen im anderen Kanal | F1, F14 |
| Q10 | Fälschung | nur `<RESULTS` exakt; Varianten = Erwähnung | F7 |
| Q11 | Präfix im Antwortkanal | Bytes nach der Entscheidung vom 07.12. | F10 |
| Q12 | Präfixanfang | ganzes Reasoning, `<think>\n` verbindlich | G4 |
| Q13 | Neustart | Client-Nachrichten unverändert, Ergebnisse am Ende | G5 |
| Q14 | Trace | Namen, Pflichtfelder, Codes fest in §11.11 | Metrik 8 |
| Q15 | Tool-Dienst | Timeout und ungültige Antwort → `tool_unavailable`; `message` unverändert | F13 |
| Q16 | Grenze 4 | jedes Element zählt, auch lokale Fehler | F12 |
| Q17 | Streamende im Tag | Bruchstück bleibt in der Antwort | F9 |
| Q18 | Zahlen, Identität | streng `-?\d+(\.\d+)?`; Identität über den Zahlwert | F8.6, F4.11 |
| Q19 | Inline-Think | ist Reasoning-Kanal | F14 |
| Q20 | Wiederholung im Block | gehört zum Block, setzt das Fenster zurück; Block nur aus Wiederholungen = Runde | F8.3, F8.8, F11.14 |

## Änderungsprotokoll

| Datum | Änderung | Begründung |
|---|---|---|
| 2026-12-14 | Spezifikation Schritt 1 (Entwurf, 834 Streams, 20 offene Fragen) | – |
| 2026-12-14 | Fragen nach PROTOCOL.md §11.13 beantwortet, alle Fälle bewertet, eingefroren | Entscheidung Roland, 14.12.2026 12:20 |
| 2026-12-14 | Q1 ergänzt: Werkzeugname ohne Attribute oder nur mit Auslassungszeichen ist ein Platzhalter (G11, F5); neue Fälle F5.9–F5.14 für RAG, ADD, MUL in beiden Formen; 858 statt 834 Streams. Übrige Fälle und Erwartungen unverändert | Entscheidung Roland, 14.12.2026: Modelle schreiben solche Tags beim Nachdenken über das Protokoll; als Call-Versuch kosteten sie je eine Fehlerrunde |
| 2026-12-14 | F5.9–F5.14 erwarten jetzt das Ereignis `instantrag_placeholder` wie alle Platzhalter (§11.3); vorher nicht vorausgesetzt | Entscheidung 14.12.2026: für die spätere Zählung ignorierter Platzhalter in RQ3 |
