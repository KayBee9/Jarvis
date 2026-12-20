# Jarvis: Design and Concept

A local-first, voice-driven personal assistant for a single user. It remembers things about me, keeps my reminders, and follows me across devices. All models run on my own machine, so the data stays private.

## Concept

Jarvis exists because I wanted an assistant shaped to my own preferences for voice, memory and response style, not a commercial product's defaults. It is also a way to learn how an LLM fits into a web architecture end to end: streaming, persistence, retrieval, voice and background work.

Three ideas shape the design:

1. **Local-first.** Chat, embeddings, speech-to-text and text-to-speech all run on open-source models on my hardware. The only remote piece is the Postgres store, and a config change (`DATABASE_URL`) can make it local.
2. **One assistant, many devices.** A conversation started on one device continues on another, with no coordination server.
3. **Small models need help.** The default chat model is a 3B-parameter model. Wherever it is unreliable (date arithmetic, multi-turn confusion, fuzzy memory decisions), the design moves the work into plain code or narrows the question the model has to answer.

## System overview

```
Browser (any device)  ──HTTPS──▶  FastAPI backend  ──▶  Postgres + pgvector
 Next.js + Tailwind               │                       conversations, messages,
                                  ├─ Chat (streaming)     memories, pending changes,
                                  ├─ Memory pipeline      reminders
                                  ├─ Reminder engine
                                  ├─ Voice (STT / TTS)
                                  ├─ Background workers
                                  └─▶ LLM provider (Ollama; Anthropic also supported)
```

| Concern | Choice |
|---|---|
| Frontend | Next.js 16 (React 19), Tailwind v4, TypeScript; dark and minimal, runs in the browser |
| Backend | FastAPI, `asyncpg`, single-process async Python |
| Database | Postgres with `pgvector` (384-dimension embeddings) |
| LLM | Ollama, `llama3.2:3b` by default; Anthropic Claude is an alternative |
| Embeddings | `sentence-transformers` `all-MiniLM-L6-v2`, local |
| Speech-to-text | `faster-whisper` (base model, CPU) |
| Text-to-speech | Piper `en_US-amy-medium` (CPU) |
| Voice activity detection | In the browser (`AudioContext` + `AnalyserNode`) |
| Cross-device transport | Server-Sent Events |
| Secure access | Tailscale HTTPS (iOS Safari needs a secure context for the microphone) |

The LLM, speech-to-text and text-to-speech each sit behind a small interface (`LLMProvider`, `STTProvider`, `TTSProvider`), so a backend can be swapped without touching the rest of the code.

## Components

### Chat and the agent layer

`agent.py` holds the system prompt, the LLM providers and every LLM-driven task: replying, extracting memories, reconciling memories and summarizing conversations. It also warms up the model at startup and generates the greeting.

The system prompt is deliberately restrictive. Jarvis is told it has no calendar, email, files or tools beyond the app's own reminders. It must not invent facts about the user, and "what do you know about me" may be answered only from saved memories. This keeps a small model from filling silence with fiction.

`POST /api/chat` returns a streaming response, and the frontend appends tokens to a live bubble as they arrive.

### Interrupts: talking over Jarvis

I can send a new message while Jarvis is still replying. Two invariants have to hold together:

- The interrupted message stays in the database as unanswered, so the next reply addresses it.
- No partial reply is ever saved, or a refresh would show text I never saw.

The frontend aborts the in-flight request when a new message is sent. The backend saves the assistant message only when generation finishes normally, and a cancelled generation saves nothing. Before calling the LLM, consecutive unanswered user messages are merged into one composite turn, because small models handle that much better than a run of `user, user, user`. The conversation ID is created on the client in a ref, so rapid sends share one ID, and the backend creates the row on first sight.

### Cross-device sync and session lifecycle

Each conversation has an SSE endpoint. Every device viewing it subscribes, and new messages fan out to all subscribers. The backend counts subscribers per conversation to track presence.

A session ends after five minutes with nobody subscribed. A refresh, which briefly drops the stream, doesn't end it. The frontend keeps the conversation ID in `sessionStorage` and restores it after a reload. The backend runs a delayed `finalize_after` task that consolidates leftover messages into memory and writes a conversation summary. On startup, `recover_pending_finalizations` finds conversations that have no summary and reschedules their finalization from the elapsed idle time, so a backend restart doesn't skip any.

### Memory pipeline

Every fact passes through one function, `save_or_reconcile`:

