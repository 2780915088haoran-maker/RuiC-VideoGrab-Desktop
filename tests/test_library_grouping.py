"""Downloaded grid mode is a desktop preference, independent of the webview session."""
import json

import httpx
import pytest

from backend.preferences import UiPreferences


def test_library_grouping_legacy_preferences(tmp_path):
    path = tmp_path / 'ui-preferences.json'
    prefs = UiPreferences(path)
    assert prefs.get()['library_grouping'] == 'time'
    assert not path.exists()
    old = {'theme': 'dark', 'pinned_creators': ['douyin:a'], 'future': 1}
    path.write_text(json.dumps(old), encoding='utf-8')
    assert prefs.get()['library_grouping'] == 'time'
    prefs.update(library_grouping='creator')
    UiPreferences(path).update(scan_limit=100)
    assert UiPreferences(path).get()['library_grouping'] == 'creator'
    assert json.loads(path.read_text(encoding='utf-8')) == {
        **old, 'scan_limit': 100, 'library_grouping': 'creator'}
    path.write_text('{"library_grouping": []}', encoding='utf-8')
    assert prefs.get()['library_grouping'] == 'time'


@pytest.mark.asyncio
async def test_library_grouping_api(tmp_path, monkeypatch):
    from backend import main
    path = tmp_path / 'ui-preferences.json'
    monkeypatch.setattr(main, 'preferences', UiPreferences(path))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app),
                                 base_url='http://test') as client:
        for mode in ('creator', 'time'):
            result = await client.post('/api/preferences', json={'library_grouping': mode})
            assert result.status_code == 200
            assert result.json()['library_grouping'] == mode
            monkeypatch.setattr(main, 'preferences', UiPreferences(path))
            response = await client.get('/api/preferences')
            assert response.json()['library_grouping'] == mode
        before = path.read_bytes()
        invalid = await client.post('/api/preferences', json={'library_grouping': 'unsupported'})
        assert invalid.status_code == 422
        assert path.read_bytes() == before

