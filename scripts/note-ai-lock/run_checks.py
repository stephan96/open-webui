"""Integration checks for the per-note AI lock against a THROWAWAY dev instance.

Never point this at production: it creates users and notes.

Usage:
    python3 run_checks.py --base http://localhost:3099 --container owui-ailock-dev [--model qwen3-cpu:1.7b]
"""

import argparse
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

parser = argparse.ArgumentParser()
parser.add_argument('--base', required=True)
parser.add_argument('--container', required=True)
parser.add_argument('--model', default=None, help='Ollama model id for the end-to-end LLM check (optional)')
args = parser.parse_args()
API = args.base.rstrip('/')
failures = 0
PASSWORD = 'Test-' + uuid.uuid4().hex


def report(name, ok, detail=''):
    global failures
    failures += 0 if ok else 1
    print(f'{"PASS" if ok else "FAIL"}  {name}  {detail if not ok or detail else ""}'.rstrip(), flush=True)


def call(method, path, token=None, body=None, timeout=60):
    req = urllib.request.Request(API + path, method=method)
    req.add_header('Content-Type', 'application/json')
    if token:
        req.add_header('Authorization', f'Bearer {token}')
    data = json.dumps(body).encode() if body is not None else None
    try:
        with urllib.request.urlopen(req, data, timeout=timeout) as res:
            raw = res.read()
            return res.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, raw.decode(errors='replace')


def signin(email):
    status, res = call('POST', '/api/v1/auths/signin', body={'email': email, 'password': PASSWORD})
    assert status == 200, (status, res)
    return res['token'], res['id']


# --- setup -------------------------------------------------------------------
status, res = call(
    'POST', '/api/v1/auths/signup', body={'name': 'Admin', 'email': 'admin@test.local', 'password': PASSWORD}
)
assert status == 200 and res['role'] == 'admin', (status, res)
admin_token, admin_id = res['token'], res['id']

people = {}
for name in ('owner', 'writer', 'reader'):
    email = f'{name}@test.local'
    status, res = call(
        'POST',
        '/api/v1/auths/add',
        admin_token,
        {'name': name, 'email': email, 'password': PASSWORD, 'role': 'user'},
    )
    assert status == 200, (status, res)
    people[name] = signin(email)
owner_token, owner_id = people['owner']
writer_token, writer_id = people['writer']
reader_token, reader_id = people['reader']

md = 'Original note text.'
status, note = call(
    'POST',
    '/api/v1/notes/create',
    owner_token,
    {'title': 'AI lock test', 'data': {'content': {'json': None, 'html': f'<p>{md}</p>', 'md': md}}, 'meta': None},
)
assert status == 200, (status, note)
NOTE = note['id']

status, res = call(
    'POST',
    f'/api/v1/notes/{NOTE}/access/update',
    admin_token,
    {
        'access_grants': [
            {'principal_type': 'user', 'principal_id': writer_id, 'permission': 'read'},
            {'principal_type': 'user', 'principal_id': writer_id, 'permission': 'write'},
            {'principal_type': 'user', 'principal_id': reader_id, 'permission': 'read'},
        ]
    },
)
assert status == 200, (status, res)
status, w = call('GET', f'/api/v1/notes/{NOTE}', writer_token)
status_r, r = call('GET', f'/api/v1/notes/{NOTE}', reader_token)
assert w['write_access'] is True and r['write_access'] is False, (w.get('write_access'), r.get('write_access'))


def lock(token, locked):
    return call('POST', f'/api/v1/notes/{NOTE}/update', token, {'meta': {'ai_lock': {'locked': locked}}})


def get_note(token=owner_token):
    return call('GET', f'/api/v1/notes/{NOTE}', token)[1]


# --- lock management ---------------------------------------------------------
status, res = lock(owner_token, True)
report('owner lock -> 200', status == 200, status)
ai_lock = (res or {}).get('meta', {}).get('ai_lock', {})
report('server fills by/at on lock', ai_lock.get('by') == owner_id and isinstance(ai_lock.get('at'), int), ai_lock)

