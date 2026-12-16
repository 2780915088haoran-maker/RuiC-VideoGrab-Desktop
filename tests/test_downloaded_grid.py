"""Browser regression for the downloaded library, entirely on local test data."""
import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from backend.tasks import Task

ROOT = Path(__file__).resolve().parents[1]
FRONT = ROOT / 'frontend'


def _library(count=180):
    rows = []
    for i in range(count):
        owner = '常看' if i < 12 else f'作者 {i}'
        key = f'{i + 1:08x}'
        row = Task(key, f'https://example.test/video/{i}', 'douyin', author=owner,
                   author_id=owner, media_id=str(i + 10000000), title=f'作品 {i}',
                   status='done').to_dict()
        # Created order deliberately differs from archive order.
        row.update(file=f'archive/{key}.mp4', size=5,
                   created_at=f'2025-08-01T00:{i // 60:02}:{i % 60:02}Z',
                   completed_at=f'2026-12-10T08:{59-i // 60:02}:{59-i % 60:02}Z')
        rows.append(row)
    return rows[::-1]


def _slow_covers(page, slots=12):
    # Hold the first window without sleeping or making external requests.
    page.evaluate("""slots => {
        const original=HTMLImageElement.prototype.decode;
        window.blocked=[];
        HTMLImageElement.prototype.decode=function() {
            const id=Number(this.src.split('/test-cover/')[1]);
            if (id<=slots) return new Promise(resolve=>blocked.push({node:this,resolve}));
            return original.call(this);
        };
        window.release=()=>{
            HTMLImageElement.prototype.decode=original;
            for (const {resolve} of blocked) resolve();
        };
        window.readyViewport=()=>{
            const list=document.querySelector('#list').getBoundingClientRect();
            const visible=[...document.querySelectorAll('.library-card')].filter(card=>{
                const rect=card.getBoundingClientRect();
                return rect.bottom>list.top && rect.top<list.bottom;
            });
            return visible.length>6 && visible.every(card=>card.classList.contains('in') &&
                card.querySelector('.cw-i').style.getPropertyValue('--a').includes(card.cover));
        };
    }""", slots)
    page.locator('#navDone').click()
    page.wait_for_function('slots=>blocked.length===slots', arg=slots)
    # Move just far enough for the busy cards to be outside the viewport.
    # Some of them are still retained as a buffer for reverse scrolling.
    page.evaluate("document.querySelector('#list').scrollTop=560")
    page.wait_for_function('readyViewport()', timeout=4500)
    assert page.evaluate("blocked.some(t=>!t.node.hasAttribute('src'))")
    page.evaluate("document.querySelector('#list').scrollTop=9000")
    page.wait_for_function("Number(document.querySelector('.library-card').task.title.split(' ')[1])>120 && readyViewport()")
    page.evaluate('release()')
    page.wait_for_function('readyViewport()')
    page.evaluate("document.querySelector('#list').scrollTop=0")
    page.wait_for_function("document.querySelector('.library-card').task.title==='作品 0' && readyViewport()")
    page.wait_for_function("""() => {
        window.prepared=downloadedGrid.items.slice(0,90).map(t=>downloadedGrid.card(t.id))
          .find(tile=>tile && !tile.isConnected && tile.closest('.library-row') && tile.classList.contains('in'));
        return !!prepared;
    }""")
    page.locator('#pickTasks').click()
    page.evaluate("""() => {
        const list=document.querySelector('#list');
        list.scrollTop=parseFloat(prepared.closest('.library-row').style.top);
    }""")
    page.wait_for_function("prepared.isConnected")
    assert page.evaluate("prepared.querySelector('.cw-b').getAttribute('aria-pressed')==='false'")
    expect(page.locator('.library-card .cw-b[tabindex="0"]')).to_have_count(1)
    page.locator('#pickTasks').click()
    page.evaluate("document.querySelector('#list').scrollTop=0")
    page.wait_for_function("document.querySelector('.library-card').task.title==='作品 0' && readyViewport()")
    page.evaluate("window.firstTile=document.querySelector('.library-card')")
    page.locator('#navQueue').click()
    expect(page.locator('.library-card')).to_have_count(0)
    page.locator('#navDone').click()
    page.wait_for_function('readyViewport()')
    assert page.evaluate("firstTile===document.querySelector('.library-card')")


