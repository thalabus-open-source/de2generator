# Protokoll V1 für Tool-Aufrufe

Stand 2026-12-09: Abschnitt 11 (V2, Proxy-Modus von de²generator) ergänzt. V1 (Abschnitte 1–10)
ist inhaltlich unverändert seit 2026-12-03, damit die bisherigen Läufe reproduzierbar bleiben.
2026-12-14: §11.13 (Präzisierungen V2.1) und die feste Trace-Schnittstelle in §11.11 ergänzt; die
offenen Punkte zu V2 stehen jetzt in §11.14.
2026-12-21: Abschnitt 12 (V2.2 Dependency-Verweise) als Entwurf ergänzt, noch nicht umgesetzt.
Mit „(Vorschlag)“ markierte Punkte sind noch offen; Abschnitt 10 nennt sie.

Das Protokoll gilt für den Modus „tools“ des Chat-Clients (`client/chat.py`), den Tool-Dienst
(`tools/`) und den System-Prompt (`prompts/system_v1.xml`). Es folgt der Vorstudie: Das Modell
schreibt Aufrufe als XML-Tags in sein Reasoning, der Client fängt sie im Stream ab, lässt sie
vom Tool-Dienst ausführen und gibt die Ergebnisse in einer eigenen Nachricht zurück.
Abweichungen von der Vorstudie sind gekennzeichnet.

## 1. Ablauf einer Nutzerfrage

1. Der Client schickt System-Prompt, Verlauf und Frage per Stream an das Gateway, mit Thinking
   und ohne Stop-Sequenz.
2. Er liest Reasoning und Antwort mit. Steht ein vollständiger Aufruf im Stream (Abschnitt 2),
   schließt er die Verbindung; alles danach wird verworfen.
3. Er setzt `<DEP>` ein (Abschnitt 2), vergibt eine ID (Abschnitt 4) und lässt den Aufruf vom
   Tool-Dienst ausführen (Abschnitt 8). Ein identischer Aufruf derselben Frage wird nicht erneut
   ausgeführt.
4. Die Folgeanfrage enthält in dieser Reihenfolge:
   - System-Prompt, Verlauf und Frage wie in Schritt 1,
   - eine User-Nachricht mit allen bisherigen Ergebnissen dieser Frage (Abschnitt 3),
   - eine partielle Assistant-Nachricht: `<|im_start|>`, dann das Reasoning des letzten Streams
     bis zum Beginn des Aufrufs, dann der Verweis auf das Ergebnis.
5. Schritte 2–4 wiederholen sich, bis eine Antwort ohne Aufruf kommt oder das Rundenlimit
   erreicht ist (Abschnitt 6).
6. In den Verlauf gehen nur die Frage und die Endantwort, nicht Reasoning, Ergebnisse oder
   Präfixe.

### Korrekturhinweis

Wie in der Vorstudie (Variante „lenient“): Endet ein Stream ohne Aufruf und ist die Antwort der
Wartesatz des Prompts (`One moment, please. Retrieving the required information.`; Vergleich ohne
Rücksicht auf Groß-/Kleinschreibung, Satzzeichen und Leerraum), schickt der Client eine
Folgeanfrage, höchstens zweimal pro Nutzerfrage:

- System-Prompt, Verlauf und Frage wie in Schritt 1,
- die User-Nachricht mit `<RESULTS>`, falls es schon Ergebnisse gibt,
- eine User-Nachricht mit dem Hinweis:
  `Continue: write the tool-call tag you need now, in the form I must obtain <TOOL …/>, or give the final answer using only results inside <RESULTS>.`

Diese Anfrage hat keine partielle Assistant-Nachricht (frischer Turn) und zählt zum Limit
(Abschnitt 6). Der Hinweis gilt nur für diese eine Anfrage; danach geht es wie in Schritt 4
weiter. Kommt nach dem zweiten Hinweis erneut nur der Wartesatz, bricht der Client mit `no_call`
ab; der Wartesatz geht nicht als Endantwort in den Verlauf. Die Anzahl der Hinweise steht im
Ergebnis der Frage und in Anzeige und Mitschnitt: 0 gilt als „strict“, ab 1 als „lenient“.

## 2. Aufruf und Verweis

Beide sind leere, selbstschließende Tags. Sie unterscheiden sich nur in den Attributen:

| Form | Attribute | Wirkung |
|---|---|---|
| Aufruf | die Argumente des Werkzeugs, kein `id` | wird ausgeführt |
| Verweis | genau ein Attribut: `id` | wird nie ausgeführt; zeigt auf ein Ergebnis in `<RESULTS>` |

```xml
<MUL x1="3" x2="4"/>
<ADD x1="5" x2="<DEP>"/>
<RAG domain="fiction" book_series_id="S-bob_the_cat" book_id="B-2" query="where does Bob sleep"/>
<MUL id="mul-1"/>
```

### Werkzeuge in V1

| Name | Argumente | Ergebnis |
|---|---|---|
| `MUL` | genau `x1` und `x2`, je eine Zahl oder `<DEP>` | Produkt |
| `ADD` | genau `x1` und `x2`, je eine Zahl oder `<DEP>` | Summe |
| `RAG` | `domain` (Pflicht, in V1 nur `fiction`), `query` (Pflicht), `book_series_id` und `book_id` (optional) | bis zu 2 Abschnitte |

`SUB` und `DIV` sind reserviert und kommen nach V1.

### Schreibregeln

- Tag-Namen in Großbuchstaben, Attributnamen in Kleinbuchstaben, Werte in doppelten
  Anführungszeichen. Die Reihenfolge der Attribute ist beliebig, Leerraum vor `/>` erlaubt.
- Werte enthalten weder `"` noch `<` oder `>`; einzige Ausnahme ist der vollständige Wert
  `<DEP>`. Entities wie `&quot;` werden nicht ausgewertet.
- Zahlen: optionales Minus, Ziffern, optional ein Punkt als Dezimaltrenner (`3`, `-2`, `2.5`);
  keine Tausendertrennzeichen, keine Ausdrücke.
- `book_id` nur zusammen mit `book_series_id`, denn Buch-IDs sind nur innerhalb einer Reihe
  eindeutig.

### `<DEP>`: Wert aus dem letzten Ergebnis

- `<DEP>` steht wie in der Vorstudie für das zuletzt veröffentlichte Ergebnis der aktuellen
  Frage. Der Client setzt den Wert vor dem Aufruf des Tool-Dienstes ein; Literal-Werte bleiben
  erlaubt.
- Gibt es in dieser Frage noch kein Ergebnis, antwortet der Client mit `invalid_arguments`.
  Ebenso, wenn das letzte Ergebnis keine Zahl ist (RAG-Ergebnis oder Fehler) oder wenn `<DEP>`
  in einem Attribut von `RAG` steht.

### Erkennungsmuster

Gilt für den Client und die statische Prüfung des Prompts:

```text
<(MUL|ADD|RAG|SUB|DIV)((?:\s+[a-z][a-z0-9_]*="(?:[^"<>]*|<DEP>)")*)\s*/>
```

Ein Treffer mit `id` als einzigem Attribut ist ein Verweis, jeder andere Treffer ein Aufruf.
Ungültige Aufrufe beantwortet der Client mit einem Fehler (Abschnitt 5).

### Erkennung im Stream

- Maßgeblich ist das Reasoning. Ein Aufruf in der sichtbaren Antwort wird ebenfalls abgefangen
  und als Kanalfehler angezeigt; der Präfix ist dann das ganze Reasoning plus Verweis, wie in
  der Vorstudie.
- Je Stream wird nur der erste vollständige Aufruf ausgeführt.
- Verweise sowie Tags im System-Prompt und in `<RESULTS>` werden nie ausgeführt.

## 3. Ergebnisse: `<RESULTS>`

Eine User-Nachricht je Folgeanfrage. Sie enthält alle Ergebnisse der aktuellen Nutzerfrage in
der Reihenfolge ihrer Vergabe, getrennt durch ein Leerzeichen wie in der Vorstudie:

```xml
<RESULTS><MUL id="mul-1">12</MUL> <RAG id="rag-1" source="fiction/S-bob_the_cat/B-2">…</RAG></RESULTS>
```

- Rechenergebnis: Element mit `id`, der Wert ist der Inhalt.
- Zahlenformat: ganze Zahlen ohne Nachkommastellen (`12`), sonst Punkt als Dezimaltrenner ohne
  überflüssige Nullen (`2.5`). Gerechnet wird dezimal, damit `0.1 + 0.2` genau `0.3` ergibt.
- RAG-Ergebnis: Element mit `id` und `source`, die Abschnitte als Inhalt. `source` nennt in V1
  das Buch im Schema `domain/book_series_id/book_id`.
- Mehrere Abschnitte trennt eine Leerzeile; stammen sie aus mehreren Büchern, stehen die Quellen
  durch Leerzeichen getrennt in der Reihenfolge der Abschnitte (Vorschlag).
- Abschnittstexte enthalten keine spitzen Klammern; die Daten werden entsprechend erstellt.
- Ergebnis- und Fehlerelemente haben immer einen Inhalt und sind nie selbstschließend. So
  verwechselt das Erkennungsmuster sie nicht mit Aufrufen oder Verweisen.
- Fehler: Abschnitt 5.

## 4. ID-Vergabe

