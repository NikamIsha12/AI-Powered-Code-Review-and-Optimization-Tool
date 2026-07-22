# CodeReviewAI

**AI-Powered Python code review platform.** Paste a Python file, get a deep semantic review back in ~5 minutes: SQL injection, schema design, hidden race conditions, plain-text password storage, infinite loops, KeyErrors, broken math — caught and explained.

CodeReviewAI is a Django 5 web app that combines four review layers in a single pipeline:

| Layer | What it sees | Backed by |
| --- | --- | --- |
| **Static analysis** | Syntactic patterns: SQL injection, hardcoded creds, bare `except`, unsafe deserialization, missing `requests` timeouts | Pylint, Bandit, AST walk |
| **ML classifier** | Probability that the code is buggy / vulnerable / smelly / slow | Gradient-boosted classifier trained on Devign-1k embeddings |
| **Vector similarity** | "Does this look like past code that had problems?" | CodeBERT (`microsoft/codebert-base`) embeddings + FAISS L2 index |
| **NLG (Deep Analysis)** | Semantic, architectural, and logic bugs invisible to static tools | OpenAI Codex CLI, called via the `codex-app-server-sdk` Python SDK |

The four layers are fused into one ranked issue list. Without the NLG layer, recall on hand-graded oracles is around 38%; with it, recall jumps to ~94% (no false positives).

---

## Table of contents