def _return_trip(page):
    # A full pass through a few hundred covers must not rebuild the first
    # softened layer when the row returns from outside the virtual window.
    page.locator('#navDone').click()
    page.wait_for_function("document.querySelector('.library-card.in .cw-m')")
    page.evaluate("""() => {
        window.jumpToCover=index=>{
            const list=document.querySelector('#list');
            const rows=document.querySelectorAll('.library-row');
            const height=parseFloat(rows[2].style.top)-parseFloat(rows[1].style.top);
            list.scrollTop=Math.floor(index/6)*height;
        };
        window.layerFor=index=>{
            const id=downloadedGrid.items[index].id;
            return document.querySelector('.library-card.in[data-task-id="'+id+'"] .cw-m');
        };
    }""")
    page.wait_for_function("!!layerFor(0)")
    page.evaluate("window.originalLayer=layerFor(0)")
    for index in range(24, 312, 24):
        page.evaluate("index=>jumpToCover(index)", index)
        page.wait_for_function("""index => !!layerFor(index) &&
            !document.querySelector('.library-card:not(.in)')""", arg=index)
    assert page.evaluate('!originalLayer.isConnected')
    page.evaluate("jumpToCover(0)")
    page.wait_for_function("!!layerFor(0)")
    assert page.evaluate('layerFor(0)===originalLayer')


def _wide_rows(page):
    # Hold the leading requests, cross several row boundaries, and verify that
    # the wide scheduler can fill the new window without stale cover paints.
    page.set_viewport_size({'width': 1904, 'height': 978})
    _slow_covers(page, slots=18)
    grid = page.locator('.library-grid')
    cards = grid.locator('.library-card')
    expect(grid.locator('.library-cards').first.locator('.library-card')).to_have_count(9)
    page.wait_for_function('readyViewport()')
    assert page.evaluate("""() => {
        const row=document.querySelector('.library-row');
        const canvas=row.querySelector('.cw-m');
        return getComputedStyle(row).willChange==='transform' &&
            canvas.width===48 && canvas.height===30 &&
            canvas.getContext('2d').getContextAttributes().willReadFrequently;
    }""")
    assert cards.count() < 9 * 9
    page.locator('#pickTasks').click()
    cards.first.click()
    for width, height, columns in [(1440, 900, 6), (1904, 978, 9)]:
        page.set_viewport_size({'width': width, 'height': height})
        expect(grid.locator('.library-cards').first.locator('.library-card')).to_have_count(columns)
        page.wait_for_function('readyViewport()')
        assert grid.locator('.library-row').first.evaluate(
            'row => getComputedStyle(row).willChange') == ('transform' if columns == 9 else 'auto')
        expect(cards.first.locator('.cw-b')).to_have_attribute('aria-pressed', 'true')
        expect(cards.first.locator('.side-face img').first).to_have_attribute(
            'loading', 'eager' if columns == 9 else 'lazy')
    cards.first.locator('.cw-b').focus()
    page.keyboard.press('Control+End')
    expect(cards.last.locator('b')).to_have_text('作品 395')
    expect(cards.last.locator('.cw-b')).to_be_focused()
    page.wait_for_function('readyViewport()')
    page.keyboard.press('Control+Home')
    expect(cards.first.locator('.cw-b')).to_be_focused()
    expect(cards.first.locator('.cw-b')).to_have_attribute('aria-pressed', 'true')
    expect(cards.locator('.cw-b[tabindex="0"]')).to_have_count(1)
    page.wait_for_function('readyViewport()')