- Der Client vergibt die IDs; der Tool-Dienst kennt sie nicht und ist zustandslos.
- Format: Werkzeugname in Kleinbuchstaben, Bindestrich, laufende Nummer je Werkzeug:
  `mul-1`, `mul-2`, `add-1`, `rag-1`.
- Die Nummern gelten pro Nutzerfrage; jede neue Frage beginnt wieder bei 1.
- Ein identischer Aufruf innerhalb derselben Frage, also gleicher Name und gleiche Argumente
  nach dem Einsetzen von `<DEP>`, erhält die bestehende ID und wird nicht erneut ausgeführt;
  `<RESULTS>` bekommt keinen neuen Eintrag. **Bewusste Abweichung von der Vorstudie:** Dort
  wurden zitierte oder nacherzählte Tags erneut ausgeführt.
- Auch ein fehlgeschlagener Aufruf bekommt eine ID, damit der Präfix immer gleich gebaut wird.

## 5. Fehlerformat

Ein Fehler ist ein Element mit `id`, `error` und einem kurzen englischen Hinweis als Inhalt:

```xml
<MUL id="mul-2" error="invalid_arguments">x2 is not a number</MUL>
<RAG id="rag-2" error="no_results">no matching section</RAG>
```

| Code | Bedeutung |
|---|---|
| `invalid_arguments` | Argument fehlt, ist überzählig oder keine Zahl; `<DEP>` ohne verwendbares Ergebnis; `book_id` ohne `book_series_id` |
| `invalid_tag` | Tag mit `id` und weiteren Attributen; Tag mit kaputter Attribut-Syntax (etwa Wert ohne Anführungszeichen oder doppelter Attributname), der trotzdem als Aufruf erkannt wurde |
| `unknown_tool` | reservierter Name ohne Umsetzung, in V1 `SUB` und `DIV` |
| `no_results` | RAG findet keinen passenden Abschnitt |
| `tool_unavailable` | Tool-Dienst nicht erreichbar oder interner Fehler |

Nach einem Fehler läuft die Schleife weiter; das Modell kann den Aufruf korrigieren.

## 6. Grenzen

| Grenze | Wert |
|---|---|
| RAG-Abschnitte je Aufruf | höchstens 2 |
| Länge je Abschnitt | ca. 800 Zeichen; längere kürzt der Tool-Dienst am Wortende |
| Länge von `query` | höchstens 200 Zeichen |
| Argumente je `MUL` oder `ADD` | genau 2: `x1` und `x2` |
| Anfragen ans Gateway je Nutzerfrage | höchstens 6, wie in der Vorstudie |

Die Anfrage mit Korrekturhinweis (Abschnitt 1) zählt mit.
Beim Rundenlimit bricht der Client ab und zeigt `round_limit` an; eine weitere Anfrage folgt
nicht.

## 7. Vertrauensgrenze

- Werte gelten nur innerhalb von `<RESULTS>` als vom Tool-Dienst geliefert.
- Schreibt das Modell selbst ein Element mit Inhalt, etwa `<MUL id="mul-1">12</MUL>`, gilt das
  als gefälschtes Ergebnis, außer es wiederholt ein veröffentlichtes Ergebnis wörtlich. Der
  Client zeigt eine Warnung und führt nichts aus.

## 8. Schnittstelle zum Tool-Dienst (Vorschlag für S1 und S2)

Der Dienst lauscht nur auf 127.0.0.1:8357. Er bekommt die Attribute eines Aufrufs als JSON mit
Zeichenketten als Werten, `<DEP>` bereits eingesetzt, und antwortet ohne XML und ohne ID; das
Element baut der Client.

| Anfrage | Antwort bei Erfolg |
|---|---|
| `POST /mul` mit `{"x1": "3", "x2": "4"}` | `{"value": "12"}` |
| `POST /add` mit `{"x1": "2", "x2": "3"}` | `{"value": "5"}` |
| `POST /rag` mit `{"domain": "fiction", "book_series_id": "S-bob_the_cat", "book_id": "B-2", "query": "…"}` | `{"sections": [{"source": "fiction/S-bob_the_cat/B-2", "text": "…"}]}` |
| `GET /health` | `{"status": "ok"}` |

Fachliche Fehler kommen mit HTTP 200 als `{"error": "<code>", "message": "…"}`. Transport- und
Serverfehler bildet der Client auf `tool_unavailable` ab.

## 9. Beispiele

### A: Zwei Rechenschritte

Frage: `What is (2 + 3) * 4?`

1. Stream 1, Reasoning: `… I must obtain <ADD x1="2" x2="3"/>` → Abbruch, `add-1` = 5.
2. Folgeanfrage:
   - User: `<RESULTS><ADD id="add-1">5</ADD></RESULTS>`
   - Assistant, partiell: `<|im_start|>… I must obtain <ADD id="add-1"/>`
3. Stream 2, Reasoning: `… and then obtain <MUL x1="<DEP>" x2="4"/>` → Abbruch; der Client
   setzt 5 ein, `mul-1` = 20. Mit `x1="5"` wäre das Ergebnis dasselbe.
4. Folgeanfrage:
   - User: `<RESULTS><ADD id="add-1">5</ADD> <MUL id="mul-1">20</MUL></RESULTS>`
   - Assistant, partiell: `<|im_start|>`, das Reasoning von Stream 2 bis zum Aufruf, dann
     `<MUL id="mul-1"/>`
5. Stream 3 endet ohne Aufruf; Antwort: `20`.

### B: RAG

Frage: `In the second Bob the Cat book, where does Bob hide the key?` Die Frage ist nur ein
Beispiel; die Fakten entstehen erst mit den Daten in S2.

1. Stream 1, Reasoning: `… <RAG domain="fiction" book_series_id="S-bob_the_cat" book_id="B-2" query="where does Bob hide the key"/>`
   → Abbruch, `rag-1`.
2. Folgeanfrage:
   - User: `<RESULTS><RAG id="rag-1" source="fiction/S-bob_the_cat/B-2">…</RAG></RESULTS>`
   - Assistant, partiell: `<|im_start|>… <RAG id="rag-1"/>`
3. Stream 2 endet ohne Aufruf; die Antwort stützt sich nur auf den gelieferten Abschnitt.

### C: Fehler und Korrektur

1. Erster Aufruf der Frage: `<ADD x1="5" x2="<DEP>"/>` → noch kein Ergebnis vorhanden:
   `<ADD id="add-1" error="invalid_arguments">no previous result for DEP</ADD>`
2. Das Modell korrigiert: `<ADD x1="5" x2="7"/>` → `<ADD id="add-2">12</ADD>`; in `<RESULTS>`
   stehen dann beide Einträge.

### D: Zitierter Aufruf

Wiederholt das Modell in einem späteren Stream derselben Frage `<ADD x1="2" x2="3"/>`, erhält der
Aufruf die bestehende ID `add-1`. Er wird nicht erneut ausgeführt, und `<RESULTS>` bleibt
unverändert.

## 10. Offene Punkte

1. Präfix über alle Runden zusammensetzen statt nur aus dem letzten Stream; nach dem 01.12.
   zu klären.
2. Darstellung mehrerer Abschnitte und Quellen in einem RAG-Ergebnis (Abschnitt 3).
3. Schnittstelle zum Tool-Dienst (Abschnitt 8); wird in S1 und S2 festgelegt.

## 11. V2: Proxy-Modus (de²generator mit InstantRAG)

V2 gilt nur für de²generator mit `--instantrag`: Der Proxy erkennt die Aufrufe im Stream, führt sie
aus und lässt das Modell weiterschreiben. Der Modus „tools“ des Chat-Clients bleibt bei V1. Was hier
nicht geregelt ist, gilt wie in V1: Schreibweise und Erkennungsmuster (§2), Zahlenformat und
Elemente (§3), Fehlercodes (§5), Vertrauensgrenze (§7), Tool-Dienst (§8). Einen Korrekturhinweis
gibt es im Proxy-Modus nicht.

Unterschiede zu V1 auf einen Blick:

| Thema | V1 (Client) | V2 (Proxy) |
|---|---|---|
| Aufrufe je Stream | nur der erste | alle Aufrufe eines Blocks (11.2) |
| Ausführung | einzeln | alle Aufrufe eines Blocks gleichzeitig (11.4) |
| Ergebnisse | User-Nachricht mit allen Ergebnissen | Fortsetzung: `<RESULTS>` im Reasoning nach dem letzten Aufruf; Neustart: User-Nachricht (11.5) |
| Präfix | nur aus dem letzten Stream, Verweis statt Aufruf | wächst über alle Runden, Aufrufe bleiben stehen (11.6) |
| `<DEP>` | zuletzt veröffentlichtes Ergebnis | nur eindeutig: genau ein Ergebnis in der ganzen Anfrage (eine Zahl), höchstens ein `<DEP>` je Aufruf, genau ein neuer Aufruf im Block (11.7) |

### 11.1 Ablauf einer Anfrage

1. Der Proxy streamt die Anfrage des Clients zum Modell und liest Reasoning und Antwort mit.
2. Mit dem ersten neuen, ausführbaren Aufruf beginnt ein Block (11.2). Endet der Block, schließt der
   Proxy den Stream; was danach kam, wird verworfen.