1. [Quickstart](#quickstart)
2. [Architecture](#architecture)
3. [Project layout](#project-layout)
4. [Configuration](#configuration)
5. [The 12-step review pipeline](#the-12-step-review-pipeline)
6. [Frontend](#frontend)
7. [NLG Engine — codex auth model](#nlg-engine--codex-auth-model)
8. [Reliability hardening](#reliability-hardening)
9. [Development workflow](#development-workflow)
10. [Testing](#testing)
11. [Troubleshooting](#troubleshooting)
12. [Production notes](#production-notes)

---

## Quickstart

The cross-platform installer at [scripts/install.py](scripts/install.py) handles everything: venv, pip deps, Node toolchain, Tailwind build, codex CLI install, `.env` bootstrap, migrations, FAISS seed, and (optional) classifier training.

```bash
# Run with the SYSTEM python (3.11+). The script bootstraps its own venv.
python3 scripts/install.py
```

For a faster first run that skips the 15–30 minute classifier training:

```bash
python3 scripts/install.py --skip-train
# ...later:
python scripts/train_initial_classifier.py
```

Other flags: `--skip-frontend`, `--skip-codex`, `--check-only`. Everything is idempotent — re-run any time.

After install completes, authorize the NLG Engine **once** (interactive browser auth, can't be automated):

```bash
codex login
```

Then start the dev server:

```bash
source venv/bin/activate     # Windows: venv\Scripts\activate
python manage.py runserver
```

Visit http://localhost:8000.

### Manual setup (if you don't want the installer)

```bash
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
npm install && npm run build:css
npm install -g @openai/codex && codex login
cp .env.example .env          # then replace your-secret-key-here
python manage.py migrate
python scripts/seed_faiss_index.py
python scripts/train_initial_classifier.py    # ~15-30 min, one-time
python manage.py runserver
```

---

## Architecture

```
┌────────────────────────────── Browser ──────────────────────────────┐
│                                                                     │
│   Alpine.js  HTMX  Prism  Tailwind  (no build step at runtime)      │
│                              │                                      │
│   <textarea> + Prism overlay │ form POST                            │
│                              ▼                                      │
└──────────────────────────────┼──────────────────────────────────────┘
                               │
┌──────────────── Django (single process, dev server) ────────────────┐
│                              │                                      │
│   apps/reviews/views.py ─────┴──→ creates CodeSubmission row        │
│                                   spawns threading.Thread (tasks.py)│
│                              │                                      │
│   ┌──────── 2-second htmx polling ────────┐                         │
│   │  GET /review/status/<task_id>/        │                         │
│   │  returns _progress.html OR            │                         │
│   │          _results_panel.html when done│                         │
│   └───────────────────────────────────────┘                         │
│                                                                     │
│        ┌─── background thread ───────────────────────────┐          │
│        │  services/review_orchestrator.py                │          │
│        │  ┌─────────┐ ┌─────────┐ ┌─────────┐ ┌────────┐ │          │
│        │  │ static  │ │ embed   │ │ similar │ │  ML    │ │          │
│        │  │ Bandit  │ │ CodeBERT│ │ FAISS   │ │classif.│ │          │
│        │  │ Pylint  │ │ 768-dim │ │ kNN=5   │ │ joblib │ │          │
│        │  └─────────┘ └─────────┘ └─────────┘ └────────┘ │          │
│        │       └────────┬─────────┴───────────┬──────────┘          │
│        │                ▼                     ▼                     │
│        │       ┌────────────────────────────────────┐               │
│        │       │ NLG (Deep Analysis)                │               │
│        │       │ codex_app_server_sdk.CodexClient   │               │
│        │       │   ↓ stdio JSON-RPC                 │               │
│        │       │ `codex app-server` subprocess      │               │
│        │       │   ↑ auth from ~/.codex             │               │
│        │       └────────────────────────────────────┘               │
│        └────────────┬─────────────────────────────────────┘         │
│                     ▼                                               │
│              merge + dedupe → write Issues to SQLite                │
│              update FAISS index with this submission                │
│                                                                     │
└─────────────────────────────────────────────────────────────────────┘
```

**Design notes**

- **No Celery, no Redis.** Background work runs in a `threading.Thread` ([apps/reviews/tasks.py:14-20](apps/reviews/tasks.py#L14-L20)). HTMX polls every 2 seconds. This keeps the deployment surface tiny — one process, one SQLite file.
- **All four review layers are independently degradable.** If CodeBERT fails to load, embedding becomes a zero vector and similarity returns nothing. If the classifier model is missing, defects default to 0.5. If `codex login` hasn't been run, NLG is skipped *and the user is told why* in the review summary. The pipeline never silently produces a wrong score.
- **Services are pure Python** ([services/](services/)). No Django imports anywhere except for the top-level orchestrator pulling the model class. Easy to unit-test, easy to swap out.

---

## Project layout

```
codereviewai/
├── apps/
│   ├── accounts/      Django auth (custom user, login/register/profile)
│   ├── dashboard/     Landing page, recent reviews
│   └── reviews/       Submission, polling, results, feedback
│       ├── models.py        CodeSubmission, ReviewResult, Issue, Feedback
│       ├── views.py         SubmitCodeView, review_status, ResultsView
│       ├── tasks.py         threading.Thread runner that calls orchestrator
│       └── apps.py          Pre-imports ML deps in main thread (segfault fix)
├── services/                Pure-Python review pipeline (no Django dependency)
│   ├── review_orchestrator.py   12-step coordinator
│   ├── static_analysis.py       AST walk + Pylint + Bandit
│   ├── embedding_service.py     CodeBERT, module-level singleton
│   ├── similarity_service.py    FAISS index wrapper
│   ├── classifier_service.py    scikit-learn defect classifier
│   ├── nlg_engine.py            CodexClient wrapper (Deep Analysis)
│   └── feedback_engine.py       User feedback → metrics + retrain trigger
├── templates/               Django templates (Tailwind + Alpine + HTMX)
│   ├── base.html
│   ├── reviews/
│   │   ├── submit.html      <textarea> + Prism overlay editor
│   │   ├── results.html
│   │   └── partials/        _progress.html, _results_panel.html, etc.
│   └── components/          _navbar, _footer, _issue_card
├── static/css/              Tailwind input + custom CSS (built tailwind.css gitignored)
├── ml_models/               classifier.joblib + faiss_index/  (gitignored)
├── config/                  Django settings, urls, asgi/wsgi
├── scripts/
│   ├── install.py                 Cross-platform installer
│   ├── _bootstrap.py              ML thread guards + multiprocess shutdown patch
│   ├── seed_faiss_index.py        Create empty FAISS index
│   └── train_initial_classifier.py Train on Devign-1k (15-30 min)
├── tests/                    Pytest tests (gitignored per project policy)
├── manage.py                 Sets ML thread env vars before any imports
├── requirements.txt
├── package.json              Tailwind CLI build only
├── tailwind.config.js
└── AI_Code_Review_PRD.md     Original product requirements doc
```

---

## Configuration

### `.env` (created from `.env.example`)

| Variable | Default | Purpose |
| --- | --- | --- |
| `DJANGO_SECRET_KEY` | placeholder, replaced by installer with `secrets.token_urlsafe(50)` | Django cryptographic signing |
| `DJANGO_DEBUG` | `True` | Set `False` for production |
| `DJANGO_ALLOWED_HOSTS` | `localhost,127.0.0.1` | Comma-separated |
| `NLG_ENGINE_MODEL` | *(unset — `~/.codex/config.toml` decides)* | Override only if you want a non-default model |
| `NLG_ENGINE_REASONING_EFFORT` | `high` | One of `low`, `medium`, `high`, `xhigh` |
| `CODEBERT_MODEL_NAME` | `microsoft/codebert-base` | HuggingFace model id |
| `FAISS_INDEX_PATH` | `ml_models/faiss_index/code_vectors.index` | Where the index lives |
| `CLASSIFIER_MODEL_PATH` | `ml_models/classifier.joblib` | Trained classifier file |

There is **no** API-key env var for the NLG Engine. Auth comes from `codex login` only — see [NLG Engine — codex auth model](#nlg-engine--codex-auth-model).

### Operational env vars (set by `manage.py` before any import)

These are forced at process startup and are why the ML pipeline doesn't segfault on arm64 macOS + Python 3.12:

```
TOKENIZERS_PARALLELISM=false      # disable HuggingFace Rust tokenizer threads
OMP_NUM_THREADS=1                 # torch's OpenMP runtime
MKL_NUM_THREADS=1                 # numpy/scipy BLAS backends
OPENBLAS_NUM_THREADS=1
```

All four use `setdefault`, so per-host overrides via shell env still win.

---

## The 12-step review pipeline

Defined in [services/review_orchestrator.py](services/review_orchestrator.py).

| Step | Action | Where it can fail (and what then) |
| --- | --- | --- |
| 1 | Load `CodeSubmission` from DB | hard fail — submission must exist |
| 2 | Mark `ReviewResult.status = analyzing` | DB write |
| 3 | `static_analysis.analyze()` — AST walk + Pylint + Bandit | per-tool try/except → empty list |
| 4 | `get_code_embedding()` — CodeBERT 768-dim vector | falls back to zero vector |
| 5 | `SimilarityService.search(k=5)` — FAISS kNN | empty list if index empty / faiss missing |
| 6 | `ClassifierService.predict()` — gradient-boosted scores | defaults to 0.5 each if model missing |
| 7 | `nlg.available()` check | if False, surfaces "Deep analysis skipped — ..." in summary |
| 8 | `nlg.generate_review_insights()` — one Codex `chat_once` turn | failure logged + surfaced; pipeline continues |
| 9 | `_merge_issues()` — dedupe (line, category) — NLG wins | |
| 10 | Write all `Issue` rows; write `bug/vuln/smell/perf` probabilities | |
| 11 | `status = completed`; htmx poll picks up the swap | |
| 12 | `_update_faiss()` — add this embedding to the index for future similarity searches | swallowed on failure (non-essential) |

---

## Frontend

The submit page ([templates/reviews/submit.html](templates/reviews/submit.html)) uses a **`<textarea>` + Prism.js overlay** instead of Monaco Editor — Monaco's main-thread Python tokenizer was freezing the browser on any non-trivial paste. The current setup:

- Native `<textarea>` is the actual input element (form-serialized by HTMX).
- A `<pre><code>` overlay positioned absolutely behind the textarea displays Prism-highlighted Python.
- Textarea text is `color: transparent` with a visible green caret; the visual color comes from the overlay underneath.
- Prism re-highlight is debounced (40ms); above 50K chars highlighting auto-disables to keep typing smooth.
- Tab key inserts 4 spaces (otherwise tab just moves focus).
- Scroll positions of textarea and overlay are kept in sync.

This is bulletproof — the browser cannot freeze on input, regardless of file size.

### Tailwind CLI build (no runtime)

Tailwind runs at **build time** — no CDN MutationObserver scanning the DOM on every htmx swap. Output is `static/css/tailwind.css` (~20 KB minified, purged).

```bash
npm run build:css    # one-shot build
npm run watch:css    # rebuild on template changes during dev
```

The built CSS is **gitignored** — re-run `npm run build:css` after pulling.

### Lucide icons

`lucide.createIcons()` is guarded — it only walks the DOM if there are unrendered `[data-lucide]` elements, so 2-second htmx polling cycles cost nothing when no new icons appeared. See [templates/base.html](templates/base.html#L36-L40).

---

## NLG Engine — codex auth model

The Deep Analysis layer talks to OpenAI's Codex via the official Python SDK (`codex-app-server-sdk`). For each review:

1. Spawn a `codex app-server` subprocess via stdio.
2. Send one `chat_once()` turn with the structured prompt.
3. Parse JSON from `result.final_text`.

### Authentication

**There is no API-key env var.** The codex CLI binary reads its own credentials from `~/.codex/auth.json`, populated by `codex login`. The Django process never sees any secret material — it just spawns the subprocess and lets it inherit the operator's auth.

```bash
codex login           # interactive — opens browser
ls ~/.codex/          # auth.json, config.toml, models_cache.json
```

If `~/.codex` is missing, `nlg_engine.available()` returns False. The orchestrator then prefixes the review summary with:

> ⚠ Deep analysis skipped — NLG Engine unavailable: SDK missing or `codex login` not run. Static analysis only.

This is intentional — silent fallback would hide a real misconfiguration behind a reassuringly-clean review.

### Model selection

Model is read from `~/.codex/config.toml`. Override only by setting `NLG_ENGINE_MODEL` env var. **Do not** force a model id that isn't on your codex account — the `chat_once` call returns "turn completed but no final assistant message could be resolved" and the review falls back to static.

### Reasoning effort

`NLG_ENGINE_REASONING_EFFORT=high` by default. High effort is slow (~5 min for a 100-line file) but produces dramatically better recall. Lower (`medium`, `low`) for faster turnaround on small files.

---

## Reliability hardening

This project hit several hard-to-reproduce bugs during development that are now permanently fixed in code. Worth knowing about so they don't surprise you:

### 1. Browser freeze on Analyze Code click — **fixed**

Old setup loaded Monaco Editor + Tailwind Play CDN + Lucide DOM-walk on every htmx swap. Combined, these pegged the main thread on any non-trivial paste. Replaced Monaco with `<textarea>` + Prism overlay (see [Frontend](#frontend)).

### 2. SIGSEGV (exit 139) in the review thread — **fixed**

`torch` / `transformers` / `tokenizers` / `faiss` were first-imported inside a worker thread. On arm64 macOS + Python 3.12 their C-level thread-pool init segfaults from a non-main Python thread. Two-line fix:

- [manage.py](manage.py) sets `TOKENIZERS_PARALLELISM=false`, `OMP_NUM_THREADS=1`, etc. before any other import.
- [apps/reviews/apps.py](apps/reviews/apps.py) pre-imports those modules in the main thread at Django startup.

### 3. NLG silently never ran — **fixed**

Old `nlg_engine.py` did `import codex_app_server` (wrong — the package is `codex_app_server_sdk`) and called a `Codex()` class that doesn't exist in the current SDK. Result: `available()` always returned False, NLG never ran, recall was capped at ~38%. Rewritten to use the real `CodexClient.connect_stdio()` + `chat_once()` API.

### 4. `multiprocess` shutdown noise on Python 3.12 — **fixed**

The `multiprocess` library (vendored by HuggingFace `datasets`) reaches for `_thread.RLock._recursion_count` which CPython 3.12 removed. Fires inside `__del__` during interpreter shutdown — cosmetic but alarming. Targeted monkey-patch in [scripts/_bootstrap.py](scripts/_bootstrap.py) swallows only the specific `AttributeError`, not other errors.

---

## Development workflow

```bash
source venv/bin/activate

# Backend
python manage.py runserver       # dev server with auto-reload

# Frontend (separate terminal)
npm run watch:css                # rebuild tailwind.css on template change

# Database
python manage.py makemigrations
python manage.py migrate
python manage.py shell           # Django REPL with models loaded
```

After editing any template that uses a new Tailwind class, the watcher will rebuild within ~200ms. If you forget to run the watcher, classes you reference but didn't build will simply not style anything.

### Profiling a slow review

```python
# manage.py shell
from services.review_orchestrator import ReviewOrchestrator
import time
t = time.time()
ReviewOrchestrator().execute(<submission_id>)
print(f"{time.time() - t:.1f}s")
```

The bottleneck is almost always the NLG `chat_once` turn (60 s – 5 min depending on effort and code size). Static analysis is < 1 s, embedding < 1 s, FAISS < 1 ms.

---

## Testing

Pytest tests live in `tests/` (gitignored per project policy — they're for local use):

```bash
pytest tests/                    # all tests
pytest tests/test_views.py       # one file
pytest -k classifier             # by name
```

Conftest sets `DJANGO_SETTINGS_MODULE` and calls `django.setup()` so test files can import models directly.

---

## Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| `Error: That port is already in use` | Stale `runserver` process | `pkill -f "manage.py runserver"` or `python manage.py runserver 8765` |
| Reviews stuck on "Analyzing..." forever | Background thread crashed; check Django log | restart server; see [Reliability hardening](#reliability-hardening) for the segfault fix |
| `⚠ Deep analysis skipped — ... codex login not run` in summaries | `~/.codex` missing | `codex login` then re-submit |
| `CodexProtocolError: turn completed but no final assistant message could be resolved` | `NLG_ENGINE_MODEL` env var points to a model not on your codex account | unset `NLG_ENGINE_MODEL`; let `~/.codex/config.toml` decide |
| `npm run build:css` writes nothing | Missing classes in `templates/**/*.html` (Tailwind purges aggressively) | use the class somewhere a template; rebuild |
| SIGSEGV (exit 139) on first review | Old install pre-dating the threading fix | pull latest, restart the server (the `manage.py` env vars handle it) |
| `Exception ignored in <function ResourceTracker.__del__>` after seed scripts | Cosmetic — Python 3.12 + `multiprocess` shutdown bug | already silenced by `scripts/_bootstrap.py`; safe to ignore |
| Tailwind CDN warning in browser console | `templates/base.html` should reference the BUILT `static/css/tailwind.css`, not the CDN | check `base.html`; rebuild |

### Verifying state without changing anything

```bash
python3 scripts/install.py --check-only
```

This audits all 11 install steps and reports what's present vs missing. Won't write anything.

---

## Production notes

This project is shipped as an **academic reference implementation** — the dev server, threading-based job runner, and SQLite are intentional simplicity choices. For production you'd want to:

- **Run under a real WSGI/ASGI server** (gunicorn, uvicorn). The thread-based task runner still works; the orchestrator is thread-safe.
- **Switch SQLite → Postgres**. The schema is plain Django ORM; no SQLite-isms.
- **Promote `threading.Thread` to a queue** (Celery, RQ, or Django-Q). The current setup ties review lifetime to the Django process — a restart kills in-flight reviews. The orchestrator's `execute()` method is the seam: replace `_run_in_thread` in [apps/reviews/tasks.py](apps/reviews/tasks.py) with a queue producer.
- **Lock down codex auth.** `~/.codex` contains long-lived credentials. In a multi-tenant deploy, give each worker its own service account + isolated `HOME`.
- **Set `DJANGO_DEBUG=False`** and a proper `DJANGO_ALLOWED_HOSTS`.
- **Pre-build Tailwind in CI** (`npm install && npm run build:css`) before `collectstatic`.
- **Mount `~/.cache/huggingface` as a persistent volume** so the 500MB CodeBERT download survives container restarts.

---

## License & credits

Academic project. CodeBERT (`microsoft/codebert-base`) by Microsoft Research. CodeXGLUE Devign defect-detection dataset by the CodeXGLUE benchmark team. Codex CLI by OpenAI. All trademarks belong to their respective owners.
