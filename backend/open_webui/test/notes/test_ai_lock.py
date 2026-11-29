"""Per-note AI lock: helper, replace_note_content enforcement, view_note flag, router guard.

Run inside the backend environment, e.g.:
    pytest -q backend/open_webui/test/notes/test_ai_lock.py
"""

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from open_webui.models.notes import NoteAiLocked, normalize_pages
from open_webui.tools import builtin
from open_webui.utils.access_control.notes import build_ai_lock, is_ai_locked

OWNER = {'id': 'owner', 'role': 'user'}
ADMIN = {'id': 'admin', 'role': 'admin'}
WRITER = {'id': 'writer', 'role': 'user'}
READER = {'id': 'reader', 'role': 'user'}


def make_note(locked: bool | None, user_id: str = 'owner', meta=...):
    if meta is ...:
        meta = None if locked is None else {'ai_lock': {'locked': locked, 'by': user_id, 'at': 1}}
    return SimpleNamespace(
        id='n1',
        user_id=user_id,
        title='T',
        meta=meta,
        folder_id=None,
        data=normalize_pages({'content': {'json': None, 'html': '', 'md': 'hello world'}}, 'T'),
        updated_at=1,
        created_at=1,
    )


def make_request():
    return SimpleNamespace(state=SimpleNamespace())


@pytest.fixture
def patched(monkeypatch):
    """Mock everything replace_note_content/view_note touch outside the lock logic."""
    state = SimpleNamespace(note=None, access={})
    notes = SimpleNamespace(
        get_note_by_id=AsyncMock(side_effect=lambda _id: state.note),
        update_note_by_id=AsyncMock(side_effect=lambda _id, form, **kw: state.note),
    )

    async def has_note_access(user_id, note, permission='read', db=None):
        if note.user_id == user_id:
            return True
        return permission in state.access.get(user_id, ())

    monkeypatch.setattr(builtin, 'Notes', notes)
    monkeypatch.setattr(builtin, 'has_note_access', has_note_access)
    monkeypatch.setattr(builtin.Users, 'get_user_by_id', AsyncMock(return_value=SimpleNamespace(id='x')))
    monkeypatch.setattr(builtin, 'has_access_to_note_files', AsyncMock(return_value=True))
    monkeypatch.setattr(builtin, 'close_changed_note_documents', AsyncMock())
    monkeypatch.setattr(builtin, '_emit_note_updated', AsyncMock())
    state.notes = notes
    return state


async def replace_after_view(user, request=None):
    request = request or make_request()
    await builtin.view_note('n1', __request__=request, __user__=user)
    return json.loads(
        await builtin.replace_note_content('n1', content='new text', page_id='main', __request__=request, __user__=user)
    )


# is_ai_locked / build_ai_lock


@pytest.mark.parametrize(
    'meta,expected',
    [
        (None, False),
        ({}, False),
        ({'other': 1}, False),
        ({'ai_lock': None}, False),
        ({'ai_lock': True}, False),
        ({'ai_lock': 'yes'}, False),
        ({'ai_lock': []}, False),
        ({'ai_lock': {}}, False),
        ({'ai_lock': {'locked': 'true'}}, False),
        ({'ai_lock': {'locked': 1}}, False),
        ({'ai_lock': {'locked': False}}, False),
        ({'ai_lock': {'locked': True}}, True),
        ({'ai_lock': {'locked': True, 'by': 'u', 'at': 1}}, True),
        ('not-a-dict', False),
    ],
)
def test_is_ai_locked(meta, expected):
    assert is_ai_locked(SimpleNamespace(meta=meta)) is expected
    assert is_ai_locked({'meta': meta}) is expected


def test_is_ai_locked_without_meta_attribute():
    assert is_ai_locked(SimpleNamespace()) is False
    assert is_ai_locked({}) is False


def test_build_ai_lock_ignores_client_by_and_at():
    before = int(time.time())
    lock = build_ai_lock({'locked': True, 'by': 'forged', 'at': 0}, 'u1')
    assert lock['locked'] is True and lock['by'] == 'u1' and lock['at'] >= before
    assert build_ai_lock({'locked': False}, 'u2')['locked'] is False


@pytest.mark.parametrize('value', [None, True, 'x', {}, {'locked': 'true'}, {'locked': 1}])
def test_build_ai_lock_rejects_malformed(value):
    with pytest.raises(ValueError):
        build_ai_lock(value, 'u1')