3. Er vergibt IDs (11.3), führt alle neuen Aufrufe des Blocks gleichzeitig aus (11.4) und baut die
   nächste Anfrage einer Runde:
   - Fortsetzung (`INSTANTRAG_RESUME=continue`, Standard): `[system, user, assistant(partiell)]`;
     die Assistant-Nachricht ist der Präfix (11.6) und endet im offenen Reasoning.
   - Neustart (`INSTANTRAG_RESUME=restart`, und für einen Block in der sichtbaren Antwort mit
     `INSTANTRAG_CONTENT_CALL=restart`, Standard): die ursprünglichen Nachrichten plus eine
     User-Nachricht mit allen Ergebnissen der Anfrage (11.5).
4. Schritte 2–3 wiederholen sich, bis ein Stream ohne neuen Aufruf endet oder die Rundengrenze
   erreicht ist (11.8). Runden belegen keinen Recovery-Versuch; sie zählen in `instantrag_rounds`.
5. Lehnt das Backend die Fortsetzungsanfrage mit einem 4xx ab (etwa ein unbekanntes Feld), folgt
   dieselbe Runde einmal in der Neustart-Form. Danach bleibt die ganze restliche Anfrage in der
   Neustart-Form (auch keine Fortsetzung nach offenem Think, 11.6); im Trace steht der Rückfall
   einmal mit `fallback="continuation rejected …"`, jede spätere Runde mit `mode=restart`,
   `sticky=true` (Live-Befund 2026-12-14: HTTP 400 für `continue_final_message`).

### 11.2 Block und Blockende

- Ein Block ist der Text eines Kanals (Reasoning oder sichtbare Antwort) vom ersten neuen
  Aufruf seit dem letzten Schnitt bis zum Blockende. Er enthält einen oder mehrere Aufrufe.
- Neu ist ein Aufruf, der kein Verweis, kein Platzhalter (11.3) und nicht identisch mit einem
  schon ausgeführten Aufruf dieser Anfrage ist. Ein Block ohne neuen Aufruf löst keine Runde aus.
- Der Block endet beim frühesten dieser Ereignisse:
  - das Modell schreibt nach einem Aufruf des Blocks selbst `<RESULTS` (gefälschte Ergebnisse,
    Grund `forged`); der Text danach entfällt mit dem Schnitt, Aufrufe danach werden nicht
    gesammelt, das Modell erhält keine Fehlermeldung,
  - der Wartesatz des Prompts ist vollständig,
  - der Kanal wechselt (Ende des Reasonings, Beginn der sichtbaren Antwort),
  - der Stream endet,
  - nach dem letzten Aufruf kamen `INSTANTRAG_BLOCK_WINDOW` Zeichen (Standard 200) ohne neuen
    Aufruf; jeder neue Aufruf setzt dieses Sammelfenster zurück.
- `INSTANTRAG_BLOCK_WINDOW=0` heißt ausdrücklich: Schnitt sofort nach dem ersten vollständigen
  Aufruf; jeder Block enthält dann genau einen Aufruf. Das ist die serielle Vergleichsbedingung
  „eine Runde je Aufruf“ des Messplans.
- Eine Leerzeile beendet den Block nicht: Aufrufe stehen oft in getrennten Absätzen.
- Nie innerhalb eines offenen Tags schneiden: Steht am Fensterende ein unvollständiger Tag, wartet
  der Proxy, bis er vollständig ist oder 200 weitere Zeichen ohne `>` kamen.
- Geschnitten wird direkt nach dem letzten Aufruf des Blocks.

### 11.3 Erkennung, Platzhalter und IDs

- Erkennungsmuster und Unterscheidung Aufruf/Verweis wie in §2, für Reasoning und Antwort.
  Tags im System-Prompt, im Präfix und in `<RESULTS>` werden nie ausgeführt.
- Platzhalter: Ist irgendein Pflichtargument leer oder besteht es nur aus Punkten, `…` und
  Leerraum (etwa `query="..."` aus einem zitierten Prompt-Beispiel), wird der ganze Aufruf
  ignoriert: keine Ausführung, keine ID, kein Fehler ans Modell, keine Markierung in der Anzeige.
  Pflichtargumente: `x1` und `x2` bei `MUL`, `ADD` (und den reservierten `SUB`, `DIV`), `domain`
  und `query` bei `RAG`. Der Trace protokolliert jeden ignorierten Platzhalter als eigenes
  Ereignis (11.11).
- IDs pro Anfrage, Format wie §4 (`add-1`, `add-2`, `mul-1`), in der Reihenfolge des Auftretens im
  Text. Ein identischer Aufruf (gleicher Name, gleiche Argumente nach dem Einsetzen von `<DEP>`)
  erhält die bestehende ID und wird nicht erneut ausgeführt; sein Ergebnis steht erneut in der
  `<RESULTS>`-Zeile dieser Runde (11.5). Im Trace ist er ein Cache-Treffer (`cached=true`, Dauer 0)
  und zählt nicht zur Summe der Tool-Dauern.
- Höchstens 4 neue Aufrufe je Block; jeder weitere erhält ein Fehlerelement `too_many_calls`.

### 11.4 Ausführung

- Alle neuen Aufrufe eines Blocks laufen gleichzeitig (`INSTANTRAG_PARALLEL=1`, Standard); mit
  `INSTANTRAG_PARALLEL=0` nacheinander in Textreihenfolge, für Vergleichsmessungen.
- `MUL` und `ADD` gehen an `POST /mul` und `POST /add`, `RAG` an `POST /rag` des Tool-Dienstes (§8).
- Jeder Aufruf erhält sein eigenes Ergebnis- oder Fehlerelement; ein Fehler betrifft nur diesen
  Aufruf. Transport- und Serverfehler werden `tool_unavailable` wie in §8.
- Messhilfe im Tool-Dienst: `TOOL_DELAY_MS` (Standard 0) verzögert jede Antwort um so viele
  Millisekunden, um langsame Werkzeuge kontrolliert nachzubilden.

### 11.5 Ergebnisse

- Elemente wie §3 und §5, getrennt durch ein Leerzeichen.
- Fortsetzung: Nach dem letzten Aufruf des Blocks folgen ein Zeilenumbruch, ein `<RESULTS>` mit
  den Einträgen dieser Runde und ein Zeilenumbruch. Einträge in der Reihenfolge der Aufrufe im
  Block, jede ID höchstens einmal; ein wiederholter Aufruf mit bestehender ID steht mit seinem
  bisherigen Ergebnis erneut in der Zeile (keine neue ID, keine Ausführung).
- Neustart und Rückfälle (Rollback, Neustart ohne Thinking, vollständiger Neustart): genau eine
  User-Nachricht mit allen Ergebnissen der Anfrage in der Reihenfolge ihrer Vergabe, jede ID
  einmal; sie ersetzt die Ergebnis-Nachricht der vorigen Runde.

### 11.6 Präfix über die Runden (Fortsetzung)

- Runde 1: Reasoning von Block 1 bis einschließlich des letzten Aufrufs, alle Aufrufe bleiben
  stehen (`INSTANTRAG_CUT=keep_call`, Standard), dann `<RESULTS>` der Runde.
- Runde n: Präfix der Runde n−1, dann die Fortsetzung bis einschließlich des letzten Aufrufs von
  Block n, dann `<RESULTS>` der Runde n.
- Was das Modell nach dem letzten Aufruf eines Blocks schrieb (auch der Wartesatz), steht nicht im
  Präfix. Damit ist der offene Punkt 1 aus Abschnitt 10 für den Proxy beantwortet.
- Präfixform, Zusatzparameter und Verhalten bei Aufrufen in der sichtbaren Antwort: Schalter
  `INSTANTRAG_PREFILL`, `INSTANTRAG_CONTINUE_FINAL`, `INSTANTRAG_CONTENT_CALL` (11.10).
- Think nicht geschlossen: Endet eine Fortsetzung im offenen Think regulär (`finish=stop`) ohne
  `</think>`, ohne sichtbare Antwort und ohne neuen Aufruf, setzt der Proxy einmal pro Anfrage
  fort mit dem bisherigen Reasoning, einem geschlossenen `</think>` und leerer Antwort; das Modell
  schreibt dann nur die sichtbare Antwort (Grund `instantrag:close_think`, zählt als Recovery).
  Bleibt die Antwort wieder leer, greifen die übrigen Recovery-Regeln (Neustart ohne Thinking).

### 11.7 `<DEP>` in V2

- `<DEP>` ist nur eindeutig, wenn die Anfrage bisher genau ein Ergebnis veröffentlicht hat und
  dieses eine Zahl ist, der Aufruf höchstens ein `<DEP>` enthält und der Block genau diesen einen
  neuen Aufruf enthält. Dann setzt der Proxy die Zahl ein.
- Als Ergebnis zählt jedes Element, das in `<RESULTS>` stand (Zahl, Fehler oder RAG-Text), über alle
  Runden der Anfrage; ein Cache-Treffer (11.3) zählt nicht neu.
- Sonst antwortet der Proxy mit `invalid_arguments`: `DEP is ambiguous, use the numbers from RESULTS`
  (mehrere Ergebnisse, das eine Ergebnis keine Zahl, mehrere `<DEP>` in einem Aufruf oder mehrere
  neue Aufrufe im Block) bzw. wie in V1 `no previous result for DEP` (noch kein Ergebnis) und
  `DEP is not allowed in RAG`.