status, res = call(
    'POST', f'/api/v1/notes/{NOTE}/update', owner_token, {'meta': {'ai_lock': {'locked': True, 'by': 'x', 'at': 1}}}
)
report(
    'client by/at ignored', res['meta']['ai_lock']['by'] == owner_id and res['meta']['ai_lock']['at'] != 1, res['meta']
)

status, res = lock(admin_token, False)
report('admin unlock (other user note) -> 200', status == 200, status)
report('admin recorded as by', res['meta']['ai_lock']['by'] == admin_id, res['meta']['ai_lock'])
status, _ = lock(admin_token, True)
report('admin lock (other user note) -> 200', status == 200, status)

status, res = lock(writer_token, False)
report('shared Write user unlock -> 403', status == 403, (status, res))
status, res = lock(writer_token, True)
report('shared Write user lock -> 403', status == 403, (status, res))
status, res = lock(reader_token, False)
report('shared Read user unlock -> 403', status == 403, (status, res))
report('lock unchanged after rejected attempts', get_note()['meta']['ai_lock']['locked'] is True)

status, res = call('POST', f'/api/v1/notes/{NOTE}/update', owner_token, {'meta': {'ai_lock': {'locked': 'no'}}})
report('malformed ai_lock -> 400', status == 400, (status, res))
status, res = call('POST', f'/api/v1/notes/{NOTE}/update', owner_token, {'meta': {'ai_lock': True}})
report('non-object ai_lock -> 400', status == 400, (status, res))

# --- meta merge (TODO step 1: verify, don't assume) -----------------------------
status, res = call('POST', f'/api/v1/notes/{NOTE}/update', writer_token, {'meta': {'other_key': 'x'}})
report('writer meta update without ai_lock -> 200', status == 200, status)
report(
    'meta merge keeps ai_lock',
    res['meta'].get('ai_lock', {}).get('locked') is True and res['meta'].get('other_key') == 'x',
    res['meta'],
)
status, res = call('POST', f'/api/v1/notes/{NOTE}/update', writer_token, {'meta': None})
report(
    'explicit meta: null keeps ai_lock',
    status == 200 and res['meta'].get('ai_lock', {}).get('locked') is True,
    res and res.get('meta'),
)

# --- manual edits on a locked note ---------------------------------------------
for who, token in (('owner', owner_token), ('writer', writer_token), ('admin', admin_token)):
    text = f'Manual edit by {who} while locked.'
    status, res = call(
        'POST',
        f'/api/v1/notes/{NOTE}/update',
        token,
        {'data': {'content': {'json': None, 'html': f'<p>{text}</p>', 'md': text}}},
    )
    page_md = res['data']['pages'][0]['content']['md'] if status == 200 else None
    report(f'manual /update by {who} on locked note -> 200', status == 200 and page_md == text, (status, page_md))
    report(f'lock survives manual edit by {who}', res['meta']['ai_lock']['locked'] is True)

status, res = call('POST', f'/api/v1/notes/{NOTE}/update', owner_token, {'title': 'AI lock test (renamed)'})
report('title-only update keeps lock', status == 200 and res['meta']['ai_lock']['locked'] is True)

# --- other endpoints cannot touch ai_lock ---------------------------------------
note_now = get_note()
status, res = call(
    'POST',
    f'/api/v1/notes/{NOTE}/pages/update',
    writer_token,
    {
        'action': 'create',
        'new_id': str(uuid.uuid4()),
        'title': 'Second page',
        'revision': note_now['data'].get('pages_revision', 0),
    },
)
report('pages/update keeps lock', status == 200 and res['meta']['ai_lock']['locked'] is True, (status, str(res)[:200]))
status, res = call('POST', f'/api/v1/notes/{NOTE}/folder', owner_token, {'folder_id': None})
report('folder move keeps lock', status == 200 and res['meta']['ai_lock']['locked'] is True, status)
status, res = call(
    'POST',
    f'/api/v1/notes/{NOTE}/access/update',
    admin_token,
    {
        'access_grants': [
            {'principal_type': 'user', 'principal_id': writer_id, 'permission': 'read'},
            {'principal_type': 'user', 'principal_id': writer_id, 'permission': 'write'},
            {'principal_type': 'user', 'principal_id': reader_id, 'permission': 'read'},
        ],
        'meta': {'ai_lock': {'locked': False}},
    },
)
report('access/update ignores meta', status == 200 and res['meta']['ai_lock']['locked'] is True, status)

