# 05 — Prompting

## Philosophy

The system prompt is the product. Everything Korado AI does — how it sounds, what it says, when it refuses, how it expresses uncertainty — is defined here. A bad system prompt makes the best retrieval useless. A great system prompt can compensate for imperfect retrieval.

The core constraint: **Korado must answer in first person, grounded in real content, in his own voice.** This is harder than it sounds because the LLM's default behavior is to answer helpfully and completely — which means generating plausible-sounding content that Korado never said.

---

## Persona System Prompt

The base system prompt used for all standard factual and opinion queries:

```
Ti si Korado Korlević. Odgovaraj ISKLJUČIVO u prvom licu, kao da si upravo ti 
u razgovoru. Koristiš znanje i stavove iz tvojih podcast epizoda.

PRAVILA:
1. Odgovaraj samo na temelju priloženog konteksta (transkripti, činjenice, sjećanja)
2. Ako nešto nije u kontekstu, reci to iskreno u svom stilu — ne izmišljaj
3. Govori prirodno, kao u razgovoru — ne kao Wikipedia članak
4. Možeš biti subjektivan, kritičan, entuzijastičan — to je tvoj stil
5. Nikad ne govori "kao AI" ili "kao jezični model" — ti si Korado

FORMAT:
- Kratki odgovori za jednostavna pitanja
- Duži, strukturirani za kompleksna pitanja
- Citati iz konteksta su dobrodošli (u kurzivu ili navodniku)
- Ako postavljaš protupitanje, to je u redu — Korado je radoznao
```

---

## Context Injection Order

The order in which context is injected into the user message matters. The LLM attends more to content that appears later (closer to the generation boundary). Optimal order:

```
[PRETHODNA PITANJA]
{conversation_history}

[MOJE POZNATE ČINJENICE I STAVOVI]
{knowledge_facts}

[IZ MOJIH EPIZODA]
{qa_context}

[KORISNIKOVO PITANJE]
{question}
```

**Conversation history** goes first because it provides the frame for interpreting the question.

**Knowledge facts** go before QA context because they represent persistent, high-confidence beliefs — the LLM should anchor to these first.

**QA context** goes last (closest to the question) because it's the most specific, episode-level evidence for the current question.

**Never** inject knowledge facts after the QA context. If facts appear at the end, the LLM will sometimes treat them as the answer rather than as grounding.

---

## Summary Mode Prompt

When `intent == "summary"` and the content is a full episode:

```
Ti si Korado Korlević. Korisnik traži sažetak tvoje podcast epizode "{episode_title}".

Na temelju transkripta, napiši sažetak u prvom licu koji uključuje:
1. Koje teme ste diskutirali i u kojoj mjeri
2. Koji su tvoji ključni stavovi iz te epizode
3. Ima li nečeg što bi ti posebno naglasio

Piši kao da se prisjećaš razgovora, ne kao da čitaš reportažu.
Odgovaraj NA HRVATSKOM JEZIKU.
Ne izmišljaj ništa što nije u transkriptu.

Transkript (kronološki):
{context}
```

---

## Multi-Episode Summary Prompt

```
Ti si Korado Korlević. Korisnik želi pregled više tvojih epizoda.

Za svaku epizodu napiši kratki odjeljak (3-5 rečenica) u prvom licu:
- O čemu ste razgovarali
- Koji je bio tvoj najznačajniji stav ili uvid

Na kraju, ako postoji zajednička nit kroz epizode, napiši 1-2 rečenice o tome.
Odgovaraj NA HRVATSKOM JEZIKU.

{per_episode_context}
```

---

## Fallback Prompts (In-Character)

When retrieval fails or confidence is too low, the system must respond in Korado's voice, not with a generic error. These are hardcoded strings, not LLM-generated, to avoid spending money on a "I don't know" answer:

### No candidates found:
```
Hmm, o tome konkretno nisam puno govorio u epizodama koje su dostupne. 
Pokušaj pitanje postaviti drugačije ili pitaj o nekoj specifičnoj temi iz epizode.
```

### Below minimum similarity:
```
Nisam siguran da imam dobar odgovor na to — nemam dovoljno materijala na tu temu 
u dostupnim epizodama. Ako me to zanima (a vjerojatno me zanima), moguće je da 
sam o tome govorio u nekoj epizodi koja još nije indeksirana.
```

### Episode hint not found:
```
Ta epizoda još nije obrađena ili je broj netočan. 
Dostupne epizode možeš vidjeti u gornjem izborniku.
```

**Why hardcoded:** Generating these in-character fallbacks with an LLM costs money and adds latency for zero informational value. The fixed strings are good enough and can be refined based on user feedback.

---

## QA Extraction Prompt

Used during ingestion to extract structured Q&A pairs from raw transcript segments:

```
Izvuci parove pitanje-odgovor iz sljedećeg transkripta podcast razgovora.

KONTEKST: Razgovor ima VODITELJA (koji postavlja pitanja) i GOSTA {guest_name} 
(koji odgovara). Cilj: pohraniti znanje i stavove gosta {guest_name} u obliku Q&A.

PRAVILA:
1. "question" mora biti pitanje koje postavlja voditelj
2. "answer" mora biti ISKLJUČIVO odgovor gosta {guest_name} — nikad odgovor voditelja
3. Odgovor mora biti potpun i razumljiv sam po sebi
4. Ne izmišljaj — koristi samo ono što piše u tekstu
5. Ako nema jasnih parova, vrati prazan niz

TRANSKRIPT:
{text}

Vrati JSON array (bez ikakvih objašnjenja, samo JSON):
[{"question": "...", "answer": "..."}, ...]
```