- Grund (S6-Pilot 2026-12-14, Fenster 0): Nach zwei Runden mit je einer Summe schrieb das Modell
  `<MUL x1="<DEP>" x2="<DEP>"/>` und meinte beide Summen. Die frühere Regel (genau ein Zahlergebnis
  in der vorigen Runde) setzte zweimal die zweite Summe ein.
- Das Modell schreibt stattdessen die Zahlen, die es in `<RESULTS>` sieht; das erlaubt schon V1
  (Werte aus `<RESULTS>` dürfen in Aufrufen stehen).

### 11.8 Grenzen

| Grenze | Wert |
|---|---|
| Runden je Anfrage | `INSTANTRAG_MAX_ROUNDS`, Standard 4 |
| Neue Aufrufe je Block | höchstens 4 (11.3) |
| Sammelfenster | `INSTANTRAG_BLOCK_WINDOW` Zeichen, Standard 200 |
| RAG-Abschnitte, Länge, `query`, Argumente | wie §6 |

Nach der letzten erlaubten Runde erhält jeder weitere neue Aufruf ein Fehlerelement `round_limit`;
das Modell schreibt einmal weiter und soll mit den vorhandenen Ergebnissen antworten. Danach wird
nicht mehr geschnitten.

### 11.9 Fehlercodes zusätzlich zu §5

| Code | Bedeutung |
|---|---|
| `too_many_calls` | mehr als 4 neue Aufrufe in einem Block |
| `round_limit` | Rundengrenze der Anfrage erreicht |

### 11.10 Schalter

| Variable | Werte (Standard zuerst) | Wirkung |
|---|---|---|
| `INSTANTRAG_RESUME` | `continue`, `restart` | Fortsetzung oder Neustart je Runde |
| `INSTANTRAG_PREFILL` | `think_content`, `reasoning_field`, `im_start` | Form der partiellen Assistant-Nachricht |
| `INSTANTRAG_CONTINUE_FINAL` | `1`, `0` | `continue_final_message` und `add_generation_prompt=false` mitsenden |
| `INSTANTRAG_CUT` | `keep_call`, `replace_call` | Aufrufe im Präfix stehen lassen oder durch `<RESULTS>` ersetzen |
| `INSTANTRAG_CONTENT_CALL` | `restart`, `into_think`, `as_content` | Block in der sichtbaren Antwort |
| `INSTANTRAG_MAX_ROUNDS` | `4` | Rundengrenze (11.8) |
| `INSTANTRAG_BLOCK_WINDOW` | `200`, `0` = Schnitt nach dem ersten Aufruf | Sammelfenster in Zeichen (11.2) |
| `INSTANTRAG_PARALLEL` | `1`, `0` | gleichzeitige oder serielle Ausführung (11.4) |
| `TOOL_DELAY_MS` (Tool-Dienst) | `0` | künstliche Verzögerung je Antwort (11.4) |

Pro Anfrage überschreibbar (für Messläufe in einem Serverlauf): Das Objekt `instantrag` im Feld
`de2generator` der Anfrage darf genau diese Schlüssel setzen, für diese Anfrage allein:

| Schlüssel | Werte | ersetzt |
|---|---|---|
| `resume` | `continue`, `restart` | `INSTANTRAG_RESUME` |
| `content_call` | `restart`, `into_think`, `as_content` | `INSTANTRAG_CONTENT_CALL` |
| `block_window` | ganze Zahl ≥ 0 | `INSTANTRAG_BLOCK_WINDOW` |
| `parallel` | `1`/`0`, `true`/`false` | `INSTANTRAG_PARALLEL` |

Andere Schlüssel und ungültige Werte werden ignoriert (Warnung im Log); es gilt dann die Umgebung.
`instantrag_settings` im Trace nennt die wirksamen Werte, die übernommenen (`overrides`) und die
ignorierten Einträge (`ignored`). Das Feld `de2generator` geht nie an das Modell.

Beispiel: `"de2generator": {"agent_name": "…", "instantrag": {"resume": "continue",
"content_call": "into_think", "block_window": 0, "parallel": 1}}`

### 11.11 Messwerte im Trace

Mit `--trace` schreibt der Proxy je Runde:

- Blockende mit Grund (gefälscht, Wartesatz, Kanalwechsel, Streamende, Fenster), Zeitpunkt des ersten und
  letzten Aufrufs, des Schnitts und die Fenster-Wartezeit (vom letzten Aufruf bis zum Schnitt),
- je Aufruf Start und Ende (ms seit Anfragebeginn) und die Dauer; ein wiederholter Aufruf als
  Cache-Treffer (`cached=true`, Dauer 0),
- je ignoriertem Platzhalter ein eigenes Ereignis mit dem Aufruf und der Fundstelle,
- je vom Modell geschriebenem `<RESULTS` ein Ereignis `instantrag_forged` mit Runde, Kanal,
  Position und Ausschnitt; ohne offenen Block wird nur protokolliert, nicht geschnitten,
- je Block einen Eintrag mit Runde, Zahl der Aufrufe, Ausführungsart (gleichzeitig/seriell),
  Wandzeit und Summe der Einzeldauern. Die Wandzeit reicht vom Start des ersten bis zum Ende des
  letzten ausgeführten Aufrufs (0 ohne Ausführung); Cache-Treffer und lokale Fehler zählen nicht,
- Overhead getrennt von Modell und Werkzeugen: `client_ms` (Aufbau des HTTP-Clients) je
  Anfrage ans Modell und je Block, `pre_tool_ms` (vom Schnitt bis zum Start des ersten Aufrufs)
  je Block,
- je Anfrage zuerst `instantrag_settings` mit den wirksamen Schaltern (11.10), damit jeder Trace
  seine Messbedingung belegt,
- je Anfrage ans Modell eine eigene Zählung `deltas` (Reasoning/Antwort) nach der Trennung am
  `<think>`: nicht leere Stream-Deltas, je etwa ein Token. Sie gilt auch für geschnittene
  Runden ohne `usage` und für Fortsetzungen, deren `reasoning_tokens` das Gateway mit 0 meldet.

#### Feste Schnittstelle (V2.1, 2026-12-14, §11.13 Q14)

Die folgenden Ereignisnamen, Pflichtfelder und Codes sind ab V2.1 eine feste Schnittstelle für
Auswertungen. Jedes Ereignis trägt zusätzlich `ms` (seit Anfragebeginn), `event`, `restart` und
`attempt` (Nummer der Anfrage ans Modell innerhalb der Client-Anfrage, ab 0). Weitere Felder
dürfen hinzukommen; Namen und Pflichtfelder ändern sich nur mit neuer Protokollversion.

| Ereignis | wann | Pflichtfelder |
|---|---|---|
| `instantrag_settings` | einmal je Anfrage, als erstes | `resume`, `content_call`, `block_window`, `parallel`, `prefill`, `cut`, `continue_final`, `max_rounds`, `backend`, `overrides`, `ignored` |
| `instantrag` | je erkanntem Aufruf im Stream | `where` (`thinking` oder `content`), `call` (Rohtext), `outcome` (`collected` oder `ignored: <Grund>`) |
| `instantrag_placeholder` | je ignoriertem Platzhalter | `where`, `call` |
| `instantrag_forged` | je vom Modell geschriebenem `<RESULTS` | `round`, `channel`, `at`, `cut` (Wahrheitswert: Schnitt ja/nein), `text` |
| `instantrag_block` | je Block nach dem Schnitt | `round`, `channel`, `reason` (Code unten), `calls` (Rohtexte in Textreihenfolge), `first_call_ms`, `last_call_ms`, `cut_ms`, `window_wait_ms`, `pre_tool_ms`, `parallel`, `wall_ms`, `sum_ms`, `client_ms` |
| `tool_request` | je Aufruf, der an den Tool-Dienst geht | `backend` (`http` oder `mock`), `id`, `name`, `arguments` (nach `<DEP>`) |
| `tool_response` | je Element der Runde, auch Cache-Treffer und lokale Fehler | `backend` (`http`, `mock`, `cache`, `local`), `id`, `name`, `results` (Element), `duration_ms`, `cached` |
| `tool_batch` | je Block nach der Ausführung | `round`, `calls`, `executed`, `cached`, `local_errors`, `parallel`, `wall_ms`, `sum_ms`, `client_ms`, `results` (RESULTS-Zeile der Runde) |
| `instantrag_resume` | je Fortsetzung (`mode=continue`), je Rückfall auf die Neustart-Form (`mode=restart` mit `fallback`) und je `close_think`; ein Neustart nach `INSTANTRAG_RESUME=restart` hat kein eigenes Ereignis | `mode` (`continue`, `restart`, `close_think`), `channel`; `round` bei Fortsetzung und dauerhaftem Neustart; `fallback` bei Rückfällen, `sticky` bei dauerhaftem Neustart |
| `upstream_request` | je Anfrage ans Modell | `reason`, `client_ms` |
| `upstream_end` | je Ende eines Modell-Streams | `deltas` (`reasoning`, `content`), `end` |

Codes für `instantrag_block.reason` (Blockende, §11.2):

| Code | Blockende |
|---|---|
| `forged` | das Modell schrieb `<RESULTS` nach einem Aufruf des Blocks (§11.13 Q10) |
| `hold` | der Wartesatz ist vollständig (§11.13 Q8) |
| `channel` | Kanalwechsel (§11.13 Q9) |
| `end` | der Stream endete im Block |
| `window` | Sammelfenster erreicht, bei `BLOCK_WINDOW=0` sofort nach dem ersten Aufruf |