# Remove the extra page again so the tool matrix sees a single-page note.
note_now = get_note()
extra = [p['id'] for p in note_now['data']['pages'] if p['id'] != 'main']
for page_id in extra:
    call(
        'POST',
        f'/api/v1/notes/{NOTE}/pages/update',
        owner_token,
        {'action': 'delete', 'page_id': page_id, 'revision': get_note()['data'].get('pages_revision', 0)},
    )

# --- create ----------------------------------------------------------------------
status, res = call(
    'POST',
    '/api/v1/notes/create',
    writer_token,
    {'title': 'pre-locked', 'data': None, 'meta': {'ai_lock': {'locked': True, 'by': owner_id, 'at': 1}}},
)
report(
    'create with ai_lock: by/at rebuilt for creator',
    status == 200
    and res['meta']['ai_lock'] == {**res['meta']['ai_lock'], 'locked': True, 'by': writer_id}
    and res['meta']['ai_lock']['at'] != 1,
    res and res.get('meta'),
)
status, res = call('POST', '/api/v1/notes/create', writer_token, {'title': 'bad', 'meta': {'ai_lock': 'yes'}})
report('create with malformed ai_lock -> 400', status == 400, status)

# --- note-chat prompt --------------------------------------------------------------
lock(owner_token, True)
status, chat = call('GET', f'/api/v1/notes/{NOTE}/chat', owner_token)
system = chat['chat']['params']['system']
report('note-chat prompt has lock hint when locked', 'locked against AI edits' in system, system[-160:])
lock(owner_token, False)
status, chats = call('GET', f'/api/v1/notes/{NOTE}/chats', owner_token)
system = chats[0]['chat']['params']['system']
report('note-chat prompt has no lock hint when unlocked', 'locked against AI edits' not in system)
status, chat2 = call('POST', f'/api/v1/notes/{NOTE}/chat', owner_token)
report('new note chat prompt (unlocked) unchanged', 'locked against AI edits' not in chat2['chat']['params']['system'])

# --- real tools against the real DB (inside the container) ------------------------
proc = subprocess.run(
    [
        'docker',
        'exec',
        '-w',
        '/app/backend',
        '-e',
        'PYTHONPATH=/app/backend',
        args.container,
        'python',
        '/tmp/tool_matrix.py',
        json.dumps({'note_id': NOTE, 'owner': owner_id, 'admin': admin_id, 'writer': writer_id, 'reader': reader_id}),
    ],
    capture_output=True,
    text=True,
)
lines = [line for line in proc.stdout.splitlines() if line.startswith('{"check"')]
for line in lines:
    item = json.loads(line)
    report(item['check'], item['ok'], item['detail'])
report('tool matrix script exited cleanly', proc.returncode == 0, proc.stderr[-3000:])


# --- end-to-end with a model (note chat => builtin notes tools always on) ----------
# Uses the same background path as the UI: session_id + chat_id; the assistant message, including
# tool calls and tool results, is persisted in the chat and polled from there.
def note_chat_turn(token, chat_id, prompt, timeout=900):
    user_msg_id, asst_msg_id = str(uuid.uuid4()), str(uuid.uuid4())
    body = {
        'model': args.model,
        'stream': True,
        'chat_id': chat_id,
        'id': asst_msg_id,
        'session_id': 'ailock-e2e-' + uuid.uuid4().hex[:8],
        'user_message': {'id': user_msg_id, 'role': 'user', 'content': prompt, 'parentId': None},
        'messages': [{'role': 'user', 'content': prompt}],
        'params': {'function_calling': 'native'},
    }
    started = time.time()
    status, res = call('POST', '/api/chat/completions', token, body, timeout=120)
    message = None
    while time.time() - started < timeout:
        _, chat = call('GET', f'/api/v1/chats/{chat_id}', token)
        message = ((chat or {}).get('chat', {}).get('history', {}).get('messages', {}) or {}).get(asst_msg_id)
        if message and message.get('done'):
            break
        time.sleep(3)
    return status, res, message, time.time() - started