# replace_note_content


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'user,owner,access,locked,expected',
    [
        (OWNER, 'owner', {}, False, 'success'),
        (OWNER, 'owner', {}, True, 'note_locked'),
        (ADMIN, 'owner', {}, False, 'success'),
        (ADMIN, 'owner', {}, True, 'note_locked'),
        (WRITER, 'owner', {'writer': ('read', 'write')}, True, 'note_locked'),
        (WRITER, 'owner', {'writer': ('read', 'write')}, False, 'success'),
        (READER, 'owner', {'reader': ('read',)}, True, 'write_access_denied'),
        (READER, 'owner', {'reader': ('read',)}, False, 'write_access_denied'),
    ],
)
async def test_replace_note_content_matrix(patched, user, owner, access, locked, expected):
    patched.note = make_note(locked, user_id=owner)
    patched.access = access
    result = await replace_after_view(user)
    if expected == 'success':
        assert result.get('status') == 'success', result
        patched.notes.update_note_by_id.assert_awaited_once()
        assert patched.notes.update_note_by_id.await_args.kwargs.get('reject_ai_locked') is True
    else:
        assert result.get('code') == expected, result
        patched.notes.update_note_by_id.assert_not_awaited()


@pytest.mark.asyncio
async def test_lock_check_runs_before_read_required(patched):
    """No prior view_note: a locked note must still report note_locked, not read_required."""
    patched.note = make_note(True)
    result = json.loads(
        await builtin.replace_note_content('n1', content='x', __request__=make_request(), __user__=OWNER)
    )
    assert result['code'] == 'note_locked'


@pytest.mark.asyncio
async def test_lock_check_runs_before_operations_validation(patched):
    patched.note = make_note(True)
    result = json.loads(
        await builtin.replace_note_content('n1', operations=[], __request__=make_request(), __user__=OWNER)
    )
    assert result['code'] == 'note_locked'


@pytest.mark.asyncio
async def test_lock_set_between_check_and_write(patched):
    """The model layer re-checks inside its CAS loop; NoteAiLocked maps to note_locked."""
    patched.note = make_note(False)
    patched.notes.update_note_by_id.side_effect = NoteAiLocked('Note is locked against AI edits')
    result = await replace_after_view(OWNER)
    assert result['code'] == 'note_locked'


@pytest.mark.asyncio
async def test_replace_note_content_never_sends_meta(patched):
    patched.note = make_note(False)
    await replace_after_view(OWNER)
    form = patched.notes.update_note_by_id.await_args.args[1]
    assert 'meta' not in form.model_dump(exclude_unset=True)


# view_note


@pytest.mark.asyncio
@pytest.mark.parametrize('locked,expected', [(True, True), (False, False), (None, False)])
async def test_view_note_reports_locked(patched, locked, expected):
    patched.note = make_note(locked)
    result = json.loads(await builtin.view_note('n1', __request__=make_request(), __user__=OWNER))
    assert result['locked'] is expected


# Router guard


def router_guard():
    from open_webui.routers.notes import resolve_ai_lock_meta

    return resolve_ai_lock_meta


def user(id, role='user'):
    return SimpleNamespace(id=id, role=role)


def test_guard_passes_meta_without_ai_lock():
    guard = router_guard()
    note = make_note(True)
    assert guard(None, note, user('writer')) is None
    assert guard({'x': 1}, note, user('writer')) == {'x': 1}


@pytest.mark.parametrize('actor', [user('owner'), user('admin', 'admin')])
def test_guard_allows_owner_and_admin(actor):
    meta = router_guard()({'ai_lock': {'locked': True, 'by': 'forged', 'at': 0}, 'x': 1}, make_note(False), actor)
    assert meta['x'] == 1
    assert meta['ai_lock']['locked'] is True and meta['ai_lock']['by'] == actor.id and meta['ai_lock']['at'] > 0


def test_guard_rejects_shared_writer():
    with pytest.raises(HTTPException) as e:
        router_guard()({'ai_lock': {'locked': False}}, make_note(True), user('writer'))
    assert e.value.status_code == 403


def test_guard_rejects_malformed():
    with pytest.raises(HTTPException) as e:
        router_guard()({'ai_lock': {'locked': 'no'}}, make_note(True), user('owner'))
    assert e.value.status_code == 400


def test_guard_on_create_uses_creator():
    meta = router_guard()({'ai_lock': {'locked': True, 'by': 'someone-else'}}, None, user('creator'))
    assert meta['ai_lock']['by'] == 'creator'