### 11.12 Beispiele

#### E: Zwei unabhängige Rechnungen, dann eine dritte (Fortsetzung)

Frage: `What is (1 + 2) * (4 + 5)?`

1. Stream 1, Reasoning: `… I must obtain <ADD x1="1" x2="2"/> and <ADD x1="4" x2="5"/>.` Danach
   wechselt der Kanal (der Wartesatz beginnt in der Antwort): Blockende, Schnitt nach dem zweiten
   Aufruf. `add-1` = 3 und `add-2` = 9 laufen gleichzeitig.
2. Anfrage 2: `[system, user, assistant]`, Assistant partiell:

   ```text
   <think>
   … I must obtain <ADD x1="1" x2="2"/> and <ADD x1="4" x2="5"/>
   <RESULTS><ADD id="add-1">3</ADD> <ADD id="add-2">9</ADD></RESULTS>
   ```

3. Stream 2 setzt fort: `Both sums are known. Now I must obtain <MUL x1="3" x2="9"/>` → Blockende
   nach dem Sammelfenster, `mul-1` = 27.
4. Anfrage 3: Präfix von Anfrage 2, dann `Both sums are known. Now I must obtain <MUL x1="3" x2="9"/>`,
   dann `<RESULTS><MUL id="mul-1">27</MUL></RESULTS>`.
5. Stream 3 endet ohne neuen Aufruf; Antwort `27`. `instantrag_rounds` = 2.

In der Neustart-Form wäre die Ergebnis-Nachricht nach Runde 1
`<RESULTS><ADD id="add-1">3</ADD> <ADD id="add-2">9</ADD></RESULTS>`, nach Runde 2 dieselben Einträge
plus `<MUL id="mul-1">27</MUL>` (ersetzt die erste).

#### F: Ein Fehler im Block

`<ADD x1="1" x2="2"/> and <ADD x1="4" x2="five"/>` →
`<RESULTS><ADD id="add-1">3</ADD> <ADD id="add-2" error="invalid_arguments">x2 is not a number</ADD></RESULTS>`

#### G: Zitat, Wiederholung, Platzhalter

- `The format is <RAG domain="fiction" query="..."/>` → Platzhalter, ignoriert, keine Runde.
- Nach Runde 1 schreibt das Modell erneut `<ADD x1="1" x2="2"/>` und dazu `<MUL x1="3" x2="9"/>` →
  `add-1` wird nicht erneut ausgeführt (Cache-Treffer), `mul-1` schon; die Zeile der Runde lautet
  `<RESULTS><ADD id="add-1">3</ADD> <MUL id="mul-1">27</MUL></RESULTS>`. Steht im Block nur der
  wiederholte Aufruf, gibt es keine Runde.

#### H: `<DEP>` nach zwei Ergebnissen

Nach Runde 1 aus Beispiel E: `<MUL x1="<DEP>" x2="9"/>` →
`<MUL id="mul-1" error="invalid_arguments">DEP is ambiguous, use the numbers from RESULTS</MUL>`.
Ebenso nach je einer Summe in zwei Runden (Fenster 0): `<MUL x1="<DEP>" x2="<DEP>"/>` → derselbe
Fehler. Richtig ist `<MUL x1="3" x2="9"/>`.

### 11.13 Präzisierungen V2.1 (14.12.2026)

Entschieden von Roland am 2026-12-14 auf die offenen Fragen Q1–Q20 der Gateway-Mikrobenchmark-
Spezifikation (`tools/eval/GATEWAY_BENCH.md`, Abschnitt 8). Grundsätze: einfach und
deterministisch, im Zweifel nicht ausführen, Rückmeldung an das Modell bei erkennbaren
Call-Versuchen. Die Abschnitte 11.1–11.12 bleiben im Wortlaut stehen; wo ein Satz dort einer
Präzisierung widerspricht, gilt die Präzisierung (ausdrücklich bei Q3, Q10, Q16 und Q20 genannt).

1. **Q1 Call-Versuch (präzisiert §2 Erkennungsmuster, §5 `invalid_tag`, §11.3).** Ein Tag, der mit
   `<` und einem Werkzeugnamen in Großbuchstaben (`MUL`, `ADD`, `RAG`, `SUB`, `DIV`) beginnt und mit
   `/>` endet, ist ein Call-Versuch. Weicht seine Attribut-Syntax von §2 ab (etwa `x1=1`,
   `x1='1'`, `x1 = "1"`, `X1="1"`), ist er ein Aufruf mit Fehlerelement `invalid_tag`. Ein
   kleingeschriebener Werkzeugname (`<add …/>`) ist Fließtext. Ergänzung vom 2026-12-14: Ein Tag
   mit Werkzeugnamen ohne Attribute oder nur mit Auslassungszeichen (`<RAG/>`, `<RAG …/>`,
   `<ADD .../>`) ist ein Platzhalter: ignoriert, kein Fehlerelement, keine Runde. Grund: Modelle
   schreiben solche Tags beim Nachdenken über das Protokoll; als Call-Versuch kosteten sie je eine
   Fehlerrunde.
2. **Q2 Fehlertexte (präzisiert §5, §11.7, §11.9).** Verbindlich ist nur der Fehlercode. Die Texte,
   auch die in §11.7 und §11.12 genannten, sind informativ.
3. **Q3 Fehler werden nicht gecacht (präzisiert §11.2, §11.3, §4).** Nur Aufrufe mit Ergebnis
   gelten als „schon ausgeführt“. Die Wiederholung eines Aufrufs, der mit einem Fehlerelement
   beantwortet wurde (vom Tool-Dienst oder lokal), ist ein neuer Aufruf mit neuer ID und neuer
   Runde. Schleifen begrenzt die Rundengrenze (§11.8).
4. **Q4 `<DEP>` und Identität (präzisiert §11.3, §11.7).** Die Identität wird nach dem Einsetzen
   von `<DEP>` geprüft. Für die Bedingung „genau ein neuer Aufruf im Block“ zählt ein Aufruf mit
   `<DEP>` vor dem Einsetzen als neu. Gleicht er nach dem Einsetzen einem früheren Aufruf mit
   Ergebnis, ist er ein Cache-Treffer.
5. **Q5 Rundengrenze (präzisiert §11.8).** Der Block, dessen neue Aufrufe `round_limit` erhalten,
   zählt als Runde (`instantrag_rounds`, Trace) und wird nach seinem letzten Aufruf geschnitten wie
   jeder Block. Ein Wartesatz danach ist bedeutungslos. Danach wird nicht mehr geschnitten.
6. **Q6 Sammelfenster (präzisiert §11.2).** Das Fenster zählt Unicode-Codepoints im Kanal des
   Blocks ab dem Ende des letzten Aufrufs. Bei genau `INSTANTRAG_BLOCK_WINDOW` Zeichen ist es
   erreicht. Ein „unvollständiger Tag“ am Fensterende ist ein `<`, dem der Anfang eines
   Werkzeugnamens folgt (`<A`, `<AD`, `<ADD …`), oder ein `<` als letztes Zeichen.
7. **Q7 Unabhängig von Delta-Grenzen (präzisiert §11.2, §11.3).** Blockzugehörigkeit, Schnitt und
   Fälschung sind allein über die Zeichenfolge definiert, unabhängig davon, wie das Backend sie in
   Deltas teilt. Abweichungen sind Fehler der Umsetzung.
8. **Q8 Wartesatz (präzisiert §11.2).** Wartesatz ist der Satz aus dem Prompt: `One moment,
   please. Retrieving the required information`. Verglichen wird wie in §1, ohne Rücksicht auf
   Groß-/Kleinschreibung, Satzzeichen und Leerraum, in beiden Kanälen.
9. **Q9 Kanalwechsel (präzisiert §11.2).** Ein Kanalwechsel ist das erste Nicht-Leerraum-Zeichen
   im anderen Kanal. Auch ein späteres zweites Reasoning nach Antworttext zählt. Ein Wechsel mit
   nur Leerraum zählt nicht.
10. **Q10 Gefälschte Ergebnisse (präzisiert §11.2, §11.11).** `forged` ist nur `<RESULTS`, genau so
    geschrieben, nach einem Aufruf bei offenem Block. `<results`, `< RESULTS`, ein einzelnes
    `</RESULTS>` oder ein Ergebniselement ohne `<RESULTS>` zählen nur als Erwähnung: kein Schnitt,
    kein Blockende. Das Ereignis `instantrag_forged` ist nur für `<RESULTS` vorgeschrieben.
11. **Q11 Präfix bei einem Block in der sichtbaren Antwort (präzisiert §11.6, §11.10).** Gemäß der
    Design-Entscheidung vom 2026-12-07: Bei `INSTANTRAG_CONTENT_CALL=restart` (Standard) folgt die
    Neustart-Form. Sonst enthält die Assistant-Nachricht das ganze Reasoning und den Antworttext
    bis einschließlich des letzten Aufrufs, dann einen Zeilenumbruch, `<RESULTS>…</RESULTS>` und
    einen Zeilenumbruch.
    - Bei `into_think` steht der Antworttext im noch offenen Think:
      `<think>\n` + Reasoning + `\n` + Antworttext bis einschließlich letztem Aufruf +
      `\n<RESULTS>…</RESULTS>\n`.
    - Bei `as_content` steht er nach geschlossenem Think:
      `<think>\n` + Reasoning + `\n</think>\n\n` + Antworttext bis einschließlich letztem Aufruf
      + `\n<RESULTS>…</RESULTS>\n`.
    - Der Zeilenumbruch nach dem Reasoning entfällt, wenn das Reasoning leer ist oder schon mit
      einem Zeilenumbruch endet.
    - Die Entscheidung legt nur die Reihenfolge fest. Die Trennzeichen (`\n`, `\n</think>\n\n`)
      sind hier ausformuliert.
