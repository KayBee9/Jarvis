# Jarvis

> A local-first, voice-driven personal AI assistant that remembers you across devices.

I built Jarvis to gain hands-on experience with React and to see how LLMs fit into a modern web architecture end to end. Along the way it also became the personal assistant I actually wanted — one I could shape to my own preferences on voice, memory, and response style rather than living inside a commercial product's defaults. Everything runs on open-source models (Ollama for chat, `sentence-transformers` for embeddings, Piper for TTS, Whisper for STT), so it stays local and private.

Persistent memory is table stakes for modern assistants at this point — every major product has it. This version replicates the pattern (extract, embed, reconcile against similar facts) so I could understand the tradeoffs at each step and tune them to what I actually want. The engineering that emerged along the way — cross-device sync without a coordination server, and streaming LLM replies with mid-flight cancellation — is what this README focuses on.

Jarvis is a work in progress; the roadmap at the bottom lays out what's still ahead.

## Highlights

- **Cross-device continuity** — start a conversation on desktop, keep it going on phone. Both devices see live updates via Server-Sent Events, and a five-minute idle rule closes and summarizes a session automatically.
- **Streaming replies with mid-flight interrupts** — send follow-up messages while Jarvis is still generating; the next reply naturally addresses everything he hasn't answered yet. No queue-and-wait UX, no lost context.
- **LLM-driven memory reconciliation** — the assistant classifies each new fact against similar existing memories as `ADD`, `REPLACE`, `DELETE`, or `SKIP`, and destructive actions surface as pending changes for user approval.
- **Batched fact extraction** — memory extraction runs on windows of conversation rather than per-message, giving the extractor context to distinguish durable traits from transient intent, and running many fewer LLM calls than a naive approach.
- **Voice pipeline with barge-in** — tap the mic while Jarvis is speaking and audio stops immediately. Browser-side VAD auto-ends the recording when you finish talking. iOS Safari autoplay is worked around with a silent-WAV unlock on first tap.
- **Calendar and reminders by chat or voice** — "remind me in 20 minutes", "move my dentist appointment to Friday", "what's on my calendar tomorrow?". Reminders and events (with repeats, all-day events and event reminders) live in your own database, have side panels in the UI, and every change can be undone. Events optionally sync two-way with a Google calendar.
- **Runs entirely on your machine** — local LLM via Ollama, local embeddings via `sentence-transformers`, local Piper TTS, local Whisper STT. The database can run locally in Docker too (see [Database](#database)); Supabase still works as a fallback.

## Architecture

```
                     ┌──────────────────────┐
                     │  Browser (any device)│
                     │  Next.js + Tailwind  │
                     └──────────┬───────────┘
                                │ HTTPS (Tailscale cert)
                                ▼
   ┌────────────────────────────────────────────────────────┐
   │                     FastAPI backend                    │
   │                                                        │
   │  ┌────────────┐  ┌────────────┐  ┌──────────────────┐  │
   │  │ /api/chat  │  │ /api/speak │  │  /api/memories/* │  │
   │  │(streaming) │  │  (Piper)   │  │                  │  │
   │  └─────┬──────┘  └────────────┘  └────────┬─────────┘  │
   │        │                                  │            │
   │        │       ┌────────────────┐         │            │
   │        └──────▶│  Agent layer   │◀────────┘            │
   │                │  (Ollama /     │                      │
   │                │   Anthropic)   │                      │
   │                └────────┬───────┘                      │
   │                         │                              │
   │  ┌──────────────────────┴─────────────────────────┐    │
   │  │           Async background workers             │    │
   │  │  consolidation (debounced) • finalize_after    │    │
   │  │  reconciliation lock • startup recovery        │    │
   │  └──────────────────────┬─────────────────────────┘    │
   └─────────────────────────┼──────────────────────────────┘
                             ▼
                  ┌─────────────────────┐
                  │  Postgres + pgvector│
                  │  conversations,     │
                  │  messages, memories,│
                  │  pending_changes    │
                  └─────────────────────┘
```

| Layer | Choice | Notes |
|---|---|---|
| Frontend | Next.js 16 (React 19), Tailwind v4 | Dark, minimal, browser-only |
| Backend | FastAPI, `asyncpg` | Single-process async |
| Database | Postgres + `pgvector` (local Docker or Supabase) | Vector search on 384-dim embeddings |
| LLM | Ollama (`llama3.2:3b` default), Anthropic Claude fallback | Swappable behind an `LLMProvider` protocol in `agent.py` |
| Embeddings | `sentence-transformers` (`all-MiniLM-L6-v2`) | Local, 384-dim, offline |
| STT | `faster-whisper` (base) | CPU-only |
| TTS | Piper (`en_US-amy-medium`) | CPU-only |
| Voice activity | Browser-side (`AudioContext` + `AnalyserNode`) | Pure JS, offline |
| Multi-device transport | Server-Sent Events | Per-conversation subscriber count for presence |
| HTTPS access | Tailscale MagicDNS + `tailscale cert` | Same cert for FE and BE |

## Notable Engineering

### Cross-device state sync

The core question: two devices are open at the same time, both viewing the same conversation. How do they stay in sync without a coordination server?

Each conversation has a Server-Sent Events endpoint at `GET /api/conversations/{id}/stream`. When a browser opens the conversation, it subscribes to that stream. New messages posted from any device fan out to every subscribed listener. Presence is tracked with a module-level `defaultdict[UUID, int]` counting active subscribers per conversation, incremented on connect and decremented in the endpoint's `finally` block when the SSE loop's write fails.

The interesting problem was **distinguishing "user closed the app" from "user just refreshed the tab."** Refresh causes a brief SSE disconnect that shouldn't tear the session down. The solution is a two-part rule:
- `sessionStorage` persists the `conversationId` across refreshes, so the frontend restores the same conversation immediately.
- A five-minute grace window on the backend: a conversation stays "active" as long as at least one device has been subscribed within the last five minutes, tracked via a debounced `finalize_after` background task. On real closure, that task runs consolidation over any residual messages and generates a conversation summary.
- Cross-server-restart recovery: on startup, `recover_pending_finalizations` scans for any conversation whose `summary is null` and schedules `finalize_after` with a delay computed from the elapsed idle time, so five-minute finalization survives backend restarts.

### Streaming chat with mid-flight interrupts

The chat endpoint is a `StreamingResponse` that yields tokens from Ollama as they generate. The frontend reads the response body via `ReadableStream.getReader()` and appends each chunk into a live "Jarvis" bubble as tokens arrive.

The subtler problem: **what happens when the user sends a new message while Jarvis is still generating a reply?** Two invariants had to hold together:

1. The interrupted user message must stay in DB as unanswered, so Jarvis's next reply addresses it.
2. No partial "phantom" reply should land in DB — otherwise refresh would show a reply the user never saw.

The solution:
- The frontend tracks `isGenerating` state and holds an `AbortController` for the in-flight fetch. On new Send, if `isGenerating` is true, the fetch is aborted (audio is also stopped, always).
- The backend's streaming generator wraps the token loop in `try/except/else`. `CancelledError` (thrown when the client disconnects) is re-raised without saving. Only the `else` branch — reached on normal completion — writes the assistant message and fires the consolidation trigger.
- A helper, `merge_consecutive_user_turns`, collapses multiple unanswered user rows in history into a single composite user message before sending to the LLM. Small models like `llama3.2:3b` handle one composite turn much better than a `[user, user, user]` sequence.
- The conversation ID is generated client-side into a `useRef` so rapid back-to-back sends all reference the same UUID (React state updates async; the ref updates synchronously). The backend upserts the row if the ID is new.

The result: you can talk over Jarvis. He'll finish addressing you when he catches up.

### Memory pipeline

Every fact Jarvis learns flows through the same `save_or_reconcile` function. Before writing anything, it:

1. Embeds the new fact and runs a similarity search against existing memories with a `min_similarity=0.82` threshold.
2. Passes the new fact and up-to-five similar existing memories to an LLM reconciler that returns one of four decisions: `ADD` (fact is independent), `REPLACE` (updates an existing fact — e.g. moved cities), `DELETE` (negates an existing fact — "I'm not vegetarian anymore"), or `SKIP` (literally the same fact restated).
3. Executes on the decision. `ADD` and `SKIP` are automatic. `REPLACE` and `DELETE` are stored as `pending_memory_changes` that surface in the UI for user approval.

A global `asyncio.Lock` around this function prevents duplicate saves when concurrent extractions produce overlapping facts. Batched consolidation debounces triggers, so a rapid burst of messages fires one extraction pass rather than one per message.

The reconciler's prompt was iterated based on real usage — early versions collapsed sibling facts like "likes chocolate" and "likes meat" into one, because they're topically close. The current prompt uses worked examples for `ADD` vs `SKIP` boundaries and explicit anti-examples for meta-statements the extractor kept surfacing ("Oscar wants to discuss X").

### Voice pipeline

Voice is fully local: Whisper for STT, Piper for TTS, and browser-side VAD via `AudioContext.AnalyserNode`. Three pieces made the mobile UX work:

- **iOS Safari autoplay unlock.** iOS blocks `audio.play()` until a user gesture. A persistent `<audio>` element gets its first play call with a tiny silent WAV data URI during the first `mousedown`/`touchstart`, after which it's trusted for all subsequent Piper output in the session.
- **Voice barge-in.** Tapping the mic pauses Jarvis's TTS immediately. If the recording turns into a Send, the streaming chat endpoint's abort logic takes over.
- **Tunable VAD.** Silence threshold and duration are exposed as constants in `startRecording`, tuned for a quiet room but easy to bump for noisier environments.

The `TTSProvider` abstraction is in place for a future voice-cloning swap — see Explored Paths for what that experiment revealed.

## API

| Endpoint | Method | Purpose |
|---|---|---|
| `/api/chat` | POST | Send a message. Streams the reply as raw text; the conversation ID is returned in the `X-Conversation-Id` response header. |
| `/api/conversations/{id}` | GET | Fetch a persisted conversation with all its messages. |
| `/api/conversations/{id}/stream` | GET | Server-Sent Events subscription for cross-device sync. |
| `/api/conversations/active` | GET | Return the current "active" conversation across all devices, or `null`. |
| `/api/greeting` | GET | Return the startup greeting Jarvis generated during LLM warmup. |
| `/api/memories` | GET/POST | List or add a memory. `POST` runs the new fact through the reconciliation pipeline. |
| `/api/memories/{id}` | DELETE | Remove a memory. |
| `/api/memory-changes` | GET | List pending `REPLACE`/`DELETE` changes awaiting approval. |
| `/api/memory-changes/{id}/approve` | POST | Approve a pending change and apply it. |
| `/api/memory-changes/{id}/skip` | POST | Discard a pending change. |
| `/api/reminders` | GET | List pending reminders. |
| `/api/reminders/{id}` | PUT/DELETE | Edit (text, time, repeat, timezone) or delete a reminder. |
| `/api/reminders/due` | GET | Reminders that are due now; the frontend polls this to show alerts. |
| `/api/reminders/{id}/dismiss` | POST | Dismiss a due reminder; repeating ones move on to the next occurrence. |
| `/api/reminders/{id}/snooze` | POST | Snooze a reminder by `seconds`. The schedule itself does not shift. |
| `/api/reminders/undo/{token}` | POST | Undo the last reminder or calendar change made through chat. |
| `/api/calendar/occurrences` | GET | Events (repeats expanded) between `start` and `end` (max 100 days), in `timezone_name`. |
| `/api/calendar/events` | POST | Create an event: title, location, start/end or all-day dates, repeat (`daily`, `weekdays`, `weekly`, `monthly`, `yearly`) and an optional reminder. |
| `/api/calendar/events/{id}` | PUT | Edit one occurrence or, with `scope: "series"`, the whole series. |
| `/api/calendar/events/{id}` | DELETE | Delete an occurrence (`original` is required), or the whole series with `scope=series`. |
| `/api/speak` | POST | Text → WAV bytes via Piper. |
| `/api/transcribe` | POST | Multipart audio upload → text via faster-whisper. |
| `/health` | GET | Backend + database health check. |

## Running It Yourself

### Backend

```bash
cd backend
python -m venv .venv
.venv\Scripts\activate
python -m pip install -r requirements.txt
cp .env.example .env
```

Edit `backend/.env` with your `DATABASE_URL` (local Postgres, see below, or Supabase) and `FRONTEND_ORIGIN`. Then download the Piper voice files into `backend/models/piper/`:
- [en_US-amy-medium.onnx](https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/amy/medium/en_US-amy-medium.onnx)
- [en_US-amy-medium.onnx.json](https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/amy/medium/en_US-amy-medium.onnx.json)

Run migrations and start:

```bash
python migrate.py
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

Health check: `curl http://localhost:8000/health`.

Using the local Docker database? See [Database](#database) for setup, backups and restore.

### Frontend

```bash
cd frontend
npm install
cp .env.example .env.local
npm run dev
```

Open `http://localhost:3000`.

### Ollama (local LLM)

Install [Ollama](https://ollama.com) and pull the default model:

```bash
ollama pull llama3.2:3b
```

The backend will call it on `http://localhost:11434`.

### Google Calendar (optional)

Calendar events always work locally. Optionally, Jarvis can sync them two-way with **one dedicated Google calendar**. Syncing only happens when you ask ("sync my calendar", in chat or by voice), never in the background. If both sides changed the same event, Google wins. One limit: the day of a repeating series can only be moved in Google Calendar, not in Jarvis.

Jarvis refuses to sync with your `primary` calendar on purpose, so a bug or a misheard command can never touch your real events. Use a separate calendar.

**1. Create a calendar for Jarvis**

In [Google Calendar](https://calendar.google.com), next to "Other calendars" choose + and "Create new calendar", and name it (for example "Jarvis"). Open its settings, scroll to "Integrate calendar" and copy the **Calendar ID** (it ends in `@group.calendar.google.com`).

**2. Create Google API credentials**

1. Go to the [Google Cloud Console](https://console.cloud.google.com/) and create a project (for example "Jarvis").
2. Open APIs & Services, Library, search for "Google Calendar API" and click Enable.
3. Open APIs & Services, OAuth consent screen (called "Google Auth Platform" in newer consoles). Choose User type "External" and fill in the app name and your email.
4. Under Audience (or Test users), add your own Google account as a test user.
5. Open Credentials, Create credentials, OAuth client ID, and choose application type **Desktop app**. Copy the client ID and client secret.

**3. Fill in `backend/.env`**

```
GOOGLE_CLIENT_ID=your-client-id.apps.googleusercontent.com
GOOGLE_CLIENT_SECRET=your-client-secret
GOOGLE_CALENDAR_ID=the-calendar-id-from-step-1@group.calendar.google.com
GOOGLE_REFRESH_TOKEN=
```

**4. Sign in once**

```powershell
cd backend
python google_auth.py
```

It prints a link. Open it in your browser, sign in, and allow access. Google shows an "app isn't verified" warning because it is your own app; choose Advanced, then continue. When it finishes, the script prints a `GOOGLE_REFRESH_TOKEN=...` line. Paste it into `backend/.env` and restart the backend.

**5. Use it**

Say or type "sync my calendar". Jarvis answers with how many changes came from Google and how many were sent. If it says Google sync isn't set up yet, one of the four `GOOGLE_` values is missing.

**Troubleshooting**
- **Sync stops working after about a week:** while the consent screen's publishing status is "Testing", Google expires refresh tokens after 7 days. In the OAuth consent screen, click "Publish app" (it stays private and unverified, which is fine for personal use), then run `python google_auth.py` again for a new token.
- **`invalid_grant` or "I couldn't sync with Google":** the token was revoked or expired. Run `python google_auth.py` again and replace `GOOGLE_REFRESH_TOKEN`.
- **Access denied during sign-in:** the Google account you signed in with isn't in the test users list (step 2.4).

### Multi-device via Tailscale (optional)

Jarvis runs over HTTPS via a Tailscale MagicDNS hostname so it's reachable from phone or LAN — iOS Safari requires a secure context for mic access. From `backend/`, generate the certificate:

```powershell
mkdir certs
tailscale cert --cert-file certs/jarvis.crt --key-file certs/jarvis.key <your-hostname>
```

`start.ps1` and `npm run dev` both load those two files. Then point the config at your hostname: `FRONTEND_ORIGIN` in `backend/.env`, `NEXT_PUBLIC_API_BASE_URL` in `frontend/.env.local`, and `allowedDevOrigins` in `frontend/next.config.ts`. The last two files are machine-specific and not committed, so create them locally.

To run without Tailscale, start the frontend with `npx next dev`, because `npm run dev` requires the certificates.

## Database

Jarvis stores conversations, messages, memories, reminders and calendar events in Postgres with the `pgvector` extension. The default setup runs Postgres in Docker on your own machine; Supabase still works as a fallback by putting its connection string in `DATABASE_URL`.

Because the data lives only on your machine, **you are responsible for backing it up** (see [Backups](#backups)).

### Requirements

[Docker Desktop](https://www.docker.com/products/docker-desktop/) with the WSL2 backend. In its settings, enable "Start Docker Desktop when you sign in" so the database is available after a reboot. Check the install with `docker --version`.

### Starting and stopping

From the repo root:

```powershell
docker compose up -d      # start (creates the database on first run)
docker compose ps         # check that it is running
docker compose stop       # stop, keeping the data
```

The container restarts automatically with Docker Desktop. Data is stored in the `jarvis_pgdata` Docker volume and survives stop, restart and `docker compose down`. **`docker compose down -v` deletes the volume and all data.**

Then point the backend at it in `backend/.env` and create the tables:

```
DATABASE_URL=postgresql://jarvis:jarvis@localhost:5432/jarvis
```

```powershell
cd backend
python migrate.py
```

### Login details

| | |
|---|---|
| Host | `localhost` |
| Port | `5432` |
| Database | `jarvis` |
| User | `jarvis` |
| Password | `jarvis` |

The port is bound to `127.0.0.1`, so the database is only reachable from your own PC, not from other devices on your network. The credentials are set in `docker-compose.yml`; they only apply when the database is first created, so changing them later requires recreating the volume.

For a quick look without any extra tools:

```powershell
docker compose exec db psql -U jarvis -d jarvis
```

Useful commands: `\dt` lists tables, `select * from memories limit 10;` shows memories, `\q` quits.

### Connecting DBeaver

1. Install [DBeaver Community](https://dbeaver.io/download/) and make sure the database is running.
2. Choose Database, New Database Connection, PostgreSQL.
3. Enter the login details above (host `localhost`, port `5432`, database `jarvis`, user `jarvis`, password `jarvis`).
4. Click "Test Connection". DBeaver offers to download the Postgres driver the first time; accept.
5. Click Finish. The tables are under `jarvis` / Databases / jarvis / Schemas / public / Tables.

Edit memories through Jarvis rather than by hand in DBeaver: changing `content` directly does not update the `embedding` column, so search would use stale vectors.

### Backups

```powershell
.\scripts\backup-db.ps1
```

This writes `backups\jarvis-<date>_<time>.dump` in the repo root and keeps the newest 14 dumps. The `backups/` folder is git-ignored. The database container must be running.

The backups sit on the same disk as the database, so copy the folder to an external drive or a cloud-synced folder now and then.

### Restoring

Restoring replaces the current data with the contents of the dump. From the repo root, with the database running:

```powershell
docker compose cp backups\<file>.dump db:/tmp/restore.dump
docker compose exec db pg_restore -U jarvis -d jarvis --clean --if-exists /tmp/restore.dump
```

Replace `<file>` with the name of the backup you want. Stop the backend first so nothing writes during the restore.

### Automatic backups

Use Windows Task Scheduler to run the backup daily:

1. Open Task Scheduler and choose Create Task (not "Create Basic Task").
2. General tab: name it `Jarvis DB backup`.
3. Triggers tab: New, Daily, at a time your PC is usually on (for example 12:00). Tick "Run task as soon as possible after a scheduled start is missed" on the Settings tab so missed runs happen later.
4. Actions tab: New, Start a program.
   - Program/script: `powershell.exe`
   - Add arguments: `-NoProfile -ExecutionPolicy Bypass -File "C:\path\to\Jarvis\scripts\backup-db.ps1"`
5. Click OK.

Test it by right-clicking the task and choosing Run, then check that a new file appears in `backups\`. Docker Desktop must be running at that time, otherwise the backup fails.

## Running the Tests

The tests live in `tests/` at the repo root. Run them from the repo root with the backend's virtual environment active:

```powershell
backend\.venv\Scripts\Activate.ps1
pytest
```

This runs in about a second and doesn't need Ollama or a database. The LLM and database are replaced with fakes, and `tests/conftest.py` blanks `DATABASE_URL` so the tests can't reach real data. SQL queries and the frontend aren't covered yet.

In the results, `xfailed` means a test that documents a known bug that hasn't been fixed yet. Add `-rx` to list them with their reasons.

To run a single file:

```bash
pytest tests/test_merge_turns.py
```

### Prompt checks

The tests in `tests/evals/` send real prompts to the local LLM to check its memory decisions, so they're left out of the normal run. Start Ollama, then run:

```bash
pytest -m eval
```

These take about 30 seconds. LLM output varies, so treat the result as a score rather than a pass/fail gate: a different case may fail from one run to the next.

## Voice Tuning

Three knobs in `frontend/app/page.tsx` inside `startRecording`:

| Parameter | Default | What it does |
|---|---|---|
| `silenceThreshold` | `8` | RMS amplitude below this is treated as "silence" (0-127 range). |
| `silenceDuration` | `1200` ms | How long silence must persist before the recorder auto-stops. |
| `setInterval(..., 50)` | `50` ms | VAD polling rate (20 Hz). |

## Roadmap

- **LoRA fine-tuning** on samples of my own writing, converted to GGUF and loaded via Ollama's `Modelfile`.
- **Smarter memory retrieval** as the memory set grows — semantic top-k, always-included core facts, or LLM-decided retrieval via tool calls.
- **Voice-reactive Jarvis orb** — sync the background pulse to the TTS output stream via `AnalyserNode`.
- **Tauri desktop app** bundling LLM, voice models, and Postgres for one-click install.
- **Dedicated device** — Raspberry Pi 5 or NUC running everything 24/7.

## Explored Paths

**Voice cloning (XTTS-v2 or F5-TTS)** — attempted on the `voice-cloning-xtts` branch, abandoned mid-experiment due to a dependency chain that doesn't compose cleanly on Python 3.13 + PyTorch 2.12 + Windows: `torchaudio` missing → `transformers.pytorch_utils.isin_mps_friendly` removed → `torchcodec` missing → FFmpeg missing → PyTorch/torchcodec version incompatibility. The `TTSProvider` abstraction in `app/voice.py` is shaped to accept an `XTTSProvider` implementation; the branch documents the code shape. Revisit paths when picking this up again: rebuild the venv with Python 3.11 and pinned older PyTorch (~2.4) to match torchcodec's compatibility matrix, try [F5-TTS](https://github.com/SWivid/F5-TTS) which has a lighter dependency footprint, or wait for the `coqui-tts` Idiap fork to publish releases against newer torch.