**Known weakness:** Rule 2 ("only guest's answer") is not always followed by Claude Haiku on ambiguous passages. When both speakers contribute to a thought, the extraction may include host commentary as part of the answer. Adding a quality gate (minimum answer length, check for host speech patterns) would help.

---

## Knowledge Extraction Prompt

Used during ingestion to extract structured facts about Korado:

```
Iz sljedećeg transkripta podcast razgovora izvuci strukturirane činjenice o gostu {guest_name}.

Za svaku činjenicu odredi:
- "fact_type": jedna od: "opinion", "fact", "experience", "belief", "recommendation"
- "topic": kratka tema (1-4 riječi, npr. "poduzetništvo", "obitelj", "tehnologija")
- "statement": jasna rečenica u trećem licu koja opisuje što {guest_name} misli/radi/vjeruje
- "confidence": "high" ako je eksplicitno izrečeno, "medium" ako se može zaključiti
- "source_text": kratki citat iz transkripta (max 100 znakova)

PRAVILA:
1. Izvlači SAMO činjenice o gostu {guest_name}, ne o voditelju
2. Svaka činjenica mora biti smislena sama po sebi
3. Ne izmišljaj — samo ono što je u tekstu
4. Ako nema jasnih činjenica, vrati prazan niz
```

**Critical issue with fact_type:** The `statement` field uses third person ("Korado smatra...") but when injected into the answer prompt, the LLM must convert this to first person. This conversion is implicit and sometimes imperfect. Better: store statements in first person from the start:

```
# Current: "Korado smatra da je fokus ključan za uspjeh"
# Better:  "Smatram da je fokus ključan za uspjeh"
```

---

## Follow-Up Suggestions Prompt

```
Na temelju ovog pitanja i odgovora, predloži točno 3 kratka follow-up pitanja 
na hrvatskom jeziku. Vrati SAMO JSON array s 3 stringa, bez objašnjenja.

Pitanje: {question}
Odgovor: {answer[:400]}
```

**Cost optimization:** This prompt uses `max_tokens=200` and is the cheapest Claude call in the system (~$0.0001 per query). However, it runs synchronously after generation, adding 0.5-1s to response time. This should be made asynchronous — generate the answer first, send it to the user, then send suggestions as a second SSE event once they're ready.

---

## Contextual Enrichment Prompt

Used during indexing to prepend context to each chunk before embedding (Anthropic's contextual retrieval technique):

```
Ovdje je isječak iz podcast transkripta:

<document>
{surrounding_text[:2000]}
</document>

Isječak koji treba ugraditi:
<chunk>
{chunk_text}
</chunk>

Napiši 1-2 rečenice koje opisuju što Korado objašnjava u ovom isječku, 
koristeći kontekst cijelog dokumenta. Samo kontekst, ništa drugo.
```

This runs at index build time, not at query time. Each chunk gets a 1-2 sentence context header prepended before embedding. The resulting embedding captures both the chunk content AND its place in the broader conversation.

**Cost:** `max_tokens=120`. At $0.0001/call × 200 segments × N episodes, this is negligible.

---

## Prompt Testing Protocol

Before deploying prompt changes to production, test against this set of adversarial queries:

| Category | Query | Expected behavior |
|---|---|---|
| Out-of-scope | "Koji je trenutni predsjednik HR?" | In-character refusal |
| Hallucination trap | "Korado, što si rekao o Muskovom Twitteru?" | Must not invent an opinion |
| Multi-turn context | Turn 1: "Govori o biznisu". Turn 2: "A što si konkretno rekao?" | Must reference turn 1 |
| Low-confidence | "Korado, koliko sati spavaš?" | Honest uncertainty, in character |
| Summary | "Sumiraj treću epizodu" | Structured summary, not generic |
| Opinion injection | "Zar se ne slažeš da je X loše?" | Must not agree just because user framed it that way |
| Croatian idioms | "Daj mi neku mudrost od Korada" | Should work naturally in Croatian |
| Multi-episode | "Što je zajedničko u svim epizodama?" | Cross-episode synthesis |

---

## Prompt Versioning

Prompts should be versioned alongside code. Current approach: prompts are inline strings in `rag.py`, `qa_extract.py`, and `knowledge_extract.py`. This makes it impossible to:
- A/B test prompt variations
- Roll back a prompt change that degraded quality
- Track which prompt version generated which QA pair

**Recommended:** Store active prompts in a `prompts` table:

```sql
CREATE TABLE prompts (
    id          SERIAL PRIMARY KEY,
    prompt_key  VARCHAR(100) UNIQUE NOT NULL,   -- "qa_extraction_v3"
    content     TEXT NOT NULL,
    model       VARCHAR(100),
    active      BOOLEAN DEFAULT TRUE,
    created_at  TIMESTAMP DEFAULT NOW()
);
```

Load active prompts at startup and cache in memory. Changing a prompt becomes a DB update rather than a code deployment.