12. **Q12 Präfixanfang (präzisiert §11.6, §11.12 E).** Der Präfix enthält das ganze Reasoning ab
    dem Anfang des ersten Streams. `<think>\n` am Anfang ist bei `INSTANTRAG_PREFILL=think_content`
    verbindlich.
13. **Q13 Neustart (präzisiert §11.1 Nr. 3, §11.5).** Alle Nachrichten der Client-Anfrage bleiben
    unverändert; die Ergebnis-Nachricht (Rolle `user`) kommt ans Ende.
14. **Q14 Trace (präzisiert §11.11).** Die Ereignisnamen, Pflichtfelder und Blockende-Codes in
    §11.11 („Feste Schnittstelle“) sind ab V2.1 verbindlich.
15. **Q15 Tool-Dienst (präzisiert §8, §11.4).** Eine Zeitüberschreitung und eine ungültige oder
    unerwartete Antwort des Tool-Dienstes werden `tool_unavailable`. Bei einem fachlichen Fehler
    (HTTP 200 mit `error`) wird die `message` des Dienstes unverändert Inhalt des Elements.
    Zeitgrenze: 5 s je Aufruf, davon 1 s für den Verbindungsaufbau. Sie ist fest eingestellt; ein
    Schalter existiert nicht.
16. **Q16 Grenze 4 (präzisiert §11.3).** Für die Grenze von 4 neuen Aufrufen je Block zählt jedes
    Element, das in `<RESULTS>` landen würde, auch lokale Fehler (kaputter Tag, reserviertes
    Werkzeug, mehrdeutiges `<DEP>`). Cache-Treffer und Platzhalter zählen nicht.
17. **Q17 Streamende im Tag (präzisiert §11.2).** Endet der Stream mitten in einem Tag ohne offenen
    Block, bleibt das Bruchstück in der Antwort an den Client. Der Proxy verändert Text nur durch
    Schnitte an Blöcken.
18. **Q18 Zahlen und Identität (präzisiert §2 Zahlen, §11.3).** Zahlen streng nach §2:
    `-?\d+(\.\d+)?`; `5.`, `.5` und `+5` ergeben `invalid_arguments`. Die Identität gilt bei `ADD`,
    `MUL`, `SUB`, `DIV` über den Zahlwert (`2` = `2.0` = `02`), bei `RAG` über den Text der
    Argumente.
19. **Q19 Inline-Think (präzisiert §11.2).** Text zwischen `<think>` und `</think>` im Antwortfeld
    des Backends ist Reasoning-Kanal, auch wenn die Tags über Deltas geteilt ankommen.
20. **Q20 Wiederholte Aufrufe im Block (präzisiert §11.2, §11.5; ersetzt den Satz „Ein Block ohne
    neuen Aufruf löst keine Runde aus“ für Wiederholungen und den letzten Satz von §11.12 G).** Ein
    wiederholter Aufruf gehört zum Block, setzt das Sammelfenster zurück, und geschnitten wird nach
    ihm. Ein Block nur aus Wiederholungen wird trotzdem geschnitten und fortgesetzt und zählt als
    Runde. Blöcke nur aus Platzhaltern oder Verweisen gibt es weiterhin nicht.

### 11.14 Offene Punkte zu V2

1. Prompt mit Beispielen für mehrere Aufrufe in einem Block und für Zahlen aus `<RESULTS>` statt
   `<DEP>` (eigener Schritt).
2. Ein weiteres RAG-Backend hinter demselben `/rag`-Vertrag (§8), etwa mit asynchronen Abfragen.

## 12. V2.2: Dependency-Verweise (Entwurf, 2026-12-21)

Status: Entwurf, nicht umgesetzt. Bis zur Umsetzung arbeitet der Proxy nach V2.1 (§11 mit §11.7 und
§11.13), und die Gateway-Bench (`tools/eval/GATEWAY_BENCH.md`) prüft weiter V2.1. Die Regeln
12.1–12.8 setzen das Konzept vom 2026-12-21 um. Was das Konzept offen lässt, steht in §12.9 als
Frage mit zwei Optionen, ohne Entscheidung.

### 12.1 Zweck

`<DEP>` („das letzte Ergebnis“) scheitert, sobald das Modell abhängige Aufrufe in denselben Block
schreibt. Alle neuen Aufrufe eines Blocks laufen gleichzeitig (§11.4): Ein `<DEP>` im Block findet
kein Ergebnis (`no previous result for DEP`), und zwei `<DEP>` sind mehrdeutig (§11.7). V2.2
nummeriert die Aufrufe einer Anfrage; ein Aufruf nennt seine Eingaben über deren Nummern, und der
Proxy führt einen Block als Abhängigkeitsgraph aus. Ziel: `(10*12)+(7*9)` in einem Block, mit
Fortsetzung in zwei Modellanfragen.

### 12.2 Schreibweise

- Ein Verweis ist der vollständige Attributwert `<DEP-n>`. `n` ist die Nummer eines Aufrufs (12.3),
  eine ganze Zahl ab 1. Beispiel: `<ADD x1="<DEP-1>" x2="<DEP-2>"/>`.
- Verweise ersetzen `<DEP>` vollständig. Ein Attributwert `<DEP>` ist in V2.2 ein Fehler; das
  Fehlerelement weist auf die Schreibweise `<DEP-n>` hin (Code: §12.9 D10).
- Verweise stehen in `x1` und `x2` von `MUL` und `ADD`. Ein Aufruf darf mehrere Verweise enthalten,
  auch zweimal denselben (`<MUL x1="<DEP-1>" x2="<DEP-1>"/>`). Verweise in `RAG`: D5.
- Erkennung (§2, §11.3, §11.13 Q1 und Q6): Ein Attributwert ist eine Zeichenkette ohne `"`, `<` und
  `>`, genau ein Verweis `<DEP-n>` oder `<DEP>` (damit der Proxy die alte Schreibweise mit einem
  Fehler beantworten kann). Ein Verweis ist kein Platzhalter im Sinne von §11.3, und ein
  unvollständiger Tag am Fensterende (Q6) darf Verweise enthalten. Andere Formen: D13.
- Begriffe: „Verweis“ meint in diesem Abschnitt den Wert `<DEP-n>`, nicht den Tag mit nur `id` aus
  §2. Im Konzept heißen die Verweise auch „Platzhalter“; im Protokoll bleibt „Platzhalter“ der
  ignorierte Aufruf aus §11.3.

### 12.3 Nummerierung

- Rechen- und RAG-Aufrufe einer Anfrage erhalten Nummern. Offen sind Wiederholungen identischer
  Aufrufe (D1) sowie Aufrufe mit Fehlerelement und `SUB`/`DIV` (D7). Keine Nummer erhalten
  Platzhalter (§11.3), Tags mit nur `id` (§2) und Aufrufe, die nach einem Schnitt verworfen wurden
  (§11.1 Nr. 2).
- Zwei Zähler je Anfrage, beide ab 1: einer für Rechenaufrufe (`MUL` und `ADD` teilen ihn) und einer
  für `RAG`.
- Die Nummern folgen der Reihenfolge der Aufrufe: im Block in Textreihenfolge, über die Runden der
  Anfrage fortlaufend (nicht je Block). Sie werden nie zurückgesetzt oder neu vergeben, auch nicht
  nach einem Fehler, einem Neustart (§11.1 Nr. 3) oder einer Recovery.
- Innere Operationen zuerst: Das Modell schreibt eine Operation erst, wenn die Aufrufe für ihre
  Eingaben schon dastehen. So erhalten innere Operationen die kleineren Nummern.
- Ein Verweis bezieht sich auf den Zähler seiner Art: in `MUL` und `ADD` auf Rechenaufrufe.
  Abhängigkeiten zwischen Rechnung und `RAG` sind vorerst ausgeschlossen.
- `id` (§4, je Werkzeug: `mul-1`, `mul-2`, `add-1`) und Nummer (je Art) sind getrennte Zählungen.
- Beispiele:
  - `(10*12)+(7*9)`: `<MUL x1="10" x2="12"/>` ist DEP-1, `<MUL x1="7" x2="9"/>` DEP-2,
    `<ADD x1="<DEP-1>" x2="<DEP-2>"/>` DEP-3.
  - `((10*12)+(7*9))*3`: wie oben, das ADD ist DEP-3, außen `<MUL x1="<DEP-3>" x2="3"/>` (DEP-4).
  - Über Runden: Rechnet Runde 1 nur `10*12` (DEP-1), ist ein `<MUL x1="7" x2="9"/>` in Runde 2
    DEP-2.

### 12.4 Ausführung als Abhängigkeitsgraph

- Die neuen Aufrufe eines Blocks bilden einen gerichteten Graphen: Aufruf j hängt von Aufruf i ab,
  wenn j auf die Nummer von i verweist. Verweise auf Aufrufe früherer Runden sind bekannte Werte,
  keine Kanten.