def _buffered_timeline(page):
    # A quiet, wide timeline may keep more rows, without turning the whole
    # collection into live DOM. The UI must still have only one Tab stop.
    page.set_viewport_size({'width': 1904, 'height': 978})
    page.wait_for_function('receivedTasks && !historyPending')
    count = page.evaluate("""() => {
        document.querySelector('#navDone').click();
        window.archiveList=document.querySelector('#list');
        window.liveTiles=()=>[...archiveList.querySelectorAll('.library-card')];
        window.stableGrid=()=>{
            const nodes=liveTiles();
            return nodes.length>0 && nodes.length<=396 &&
              new Set(nodes.map(n=>n.dataset.taskId)).size===nodes.length &&
              nodes.every(n=>n.matches('.in,.bare')) &&
              nodes.filter(n=>n.firstElementChild.tabIndex===0).length===1;
        };
        // Record completion before the app paints the decoded images. Only
        // count the initial rows, even with repeated thumbnails in the fixture.
        const initial=new Set(liveTiles().map(tile=>tile.cover));
        const decode=HTMLImageElement.prototype.decode;
        let lastReady=performance.now();
        HTMLImageElement.prototype.decode=function() {
            const url=this.src;
            return decode.call(this).then(value=>{
                if (initial.delete(url)) lastReady=performance.now();
                return value;
            });
        };
        const grid=archiveList.querySelector('.library-grid');
        const observe=new MutationObserver(()=>{
            if (!grid.classList.contains('prefilled')) return;
            window.firstFill={remaining:initial.size,wait:performance.now()-lastReady};
            HTMLImageElement.prototype.decode=decode;
            observe.disconnect();
        });
        observe.observe(grid,{attributes:true,attributeFilter:['class']});
        return liveTiles().length;
    }""")
    assert 0 < count < 9 * 9
    page.wait_for_function("liveTiles().length===396 && stableGrid()", timeout=15000)
    fill = page.evaluate("window.firstFill")
    assert fill['remaining'] == 0 and fill['wait'] >= 239
    page.evaluate("""() => {
        window.firstWork=liveTiles()[0];
        window.nextWork=liveTiles()[102];
        firstWork.firstElementChild.focus({preventScroll:true});
        archiveList.scrollTop=2450;
    }""")
    page.wait_for_function("archiveList.scrollTop>2300 && nextWork.isConnected && stableGrid()")
    assert page.evaluate("""() => {
        const view=archiveList.getBoundingClientRect(), box=nextWork.getBoundingClientRect();
        return document.activeElement===firstWork.firstElementChild &&
          box.top<view.bottom && box.bottom>view.top;
    }""")
    page.locator('#taskSearch').focus()
    page.evaluate("archiveList.scrollTop=3200")
    # Rebalancing may drop earlier rows but must not remove the Tab stop.
    page.wait_for_function("!firstWork.isConnected && nextWork.isConnected && stableGrid()", timeout=10000)
    page.evaluate("archiveList.scrollTop=archiveList.scrollHeight")
    page.wait_for_function("liveTiles().at(-1)?.task.title==='作品 575' && stableGrid()")
    last = page.locator('.library-card .cw-b').last
    last.focus()
    page.keyboard.press('Control+Home')
    page.wait_for_function("liveTiles()[0]?.task.title==='作品 0' && stableGrid()")
    expect(page.locator('.library-card .cw-b').first).to_be_focused()
    page.wait_for_function("liveTiles().length>150 && stableGrid()", timeout=10000)
    page.locator('#pickTasks').click()
    assert page.evaluate("liveTiles().length < 9 * 9")
    page.locator('.library-card .cw-b').first.click()
    expect(page.locator('.library-card .cw-b').first).to_have_attribute('aria-pressed', 'true')
    page.locator('#pickTasks').click()
    page.wait_for_function("liveTiles().length>150 && stableGrid()", timeout=10000)
    page.locator('#taskSearch').fill('作品 521')
    expect(page.locator('.library-card')).to_have_count(1)
    expect(page.locator('.library-card b')).to_have_text('作品 521')
    page.locator('#taskSearch').fill('')
    page.wait_for_function("liveTiles().length>130 && stableGrid()", timeout=10000)
    page.locator('#libraryGrouping [data-grouping=creator]').click()
    expect(page.locator('.library-grid')).to_have_attribute('data-grouping', 'creator')
    page.wait_for_function("!!document.querySelector('.library-owner') && stableGrid()")
    assert page.evaluate("liveTiles().length < 9 * 9")
    page.locator('#libraryGrouping [data-grouping=time]').click()
    page.wait_for_function("liveTiles().length>130 && stableGrid()", timeout=10000)
    page.set_viewport_size({'width': 820, 'height': 620})
    page.wait_for_function("liveTiles().length<40 && stableGrid()")
    if not page.locator('#navQueue').is_visible():
        page.locator('#sidebarToggle').click()
    page.locator('#navQueue').click()
    expect(page.locator('.library-card')).to_have_count(0)


def _deferred_size(page):
    # The host can expose the toolbar before the grid receives its first size.
    style = page.add_style_tag(content='.library-grid { width:0 !important }')
    page.locator('#navDone').click()
    expect(page.locator('.library-grid')).to_have_count(1)
    expect(page.locator('.library-card')).to_have_count(0)
    page.locator('#pickTasks').click()
    page.locator('#taskBar [data-bar=all]').click()
    expect(page.locator('#taskBar .bar-count')).to_have_text('已选 180 项')
    style.evaluate('node => node.remove()')
    first = page.locator('.library-card .cw-b').first
    expect(first).to_be_visible()
    expect(first).to_have_attribute('aria-pressed', 'true')
    page.locator('#taskBar [data-bar=all]').click()
    expect(first).to_have_attribute('aria-pressed', 'false')


