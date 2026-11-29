# Per-note AI lock: upgrade and rollback notes

This is a local patch on top of Open WebUI `v0.13.5` (`926f826`), on the branch `feature/note-ai-lock`.
The patch file is `note-ai-lock-v0.13.5.patch`, and the image is `open-webui:v0.13.5-ailock`.

## What the patch does

- `note.meta.ai_lock = {"locked": bool, "by": user_id, "at": epoch_seconds}`. It needs no migration and uses the existing `meta` JSON column.
- The builtin tool `replace_note_content` returns `{"code": "note_locked"}` for locked notes. This applies to everyone, admins included.
- `view_note` returns `locked`.
- Only the note owner or an admin can change `ai_lock` through `POST /api/v1/notes/{id}/update`. The server sets `by` and `at`.
- Manual edits are unaffected. That covers the editor (Yjs socket save), `/update`, page operations and rename.
- Note chats get a system-prompt hint while the note is locked.
- UI: a lock toggle in the note menu (owner or admin only), plus lock icons in the editor header and the notes list.

## Rolling back

1. In `/home/stephan/docker/open-webui-claude/docker-compose.yml`, set the `open-webui` service back to
   `image: ghcr.io/open-webui/open-webui:v0.13.5`.
2. Run `docker compose up -d open-webui`.

The `meta.ai_lock` keys stay in the database. Upstream ignores them: it neither reads nor removes them. After a rollback, though,
**locked notes are editable by models again**.

## Rebasing onto a new release

```bash
cd /home/stephan/git/open-webui
git fetch --tags origin
git switch feature/note-ai-lock
git rebase --onto vX.Y.Z v0.13.5 feature/note-ai-lock   # or: git switch -c feature/note-ai-lock-X.Y.Z vX.Y.Z && git am note-ai-lock-v0.13.5.patch
```

Each commit is small and self-contained, so conflicts usually stay local to one function. After the rebase:

```bash
uvx ruff format --check backend && uvx ruff check --select=F --ignore=F401,F403,F405,F541,F811,F841 backend
# unit tests (inside the built image; pytest is not part of it):
docker run --rm --entrypoint sh open-webui:vX.Y.Z-ailock -c \
  'pip install -q pytest pytest-asyncio && cd /app/backend && python -m pytest -q open_webui/test/notes/test_ai_lock.py'
# integration checks against a THROWAWAY instance (never production; fresh volume, first signup = admin).
# --model runs the LLM end-to-end checks (note chat + normal chat); the instance needs
# BYPASS_MODEL_ACCESS_CONTROL=true and OLLAMA_BASE_URL for that.
docker run -d --name owui-ailock-dev -p 127.0.0.1:3099:8080 --add-host=host.docker.internal:host-gateway \
  -v owui-ailock-dev-data:/app/backend/data -e WEBUI_SECRET_KEY=$(openssl rand -hex 32) \
  -e OLLAMA_BASE_URL=http://host.docker.internal:11434 -e BYPASS_MODEL_ACCESS_CONTROL=true open-webui:vX.Y.Z-ailock
docker cp scripts/note-ai-lock/tool_matrix.py owui-ailock-dev:/tmp/tool_matrix.py
python3 scripts/note-ai-lock/run_checks.py --base http://127.0.0.1:3099 --container owui-ailock-dev --model qwen3-cpu:1.7b
# browser checks (needs another fresh instance, because the first signup must succeed):
docker run --rm --network host -v "$PWD/scripts/note-ai-lock:/s:ro" -v /tmp/shots:/shots \
  mcr.microsoft.com/playwright/python:v1.49.0-noble sh -c \
  'pip install -q playwright==1.49.0 && python /s/ui_check.py http://127.0.0.1:3099 /shots'
docker rm -f owui-ailock-dev && docker volume rm owui-ailock-dev-data
```

Build with the same arguments as the upstream `main` image (no CUDA, Ollama or slim variants):

```bash
docker build --build-arg BUILD_HASH=$(git rev-parse HEAD) --build-arg BUILD_CHANNEL=main -t open-webui:vX.Y.Z-ailock .
```

## Functions to re-check on every upgrade

| Where | What to verify |
|---|---|
| `backend/open_webui/tools/builtin.py` → `replace_note_content` | The `is_ai_locked(note)` early return sits directly after the write-access check, before `read_required`, revision checks and any write. It must have no role exception. The call `Notes.update_note_by_id(..., reject_ai_locked=True)` is still present, and `except NoteAiLocked` maps to `note_locked`. The `NoteUpdateForm` is still built from `data`/`title`/`page_*` only, never `meta`. |
| `builtin.py` → `view_note` | It still returns `'locked': is_ai_locked(note)`. |
| `builtin.py`, other tools | `grep -rn "Notes.update_note_by_id" backend`. Any **new** model-driven writer of existing notes must also respect the lock. At v0.13.5 the only callers are the `/update` router, the Yjs socket save (manual) and `replace_note_content`. |
| `backend/open_webui/models/notes.py` → `NoteTable.update_note_by_id` | `meta` is still merged shallowly (`{**note.meta, **changes['meta']}`). If upstream ever replaces `meta` wholesale, ordinary saves would drop the lock. The `reject_ai_locked` check still sits inside the CAS loop. |
| `backend/open_webui/routers/notes.py` → `update_note_by_id`, `create_new_note` | `resolve_ai_lock_meta(...)` runs after the write-access check. Also check that any new endpoint accepting `meta` goes through it. |
| `routers/notes.py` → note-chat prompts | All note-chat system prompts come from `note_chat_system_prompt(note)`. If upstream changes the prompt text, keep the unlocked text identical to upstream, because the code rewrites stored chat prompts whenever they differ. |
| `backend/open_webui/utils/access_control/notes.py` | `is_ai_locked` and `build_ai_lock`. |
| `src/lib/components/notes/NoteEditor.svelte` | Toggle wiring (`aiLocked`, `canManageAiLock`, `toggleAiLockHandler`), the header lock icon, and the `meta` sync in `noteEventHandler`, which is guarded by `updated_at`. |
| `src/lib/components/notes/Notes/NoteMenu.svelte`, `NoteItem.svelte` | The `onToggleAiLock`/`aiLocked` props and the list icon. |
| `src/lib/apis/notes/index.ts` | `setNoteAiLock`. |
| `src/lib/i18n/locales/en-US/translation.json` | The five new keys. Upstream CI's `npm run i18n:parse` would add them to every locale; this patch adds them to English only on purpose. |

## Known limits (by design, not fixed)

- "Insert into note" from a chat response is a manual user action and is not blocked.
- Custom Tools/Functions that call `Notes.update_note_by_id` directly bypass the lock.
- The lock does not prevent deleting a note.
- The model can still create **new** notes (`write_note`). The lock applies to existing notes only.
- A note chat that is already open keeps the system prompt it loaded until the note is reopened. Enforcement is server-side and takes effect immediately either way.
- Only `ai_lock.locked === true` counts as locked. Malformed values (for example from manual DB edits) read as unlocked. The API rejects malformed values with a 400 error, so they can only appear through direct DB edits.