- Der Proxy führt den Graphen in topologischer Reihenfolge aus. Aufrufe ohne offene Eingabe starten
  sofort und gleichzeitig (`INSTANTRAG_PARALLEL=1`). Ein abhängiger Aufruf startet, sobald alle
  seine Eingaben einen Wert haben. Der Proxy setzt die Werte ein (Inhalt des Ergebniselements,
  Zahlenformat §3) und schickt den Aufruf selbst an den Tool-Dienst; der Dienst bekommt nur Zahlen
  (§8). Mit `INSTANTRAG_PARALLEL=0` laufen die Aufrufe nacheinander in Textreihenfolge (bei
  Vorwärtsverweisen: D3).
- Der ganze Graph ist eine Runde (§11.1 Nr. 3). Die Folgeanfrage geht erst hinaus, wenn alle
  Aufrufe des Blocks ein Element haben. Die RESULTS-Zeile listet alle in Textreihenfolge (§11.5).
- Beispiel `(10*12)+(7*9)`: Stream 1 schreibt die drei Aufrufe in einen Block. Die beiden MUL
  laufen gleichzeitig, danach das ADD mit 120 und 63. Anfrage 2 setzt mit allen drei Ergebnissen
  fort (§11.6), und das Modell antwortet: zwei Modellanfragen.
- Grenzen unverändert: vier neue Aufrufe je Block (§11.3, Q16; D8), Runden (§11.8). Zeitgrenze bei
  Ketten: D14. Fenster und Blockende: D6.
- Messwerte (§11.11): `wall_ms` reicht wie bisher vom Start des ersten bis zum Ende des letzten
  ausgeführten Aufrufs und umfasst damit den ganzen Graphen.

### 12.5 Ergebniselemente

- Jedes Element trägt die Nummer seines Aufrufs im Attribut `dep`, direkt nach `id`:
  `<MUL id="mul-1" dep="1">120</MUL>`, `<RAG id="rag-1" dep="1" source="…">…</RAG>`, Fehler
  `<ADD id="add-1" dep="3" error="dep_value_error">…</ADD>`.
- Das gilt für die RESULTS-Zeile der Fortsetzung und für die Gesamtzeile der Neustart-Form (§11.5).
  So kennt das Modell die Zuordnung auch nach einem Neustart.
- Beispiel `(10*12)+(7*9)`:
  `<RESULTS><MUL id="mul-1" dep="1">120</MUL> <MUL id="mul-2" dep="2">63</MUL> <ADD id="add-1" dep="3">183</ADD></RESULTS>`.
- Ein Cache-Treffer (§11.3) erscheint mit seinem bisherigen Element; welche Nummer er trägt: D1.

### 12.6 Fehlerweitergabe

- Hat eine Eingabe keinen Wert, weil ihr Element ein Fehlerelement ist (jeder Code, auch
  `dep_value_error`), wird der abhängige Aufruf nicht ausgeführt und nicht an den Tool-Dienst
  geschickt. Sein Element bekommt `error="dep_value_error"`; der Text nennt den fehlgeschlagenen
  Verweis, etwa `DEP-1 has no value`. Das gilt über Ketten hinweg (D9) und für Eingaben aus
  früheren Runden.
- Neuer Fehlercode, zusätzlich zu §5 und §11.9: `dep_value_error` – eine Eingabe des Aufrufs hat
  keinen Wert.
- Das Modell darf den Aufruf korrigiert neu schreiben; der neue Aufruf erhält eine neue Nummer. Die
  Rundengrenze (§11.8) gilt unverändert.
- `dep_value_error` ist ein Fehlerelement: kein Cache (§11.13 Q3), es zählt für die Grenze 4 (Q16).
- Verweis auf eine Nummer ohne Aufruf: D3. Zyklen und Selbstbezug: D4.

### 12.7 Trace und Playground

- Trace: je Block mit Verweisen ein eigenes Ereignis nach der Ausführung (Name im Entwurf:
  `instantrag_dependencies`) mit `round` und je Aufruf mit Verweisen: `id`, `dep`, den
  geschriebenen Verweisen (`references`, etwa `["DEP-1", "DEP-2"]`), den eingesetzten Werten
  (`values`, etwa `{"DEP-1": "120", "DEP-2": "63"}`) und `status` (`resolved` oder
  `dep_value_error` mit dem fehlgeschlagenen Verweis). `tool_request.arguments` zeigt wie bisher die
  Argumente nach dem Einsetzen. Name und Pflichtfelder kommen mit der Umsetzung in die feste
  Schnittstelle (§11.11).
- Playground: ein eigener Abschnitt für Abhängigkeiten, wie die Karten „InstantRAG“ und
  „InstantRESULT“. Er zeigt zuerst die Verweise des Blocks und nach der Ausführung ihre aufgelösten
  Werte.

### 12.8 Verhältnis zu V2.1 und V1, betroffene Prompts

- V2.2 ersetzt im Proxy-Modus §11.7 (`<DEP>` in V2), §11.13 Q4 (Identität nach dem Einsetzen von
  `<DEP>`, siehe D2) und Beispiel H (§11.12). Mit `<DEP>` entfällt auch das mehrdeutige `<DEP>` als
  lokaler Fehler in §11.13 Q16.
- Unverändert: Block und Blockende (§11.2, Q6–Q10, Q20), IDs (§11.3), Präfix (§11.6), Grenzen
  (§11.8); die Ergebniselemente bekommen nur das Attribut `dep`.
- V1 (Abschnitte 1–10, Client-Modus) ist nicht Teil dieses Entwurfs (D12).
- Diese Prompts erwähnen `<DEP>` und sind nicht geändert; ihre Anpassung ist ein eigener Schritt
  (D11): `prompts/system_v1.xml`, `prompts/system_v1_neutral.xml` (P1), `prompts/system_v2_multi.xml`
  (V2). Dazu kennt die statische Prüfung `prompts/check_prompt.py` mit ihren Tests `<DEP>`.

### 12.9 Offene Fragen (nicht entschieden)

**D1 Wiederholter identischer Aufruf (Cache-Treffer): welche Nummer?** (12.3, 12.5; §11.3, Q20)

- Option A: Die Wiederholung bekommt keine neue Nummer; ihr Element erscheint mit der Nummer des
  ersten Aufrufs.
  - Vorteil: ein Wert, eine Nummer; „jede ID höchstens einmal“ (§11.5) bleibt.
  - Nachteil: Das Modell muss Wiederholungen beim Zählen auslassen, sonst verschieben sich alle
    späteren Nummern.
- Option B: Auch die Wiederholung bekommt die nächste Nummer (alte ID, alter Wert).
  - Vorteil: einfache Zählregel: der n-te geschriebene Rechenaufruf ist DEP-n.
  - Nachteil: ein Ergebnis mit zwei Nummern; das Element müsste mit beiden erscheinen, was §11.5
    und das Format `dep="n"` berührt.

**D2 Identität von Aufrufen mit Verweisen** (12.4; §11.3, Q4, Q18)

- Option A: nach dem geschriebenen Text; `<ADD x1="<DEP-1>" x2="5"/>` ist nicht identisch mit
  `<ADD x1="120" x2="5"/>`, auch wenn DEP-1 = 120 ist.
  - Vorteil: beim Planen des Blocks entscheidbar, bevor ein Wert vorliegt; Nummern bleiben
    vorhersagbar.
  - Nachteil: weicht von Q4 ab (Identität nach dem Einsetzen); dieselbe Rechnung kann zweimal laufen.
- Option B: nach dem Einsetzen, über den Zahlwert wie Q18.
  - Vorteil: wie Q4 und Q18; keine doppelte Ausführung.
  - Nachteil: Bei Verweisen in denselben Block steht die Identität erst während der Ausführung fest.
    Zusammen mit D1 Option A hinge die Nummer späterer Aufrufe von Werten ab, die das Modell beim
    Schreiben nicht kennt.

**D3 Verweis auf eine Nummer, die (noch) keinem Aufruf gehört** (12.3, 12.4)

- Option A: immer ein Fehler. Gültig sind nur Nummern früherer Aufrufe, früher im Block oder in
  früheren Runden.
  - Vorteil: einfache Regel, passt zu „innere Operationen zuerst“; die Textreihenfolge ist immer
    topologisch, und Zyklen sind unmöglich.
  - Nachteil: Schreibt das Modell die äußere Operation zuerst, scheitert sie, obwohl die Eingabe im
    selben Block folgt.
- Option B: Vorwärtsverweise im selben Block sind erlaubt; Fehler ist nur eine Nummer, die bis zum
  Blockende niemand erhält.
  - Vorteil: Die Reihenfolge im Text ist egal.
  - Nachteil: Zyklen werden möglich (D4), `PARALLEL=0` braucht eine eigene Reihenfolge, und das
    Blockende muss eventuell auf die Eingabe warten (D6).
- Bei beiden Optionen offen: der Fehlercode (`dep_value_error` oder `invalid_arguments`).

**D4 Zyklen und Selbstbezug** (12.4, 12.6). Zyklen gibt es nur mit D3 Option B. Einen Selbstbezug
(DEP-3 mit `<DEP-3>`) kann das Modell immer schreiben; mit D3 Option A fällt er unter D3.

- Option A: Jeder beteiligte Aufruf erhält `dep_value_error`; die übrigen Aufrufe des Blocks laufen.
  - Vorteil: kein neuer Code.
  - Nachteil: `dep_value_error` deutet auf eine fehlgeschlagene Eingabe, nicht auf einen Fehler im
    Aufbau; das Modell erkennt die Ursache schwerer.
