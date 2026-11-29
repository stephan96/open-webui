"""Browser check of the AI lock UI against a THROWAWAY dev instance (fresh DB: first signup becomes admin).

Run in the Playwright image with host networking, e.g.:
    docker run --rm --network host -v "$PWD/scripts/note-ai-lock:/s" -v /tmp/shots:/shots \
        mcr.microsoft.com/playwright/python:v1.49.0-noble python /s/ui_check.py http://127.0.0.1:3099 /shots
"""

import json
import sys
import urllib.request
import uuid

from playwright.sync_api import expect, sync_playwright

BASE, SHOTS = sys.argv[1].rstrip('/'), sys.argv[2]
PASSWORD = 'Ui-' + uuid.uuid4().hex
failures = 0


def report(name, ok, detail=''):
    global failures
    failures += 0 if ok else 1
    print(f'{"PASS" if ok else "FAIL"}  {name}  {detail}'.rstrip(), flush=True)


def call(method, path, token=None, body=None):
    req = urllib.request.Request(BASE + path, method=method, headers={'Content-Type': 'application/json'})
    if token:
        req.add_header('Authorization', f'Bearer {token}')
    with urllib.request.urlopen(req, json.dumps(body).encode() if body is not None else None, timeout=60) as res:
        return json.loads(res.read())


admin = call('POST', '/api/v1/auths/signup', body={'name': 'Admin', 'email': 'admin@ui.local', 'password': PASSWORD})
tokens = {'admin': admin['token']}
ids = {'admin': admin['id']}
for name in ('owner', 'writer'):
    call(
        'POST',
        '/api/v1/auths/add',
        tokens['admin'],
        {'name': name, 'email': f'{name}@ui.local', 'password': PASSWORD, 'role': 'user'},
    )
    res = call('POST', '/api/v1/auths/signin', body={'email': f'{name}@ui.local', 'password': PASSWORD})
    tokens[name], ids[name] = res['token'], res['id']

note = call(
    'POST',
    '/api/v1/notes/create',
    tokens['owner'],
    {'title': 'UI lock test', 'data': {'content': {'json': None, 'html': '<p>hello</p>', 'md': 'hello'}}},
)
call(
    'POST',
    f'/api/v1/notes/{note["id"]}/access/update',
    tokens['admin'],
    {
        'access_grants': [
            {'principal_type': 'user', 'principal_id': ids['writer'], 'permission': 'read'},
            {'principal_type': 'user', 'principal_id': ids['writer'], 'permission': 'write'},
        ]
    },
)
NOTE_URL = f'{BASE}/notes/{note["id"]}'
LOCK_LABEL = 'Locked against AI edits'


def open_note(browser, who):
    # Explicit locale: headless Chromium without one makes the notes list throw
    # "Incorrect locale information provided" (also on unmodified upstream v0.13.5).
    context = browser.new_context(viewport={'width': 1400, 'height': 900}, locale='en-US', timezone_id='Europe/Berlin')
    context.add_init_script(f'window.localStorage.setItem("token", {json.dumps(tokens[who])})')
    page = context.new_page()
    page.goto(NOTE_URL)
    page.get_by_role('button', name='Note Menu').first.wait_for(timeout=60000)
    dismiss_changelog(page)
    return context, page


def dismiss_changelog(page):
    """First login shows a "What's New" modal that intercepts clicks."""
    page.wait_for_timeout(1500)
    dialog = page.get_by_role('dialog', name="What's New in Open WebUI")
    for _ in range(3):
        if dialog.count() == 0:
            return
        page.keyboard.press('Escape')
        page.wait_for_timeout(500)
    if dialog.count():
        dialog.get_by_role('button').filter(has_text="Okay, Let's Go!").first.click()


def menu_item(page, text):
    return page.get_by_text(text, exact=True)


def open_menu(page):
    page.get_by_role('button', name='Note Menu').first.click()
    page.wait_for_timeout(400)


def is_locked():
    return call('GET', f'/api/v1/notes/{note["id"]}', tokens['owner'])['meta'].get('ai_lock', {}).get('locked') is True


with sync_playwright() as p:
    browser = p.chromium.launch()

    # Owner: toggle visible, lock, header icon appears, list icon appears.
    ctx, page = open_note(browser, 'owner')
    report('owner: header icon hidden while unlocked', page.get_by_label(LOCK_LABEL).count() == 0)
    open_menu(page)
    item = menu_item(page, 'Lock against AI edits')
    report('owner: menu shows "Lock against AI edits"', item.count() == 1)
    page.screenshot(path=f'{SHOTS}/1-owner-menu-unlocked.png')
    item.click()
    expect(page.get_by_label(LOCK_LABEL).first).to_be_visible(timeout=10000)
    report('owner: header lock icon visible after locking', True)
    report('owner: lock persisted on server', is_locked())
    page.get_by_label(LOCK_LABEL).first.hover()
    page.wait_for_timeout(600)
    page.screenshot(path=f'{SHOTS}/2-owner-locked-header.png')
    page.goto(f'{BASE}/notes')
    page.locator('[data-note-item]').first.wait_for(timeout=60000)
    page.wait_for_timeout(500)
    report('owner: notes list shows lock icon', page.get_by_label(LOCK_LABEL).count() >= 1)
    page.screenshot(path=f'{SHOTS}/3-owner-list.png')
    ctx.close()

    # Shared Write user: sees the lock icon, but no toggle.
    ctx, page = open_note(browser, 'writer')
    report('writer: header lock icon visible', page.get_by_label(LOCK_LABEL).count() >= 1)
    open_menu(page)
    report(
        'writer: lock toggle hidden',
        menu_item(page, 'Lock against AI edits').count() == 0 and menu_item(page, 'Unlock for AI edits').count() == 0,
    )
    page.screenshot(path=f'{SHOTS}/4-writer-menu.png')
    ctx.close()

    # Admin (not owner): toggle visible, unlock works, icon disappears.
    ctx, page = open_note(browser, 'admin')
    open_menu(page)
    item = menu_item(page, 'Unlock for AI edits')
    report('admin: menu shows "Unlock for AI edits"', item.count() == 1)
    page.screenshot(path=f'{SHOTS}/5-admin-menu-locked.png')
    item.click()
    expect(page.get_by_label(LOCK_LABEL)).to_have_count(0, timeout=10000)
    report('admin: header icon gone after unlocking', True)
    report('admin: unlock persisted on server', not is_locked())

    # Socket sync: a lock set elsewhere (owner via API) reaches the open admin editor.
    call('POST', f'/api/v1/notes/{note["id"]}/update', tokens['owner'], {'meta': {'ai_lock': {'locked': True}}})
    try:
        expect(page.get_by_label(LOCK_LABEL).first).to_be_visible(timeout=10000)
        report('admin: lock set by owner elsewhere appears live (socket)', True)
    except AssertionError as e:
        report('admin: lock set by owner elsewhere appears live (socket)', False, str(e)[:200])
    # Local state must survive a later ordinary content save event.
    call(
        'POST',
        f'/api/v1/notes/{note["id"]}/update',
        tokens['writer'],
        {'data': {'content': {'json': None, 'html': '<p>edited</p>', 'md': 'edited'}}},
    )
    page.wait_for_timeout(2000)
    report('admin: lock icon survives a later content-save event', page.get_by_label(LOCK_LABEL).count() >= 1)
    page.screenshot(path=f'{SHOTS}/6-admin-after-socket.png')
    ctx.close()
    browser.close()

print(f'\n{"ALL UI CHECKS PASSED" if not failures else f"{failures} UI CHECK(S) FAILED"}')
sys.exit(1 if failures else 0)