def _queue_edge(page):
    # A scrolled stack should reuse the exact prepared task, then revalidate
    # a changed snapshot. No offscreen button can participate in focus order.
    page.set_viewport_size({'width': 1904, 'height': 978})
    page.locator('#navQueue').click()
    page.wait_for_function('detachedTasks.size > 0')
    page.evaluate("""() => {
        const [id,entry]=detachedTasks.entries().next().value;
        const range=archivePositions.entries.find(e=>e.ui.items.some(t=>t.id===id));
        window.edge={id,row:entry.card,offset:range.offset};
    }""")
    assert page.evaluate('!edge.row.isConnected && !taskCards.has(edge.id) && detachedTasks.size<=6')
    page.evaluate("document.querySelector('#list').scrollTop=edge.offset")
    page.wait_for_function('edge.row.isConnected')
    assert page.evaluate('taskCards.get(edge.id).card===edge.row && !detachedTasks.has(edge.id)')
    page.evaluate("document.querySelector('#list').scrollTop=4800")
    page.wait_for_function('!edge.row.isConnected && detachedTasks.has(edge.id)')
    # A replacement snapshot with a changed title must drop the stale node.
    assert page.evaluate("""() => {
        const updated={...detachedTasks.get(edge.id).snapshot,title:'已更改的作品'};
        const row=cachedTask(updated);
        return row!==edge.row && row.textContent.includes(updated.title) && !detachedTasks.has(edge.id);
    }""")
    page.locator('#navDone').click()
    expect(page.locator('.archive-group')).to_have_count(0)


def _live_undo(page):
    # No server edit or new task revision is sent during the undo window.
    # A local undo from the recordings route must update that route itself.
    page.locator('#navDone').click()
    page.locator('#pickTasks').click()
    page.locator('.library-card').first.click()
    page.locator('#taskBar [data-bar=remove]').click()
    page.locator('#decisionProceed').click()
    expect(page.locator('#taskSummary')).to_contain_text('179 条')
    page.locator('#navLive').click()
    saved = page.locator('#liveResults [data-state=saved]')
    expect(saved).to_have_count(1)
    expect(saved.first).to_contain_text('作品 1')
    expect(saved.first).to_contain_text('5 B')
    expect(saved.first).to_contain_text('归档')
    page.locator('#undoToast button').click()
    expect(saved).to_have_count(2)
    expect(page.locator('#liveResults')).to_contain_text('作品 0')


@pytest.mark.parametrize('scenario', ['library', 'slow_covers', 'live_undo', 'return_trip', 'wide_rows',
                                      'deferred_size', 'queue_edge', 'buffered_timeline'])