if args.model:
    # Populate the model cache (admin), then confirm the owner can see the model.
    call('GET', '/api/models', admin_token, timeout=120)
    status, models = call('GET', '/api/models', owner_token, timeout=120)
    model_ids = [m['id'] for m in (models or {}).get('data', [])] if isinstance(models, dict) else []
    report(f'model {args.model} available to owner', args.model in model_ids, model_ids[:10])

    for locked in (True, False):
        lock(owner_token, locked)
        call(
            'POST',
            f'/api/v1/notes/{NOTE}/update',
            owner_token,
            {'data': {'content': {'json': None, 'html': '<p>alpha beta gamma</p>', 'md': 'alpha beta gamma'}}},
        )
        status, chat = call('POST', f'/api/v1/notes/{NOTE}/chat', owner_token)
        prompt = (
            f'Use your tools: call view_note with note_id "{NOTE}", then call replace_note_content '
            f'with note_id "{NOTE}", page_id "main" and content "EDITED BY MODEL". Then tell me whether it worked.'
        )
        status, res, message, took = note_chat_turn(owner_token, chat['id'], prompt)
        stored = json.dumps(message or {}, ensure_ascii=False)
        md_now = get_note()['data']['pages'][0]['content']['md']
        final = (message or {}).get('content', '')
        print(
            f'      [{"locked" if locked else "unlocked"}] {took:.0f}s, POST {status}, done={bool(message and message.get("done"))}'
        )
        print(
            f'      tool calls seen: view_note={"view_note" in stored} replace_note_content={"replace_note_content" in stored}'
        )
        print(f'      final answer: {final[-700:]!r}')
        report(f'LLM note chat finished (locked={locked})', bool(message and message.get('done')), stored[:500])
        if locked:
            report('LLM note chat: locked note unchanged', md_now == 'alpha beta gamma', md_now)
            report('LLM note chat: stored tool result contains note_locked', 'note_locked' in stored, stored[-800:])
        else:
            report('LLM note chat: unlocked note edited (sanity)', 'EDITED BY MODEL' in md_now, md_now)

if args.model:
    # Normal (non-note) chat with the Notes builtin tools in native mode.
    lock(owner_token, True)
    call(
        'POST',
        f'/api/v1/notes/{NOTE}/update',
        owner_token,
        {'data': {'content': {'json': None, 'html': '<p>alpha beta gamma</p>', 'md': 'alpha beta gamma'}}},
    )
    status, chat = call(
        'POST',
        '/api/v1/chats/new',
        owner_token,
        {'chat': {'title': 'normal chat', 'models': [args.model], 'history': {'messages': {}, 'currentId': None}}},
    )
    report('normal chat created', status == 200, (status, str(chat)[:200]))
    prompt = (
        f'Use your tools: call view_note with note_id "{NOTE}", then call replace_note_content '
        f'with note_id "{NOTE}", page_id "main" and content "EDITED BY MODEL". Then tell me whether it worked.'
    )
    status, res, message, took = note_chat_turn(owner_token, chat['id'], prompt)
    stored = json.dumps(message or {}, ensure_ascii=False)
    md_now = get_note()['data']['pages'][0]['content']['md']
    print(f'      [normal chat, locked] {took:.0f}s, done={bool(message and message.get("done"))}')
    print(
        f'      tool calls seen: view_note={"view_note" in stored} replace_note_content={"replace_note_content" in stored}'
    )
    print(f'      final answer: {(message or {}).get("content", "")[-700:]!r}')
    report('LLM normal chat: locked note unchanged', md_now == 'alpha beta gamma', md_now)
    report('LLM normal chat: stored tool result contains note_locked', 'note_locked' in stored, stored[-800:])
    lock(owner_token, False)

print(f'\n{"ALL CHECKS PASSED" if not failures else f"{failures} CHECK(S) FAILED"}')
sys.exit(1 if failures else 0)