1. **Extract.** Facts are pulled from windows of conversation, not message by message. The extractor sees enough context to tell durable traits from passing intent, and it makes far fewer LLM calls. Triggers are debounced, so a burst of messages causes one extraction pass.
2. **Retrieve.** The new fact is embedded and compared against existing memories by vector similarity (minimum similarity 0.82, up to five matches).
3. **Reconcile.** An LLM compares the new fact with those matches and decides:
   - `ADD`: it is independent of what's stored.
   - `REPLACE`: it updates an existing fact (for example, moved cities).
   - `DELETE`: it negates an existing fact ("I'm not vegetarian anymore").
   - `SKIP`: it restates a fact that already exists.
4. **Apply.** `ADD` and `SKIP` happen automatically. `REPLACE` and `DELETE` are destructive, so they are stored as pending changes, and I approve or discard each in the UI.

A global lock around this function stops concurrent extractions from saving duplicates. The reconciler prompt was refined against real conversations. It uses worked examples for the line between `ADD` and `SKIP`, so sibling facts like "likes chocolate" and "likes meat" aren't merged. It also uses counter-examples for meta-statements such as "Oscar wants to discuss X", which the extractor kept producing.

### Reminders

Reminders are created, listed, moved, snoozed, cancelled and undone from chat or voice, and can also be edited in a panel. They can be one-time or repeating (daily, weekdays, weekly, monthly or yearly), with seconds-level precision.

Three design choices stand out:

- **Time handling is plain code.** `reminder_time.py` parses phrases like "in 2 hours", "tomorrow morning" or "every weekday" with regex and date arithmetic. The LLM never calculates a time, because small models get that wrong.
- **Code first, LLM second.** `reminder_chat.py` recognizes common phrasings with regex and handles them directly. The LLM is only asked to classify the unusual ones into one of `create`, `list`, `cancel`, `move` or `none`, and it returns a small JSON object. The reply Jarvis speaks is composed in code.
- **Conversational state is small and disposable.** Follow-ups work through in-memory state: Jarvis asked "when?" or "which one?", what "it" refers to, and undo tokens for the last change. Losing this on restart costs nothing.

The data model keeps three values apart so schedules don't drift. `due_at` is the current scheduled occurrence. `anchor_at` is the original first time, so a monthly reminder set for the 31st stays on the 31st when shorter months force a different date. `snoozed_until` is a temporary delay, and a snooze never shifts the underlying schedule. Finished one-time reminders are deleted. Due reminders reach the UI through an endpoint the frontend checks, which shows an alert with snooze, dismiss and undo.

### Voice

The voice pipeline is fully local:

- **Speech-to-text.** The browser records audio and uploads it. The backend transcribes it with Whisper.
- **Recording.** The browser measures loudness and stops the recording after a stretch of silence. Both the threshold and the duration are tunable.
- **Speech output.** Reply text is stripped of markdown so it reads naturally, then synthesized by Piper and played in the browser.
- **Barge-in.** Tapping the mic stops Jarvis's speech immediately. If the recording becomes a message, the interrupt logic above takes over.
- **iOS Safari.** It blocks audio until a user gesture. A persistent audio element is "unlocked" with a silent clip on the first touch, after which it can play Piper output freely.

## Data model

Postgres with the `pgvector` extension:

| Table | Purpose |
|---|---|
| `conversations` | One row per conversation. A null summary means it hasn't been finalized yet. |
| `messages` | The chat history. |
| `memories` | Facts about me, with a 384-dimension embedding for similarity search. |
| `pending_memory_changes` | `REPLACE` and `DELETE` proposals waiting for approval. |
| `reminders` | `due_at`, `anchor_at`, `repeat`, `timezone`, `snoozed_until`, `completed_at`. |

Jarvis is built for a single user, so there are no user accounts or per-user ownership in the schema, which keeps both the data model and the code simple.

## Code map

- **Backend** (`backend/app/`)
  - `main.py`: routes, SSE, background workers
  - `agent.py`: prompts and LLM tasks
  - `memories.py` and `embeddings.py`: memory storage and vectors
  - `reminders.py`, `reminder_chat.py` and `reminder_time.py`: the reminder engine
  - `voice.py`: speech
  - `db.py`: data access
- **Frontend** (`frontend/app/`)
  - `page.tsx`: chat UI, streaming, SSE, recording, playback, memory panel
  - `Reminders.tsx`: alerts and undo bar
  - `RemindersPanel.tsx`: reminder editor
- **Tests** (`tests/`): the LLM and database are replaced with fakes, so the normal run is fast and can't touch real data. A separate set of evals sends real prompts to the local model to check memory and reminder decisions. Their results are treated as a score rather than a pass or fail, because model output varies.