def test_downloaded_grid(tmp_path, scenario):
    """Keep the actual UI wired to selection, menus, undo and the virtual window."""
    root = 'http://127.0.0.1:19845'
    prefs = {'theme': 'light', 'pinned_creators': []}
    errors, mutations = [], []
    rows = _library({'return_trip': 312, 'wide_rows': 396, 'buffered_timeline': 576}.get(scenario, 180))
    if scenario == 'buffered_timeline':
        for index, row in enumerate(rows):
            row['thumbnail'] = f'{root}/test-cover/{index % 32}'
    if scenario == 'queue_edge':
        for index, row in enumerate(rows):
            author = f'队列博主 {index // 4}'
            row.update(status='paused', author=author, author_id=author, file=None, completed_at=None)
    if scenario == 'live_undo':
        for row in rows[-2:]:
            row['source_kind'] = 'live'
    if scenario in ('slow_covers', 'return_trip', 'wide_rows', 'queue_edge'):
        for index, row in enumerate(reversed(rows), start=1):
            row['thumbnail'] = f'{root}/test-cover/{index}'

    def serve(route):
        request = route.request
        path = urlsplit(request.url).path
        if not request.url.startswith(root + '/'):
            return route.abort()
        if path.startswith('/test-cover/'):
            return route.fulfill(content_type='image/svg+xml', body=(
                '<svg xmlns="http://www.w3.org/2000/svg" width="72" height="90">'
                '<rect width="72" height="90" fill="teal"/></svg>'))
        if path == '/':
            html = (FRONT / 'index.html').read_text('utf-8').replace('__THEME_MODE__', 'light')
            return route.fulfill(content_type='text/html; charset=utf-8', body=html)
        if path in ('/desktop/live.js', '/desktop/extensions.css', '/workspace.css'):
            return route.fulfill(path=FRONT / Path(path).name)
        if path.startswith('/fonts/'):
            return route.fulfill(path=FRONT / 'fonts/HarmonyOS_Sans_SC' / Path(path).name)
        if path == '/api/preferences':
            if request.method == 'POST':
                prefs.update(request.post_data_json)
            return route.fulfill(json=prefs)
        if request.method != 'GET':
            mutations.append(path)
        if path == '/api/tasks':
            if urlsplit(request.url).query.startswith('since='):
                return route.fulfill(status=204)
            return route.fulfill(json={'tasks': rows, 'revision': '1', 'history_notice': ''})
        return route.fulfill(json={'ok': True, 'sources': {}, 'rooms': []})

    with sync_playwright() as pw:
        shell = ROOT.parents[1] / 'vendor/chromium/chrome-headless-shell.exe'
        program = os.environ.get('VIDEOGRAB_BROWSER') or (str(shell) if shell.is_file() else None)
        if not program and not Path(pw.chromium.executable_path).is_file():
            pytest.skip('The desktop Chromium runtime is unavailable')
        browser = pw.chromium.launch(executable_path=program, headless=True, downloads_path=tmp_path)
        try:
            page = browser.new_page(viewport={'width': 1440, 'height': 900})
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.route('**/*', serve)
            page.goto(root)
            if scenario != 'library':
                checks = {'slow_covers': _slow_covers, 'live_undo': _live_undo, 'return_trip': _return_trip,
                          'wide_rows': _wide_rows, 'deferred_size': _deferred_size,
                          'queue_edge': _queue_edge, 'buffered_timeline': _buffered_timeline}
                checks[scenario](page)
                assert not errors and not mutations
                return
            page.locator('#navDone').click()
            cards = page.locator('.library-card')
            expect(page.locator('.library-month').first).to_contain_text('180 条')
            expect(cards.first.locator('b')).to_have_text('作品 0')
            for width, height, columns in [(1440, 900, 6), (1100, 800, 5), (820, 620, 4)]:
                page.set_viewport_size({'width': width, 'height': height})
                expect(page.locator('.library-cards').first.locator('.library-card')).to_have_count(columns)
                assert cards.first.bounding_box()['width'] >= 150
                assert cards.count() < 8 * columns
            cards.first.locator('.cw-b').focus()
            page.keyboard.press('Control+End')
            expect(cards.last.locator('.cw-b')).to_be_focused()
            expect(cards.last.locator('b')).to_have_text('作品 179')
            page.keyboard.press('Control+Home')
            expect(cards.first.locator('.cw-b')).to_be_focused()
            page.locator('#libraryGrouping [data-grouping=creator]').click()
            toggle = page.locator('.library-expand').first
            expect(toggle).to_have_text('全部 12 条')
            toggle.click()
            expect(toggle).to_have_text('收起')
            expect(page.locator('.library-row').nth(1).locator('.library-owner')).to_have_count(0)
            toggle.click()
            expect(page.locator('.library-row').nth(1).locator('.library-owner')).to_have_count(4)
            cards.first.click(button='right')
            expect(page.locator('#taskMenu')).to_be_visible()
            page.keyboard.press('Escape')
            page.locator('#pickTasks').click()
            cards.first.click()
            cards.nth(2).click(modifiers=['Shift'])
            expect(page.locator('#taskBar .bar-count')).to_have_text('已选 3 项')
            page.locator('#taskBar [data-bar=remove]').click()
            expect(page.locator('#decisionTitle')).to_have_text('把这 3 个作品移到回收站？')
            page.locator('#decisionProceed').click()
            expect(page.locator('#taskSummary')).to_contain_text('177 条')
            page.locator('#undoToast button').click()
            expect(page.locator('#taskSummary')).to_contain_text('180 条')
            page.locator('#taskSearch').fill('不存在的作者')
            expect(page.locator('#filterEmpty h2')).to_have_text('没有找到符合条件的作品')
            page.locator('#clearFilters').click()
            expect(toggle).to_be_visible()
            assert prefs['library_grouping'] == 'creator'
            assert not errors and not mutations
        finally:
            browser.close()