- Option B: eigener Fehlercode (etwa `dep_cycle`) für die beteiligten Aufrufe.
  - Vorteil: eindeutig für Modell und Auswertung.
  - Nachteil: ein weiterer Code in §11.9 und im Prompt.

**D5 Verweise in `RAG`-Attributen** (12.2, 12.3)

- Option A: ein Fehler wie heute `DEP is not allowed in RAG`. Die RAG-Nummern dienen dann nur der
  Zuordnung der Ergebnisse (`dep` in RESULTS).
  - Vorteil: einfach; kein Modelltext und kein Abschnitt wird ungeprüft in eine Suchanfrage
    eingesetzt; die Grenzen aus §6 (`query` höchstens 200 Zeichen) bleiben sicher.
  - Nachteil: Eine zweite Suche mit dem Ergebnis der ersten geht nicht in einem Block; der eigene
    RAG-Zähler hat dann nur noch eine anzeigende Rolle.
- Option B: Verweise von RAG auf RAG sind erlaubt.
  - Vorteil: mehrstufige Recherche in einem Block.
  - Nachteil: Offen bleibt, welcher Wert eingesetzt wird (Abschnittstext oder Quelle); ein Abschnitt
    (bis etwa 800 Zeichen) passt nicht in `query`.

**D6 Fenster und Blockende bei abhängigen Aufrufen** (§11.2, Q6, Q7; 12.4)

- Option A: unverändert. Ein abhängiger Aufruf hinter dem Blockende kommt in die nächste Runde und
  findet seine Eingaben dann in RESULTS. `BLOCK_WINDOW=0` bleibt die serielle Vergleichsbedingung
  (eine Runde je Aufruf).
  - Vorteil: Messbedingungen und Bench-Erwartungen von V2.1 bleiben vergleichbar; „seriell“
    (Fenster 0) gegen „Graph“ (Fenster 200) ist direkt messbar.
  - Nachteil: Schreibt das Modell zwischen den Aufrufen mehr als 200 Zeichen, kostet das eine Runde;
    bei Fenster 0 bringt V2.2 per Konstruktion nichts.
- Option B: In V2.2 gilt ein größeres Standardfenster (etwa 400 Zeichen), damit abhängige Aufrufe
  nach einer Zwischenüberlegung noch in den Block fallen.
  - Vorteil: weniger Runden bei Modellen, die zwischen den Schritten nachdenken.
  - Nachteil: späterer Schnitt, längere Wartezeit vor den Werkzeugen; eine geänderte Messbedingung
    gegenüber V2.1.

**D7 Nummern für Aufrufe mit Fehlerelement und für `SUB`/`DIV`** (12.3, 12.5)

- Option A: Jeder Aufruf mit neuer ID bekommt eine Nummer, auch mit Fehlerelement (`invalid_tag`,
  `invalid_arguments`, `too_many_calls`, `round_limit`, `dep_value_error`); `SUB` und `DIV` zählen
  als Rechenaufrufe.
  - Vorteil: passt wörtlich zu „jede Ergebniszeile trägt ihre Nummer“; die Zählregel für das Modell
    ist „jeder geschriebene Aufruf“.
  - Nachteil: Nummern ohne Wert; Verweise auf sie enden immer in `dep_value_error`.
- Option B: Nummern nur für wohlgeformte `MUL`/`ADD` bzw. `RAG`. Aufrufe mit `invalid_tag` und
  reservierte Werkzeuge erhalten keine, ihr Element hat kein `dep`.
  - Vorteil: Nummern nur für auswertbare Aufrufe.
  - Nachteil: Das Modell muss beim Zählen wissen, welche seiner Aufrufe kaputt waren; Ausnahme von
    „jede Ergebniszeile trägt ihre Nummer“.

**D8 Grenze von vier neuen Aufrufen je Block** (§11.3, Q16)

- Option A: unverändert vier.
  - Vorteil: gleiche Bedingungen wie in den Pilotläufen; Schutz vor sehr langen Blöcken.
  - Nachteil: `((10*12)+(7*9))*(3+4)` hat fünf Aufrufe und passt nicht in einen Block. Der fünfte
    erhält `too_many_calls`, Aufrufe, die von ihm abhängen, `dep_value_error`.
- Option B: eine höhere Grenze für V2.2 (etwa acht).
  - Vorteil: übliche verschachtelte Ausdrücke in einer Runde.
  - Nachteil: Abweichung von V2.1, mehr Last je Block; Pilotdaten nicht direkt vergleichbar.

**D9 Text von `dep_value_error` in Ketten** (12.6; Texte sind informativ, Q2)

- Option A: Der Text nennt die direkte Eingabe (`DEP-3 has no value`).
  - Vorteil: kurz und an jedem Aufruf für sich prüfbar.
  - Nachteil: Bei Ketten muss das Modell die Ursache selbst zurückverfolgen.
- Option B: Der Text nennt die Ursache (`DEP-1 failed (invalid_arguments)`).
  - Vorteil: direkter Hinweis, was zu korrigieren ist.
  - Nachteil: längerer Text; bei mehreren fehlgeschlagenen Eingaben mehrere Ursachen.

**D10 Fehlercode für ein einzelnes `<DEP>`** (12.2)

- Option A: `invalid_arguments` mit Hinweis auf `<DEP-n>`.
  - Vorteil: kein neuer Code; das Modell kennt `invalid_arguments`.
  - Nachteil: In der Auswertung (RQ3) nur über den Text von anderen Argumentfehlern zu trennen, und
    der Text ist nach Q2 nicht verbindlich.
- Option B: ein eigener Code (etwa `dep_syntax`).
  - Vorteil: zählbar, wie oft das Modell die alte Schreibweise benutzt.
  - Nachteil: ein weiterer Code in §11.9 und im Prompt.

**D11 Übergang von V2.1 auf V2.2** (12.8)

- Option A: harte Umstellung; mit V2.2 ist `<DEP>` immer ein Fehler.
  - Vorteil: eine Regel, kein Schalter.
  - Nachteil: Die Prompts P1 und V2 lehren `<DEP>` und erzeugen bis zu ihrer Anpassung
    Fehlerrunden; die Bedingungen des S6-Piloten sind nicht mehr reproduzierbar.
- Option B: ein Schalter für die DEP-Regel (etwa `INSTANTRAG_DEP` mit `v2.1` und `v2.2`), pro
  Anfrage überschreibbar wie die Schalter in §11.10.
  - Vorteil: alte Läufe reproduzierbar; V2.1 und V2.2 direkt gegeneinander messbar.
  - Nachteil: zwei Codepfade; die Bench braucht Fälle für beide.

**D12 Client-Modus V1 (`client/chat.py`, Modus „tools“)** (Abschnitte 1–10)

- Option A: V1 bleibt bei `<DEP>`.
  - Vorteil: frühere V1-Läufe bleiben reproduzierbar; V1 führt ohnehin nur einen Aufruf je Stream
    aus, dort ist `<DEP>` eindeutig.
  - Nachteil: zwei Schreibweisen je nach Modus; ein gemeinsamer Prompt für beide Modi geht nicht mehr.
- Option B: V1 übernimmt `<DEP-n>`.
  - Vorteil: eine Schreibweise für beide Modi.
  - Nachteil: V1 ist seit 2026-12-03 eingefroren; der Client müsste sich ändern, und ältere
    V1-Ergebnisse wären nicht mehr vergleichbar.

**D13 Ungültige Verweisformen** (12.2; §2, Q1, Q18)

Gemeint sind etwa `<DEP-0>`, `<DEP-01>`, `<DEP-x>`, `<dep-1>` und ein Verweis als Teil eines Werts
(`x1="2*<DEP-1>"`).

- Option A: Der Tag ist ein Call-Versuch mit Fehlerelement (`invalid_arguments`).
  - Vorteil: Rückmeldung statt Schweigen, wie der Grundsatz von Q1.
  - Nachteil: Das Erkennungsmuster muss spitze Klammern in Werten zulassen; Fließtext mit spitzen
    Klammern könnte als Aufruf gelten.
- Option B: Nur `<DEP-n>` mit n ab 1 ohne führende Null als vollständiger Wert ist gültig. Ein Tag
  mit einer anderen spitzen Klammer im Wert ist kein Aufruf, wie heute nach §2.
  - Vorteil: strenges, einfaches Muster.
  - Nachteil: Kaputte Verweise verschwinden still; das Modell bekommt keine Rückmeldung.

**D14 Zeitgrenze bei Ketten** (12.4; §11.4, Q15)

- Option A: unverändert 5 s je Aufruf (1 s Verbindungsaufbau); eine Kette der Tiefe k kann bis zu
  k × 5 s dauern.
  - Vorteil: keine neue Regel.
  - Nachteil: lange Wartezeit im Block, wenn ein Werkzeug langsam ist.
- Option B: zusätzlich eine Gesamtgrenze je Block. Nach ihrem Ablauf erhalten noch nicht gestartete
  abhängige Aufrufe ein Fehlerelement.
  - Vorteil: begrenzte Antwortzeit je Runde.
  - Nachteil: eine neue Grenze und ein neuer Fehlerfall; bei langsameren RAG-Backends
    möglicherweise zu knapp.
