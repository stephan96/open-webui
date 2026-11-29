"""Run inside an Open WebUI container: exercises the real builtin tools against the real DB.

Usage: python tool_matrix.py '<json with note_id, owner, admin, writer, reader ids>'
Prints one JSON line per check and exits non-zero on any failure.
"""

import asyncio
import json
import sys

from starlette.requests import Request

from open_webui.main import app
from open_webui.models.notes import NoteUpdateForm, Notes
from open_webui.socket.main import document_save_handler
from open_webui.tools.builtin import replace_note_content, view_note

ids = json.loads(sys.argv[1])
NOTE = ids['note_id']
USERS = {
    'owner': {'id': ids['owner'], 'role': 'user'},
    'admin': {'id': ids['admin'], 'role': 'admin'},
    'writer': {'id': ids['writer'], 'role': 'user'},
    'reader': {'id': ids['reader'], 'role': 'user'},
}
failures = 0


def request():
    return Request({'type': 'http', 'app': app, 'method': 'POST', 'path': '/', 'headers': []})


def report(name, ok, detail):
    global failures
    failures += 0 if ok else 1
    print(json.dumps({'check': name, 'ok': ok, 'detail': detail}), flush=True)


async def set_lock(locked: bool):
    await Notes.update_note_by_id(NOTE, NoteUpdateForm(meta={'ai_lock': {'locked': locked, 'by': 'setup', 'at': 0}}))


async def content():
    return (await Notes.get_note_by_id(NOTE)).data['pages'][0]['content']['md']


async def tool_replace(user_key: str, text: str):
    req = request()
    viewed = json.loads(await view_note(NOTE, __request__=req, __user__=USERS[user_key]))
    result = json.loads(
        await replace_note_content(NOTE, content=text, page_id='main', __request__=req, __user__=USERS[user_key])
    )
    return viewed, result


async def main():
    matrix = [
        ('owner', False, 'success'),
        ('owner', True, 'note_locked'),
        ('admin', False, 'success'),
        ('admin', True, 'note_locked'),
        ('writer', True, 'note_locked'),
        ('writer', False, 'success'),
        ('reader', True, 'write_access_denied'),
        ('reader', False, 'write_access_denied'),
    ]
    for i, (user_key, locked, expected) in enumerate(matrix):
        await set_lock(locked)
        before = await content()
        text = f'tool edit {i} by {user_key}'
        viewed, result = await tool_replace(user_key, text)
        after = await content()
        got = 'success' if result.get('status') == 'success' else result.get('code')
        changed = after != before
        ok = got == expected and changed == (expected == 'success')
        report(
            f'replace_note_content {user_key} locked={locked}',
            ok,
            {'expected': expected, 'got': got, 'content_changed': changed, 'view_locked': viewed.get('locked')},
        )
        if 'locked' in viewed:
            report(f'view_note locked flag {user_key} locked={locked}', viewed['locked'] is locked, viewed['locked'])

    # Collaborative (Yjs) save path used by the editor must keep working on a locked note.
    await set_lock(True)
    main_page = (await Notes.get_note_by_id(NOTE)).data['pages'][0]
    saved = await document_save_handler(
        f'note:{NOTE}:page:main:{main_page.get("generation", 0)}',
        {'content': {'json': None, 'html': '<p>socket save while locked</p>', 'md': 'socket save while locked'}},
        USERS['writer'],
    )
    report(
        'socket document save (writer) on locked note',
        bool(saved) and await content() == 'socket save while locked',
        await content(),
    )
    note = await Notes.get_note_by_id(NOTE)
    report('lock survives socket save', (note.meta or {}).get('ai_lock', {}).get('locked') is True, note.meta)

    await set_lock(False)
    sys.exit(1 if failures else 0)


asyncio.run(main())
