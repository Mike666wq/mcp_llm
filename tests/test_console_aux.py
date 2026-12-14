from unittest.mock import AsyncMock, MagicMock, Mock, call

import pytest

import console


@pytest.fixture
def window(monkeypatch):
    monkeypatch.setattr(console.messagebox, 'askokcancel', Mock(return_value=True))
    monkeypatch.setattr(console.messagebox, 'showerror', Mock())
    win = console.Window.__new__(console.Window)
    win.busy = False
    win.after_id = None
    win.manager = Mock()
    win.root = Mock()
    win.run_remote = Mock()
    win.show = Mock()
    win.paint = Mock()
    win.actions = {}
    win.apply = Mock()
    win.idle = Mock()
    win.aux = {key: Mock() for key in console.AUX_MODELS}
    return win


def test_legacy_status_fallback(monkeypatch):
    transport = MagicMock()
    transport.return_value.__aenter__.return_value = (None, None, None)
    monkeypatch.setattr(console, 'streamable_http_client', transport)
    session = AsyncMock()
    golden = {'state': 'ready'}
    session.call_tool.side_effect = [
        Mock(isError=True, content=[Mock(text='Unknown tool: models_status')]),
        Mock(isError=False, structuredContent=golden),
    ]
    client = MagicMock()
    client.return_value.__aenter__.return_value = session
    monkeypatch.setattr(console, 'ClientSession', client)
    manager = console.Manager('http://unused.invalid', '')
    assert console.anyio.run(manager.call, 'models_status', {}) == {'golden': golden}
    assert session.call_tool.await_args_list == [call('models_status', {}), call('model_status', {})]


def test_aggregate_refresh(window):
    window.refresh()
    name, args, done = window.run_remote.call_args.args
    assert (name, args) == ('models_status', {})
    golden = {'state': 'ready', 'mcp_pending': 2}
    asr = {'state': 'offline', 'loaded': False}
    done({'golden': golden, 'asr': asr}, None)
    window.paint.assert_called_once_with(golden, None)
    window.aux['asr'].paint.assert_called_once_with(asr)
    window.aux['embedding'].paint.assert_called_once_with(None)
    assert not window.busy


@pytest.mark.parametrize('model', [None, 'asr', 'embedding'])
@pytest.mark.parametrize('action', ['start', 'stop'])
def test_action_target_and_refresh(window, model, action):
    window.act(action, model)
    name, args, done = window.run_remote.call_args.args
    assert name == 'model_' + action
    assert args == ({'model': model} if model else {})
    done({'state': 'ready'}, None)
    window.paint.assert_not_called()
    assert window.run_remote.call_args.args[:2] == ('models_status', {})


def test_golden_restart(window):
    window.act('restart')
    assert window.run_remote.call_args.args[:2] == ('model_restart', {})


@pytest.mark.parametrize('model,value,seconds', [
    ('asr', '0', 0), ('embedding', '30', 30), ('asr', '86400', 86400),
    (None, '0', 0), (None, '15', 900), (None, '1440', 86400),
])
def test_idle_units(window, model, value, seconds):
    field = window.aux[model].idle if model else window.idle
    field.get.return_value = value
    window.apply_idle(model)
    expected = {'idle_seconds': seconds}
    if model:
        expected['model'] = model
    assert window.run_remote.call_args.args[:2] == ('model_configure', expected)


@pytest.mark.parametrize('value', ['', '-1', '1', '29', '86401', '30.5', 'abc'])
def test_invalid_aux_idle(window, value):
    window.aux['embedding'].idle.get.return_value = value
    window.apply_idle('embedding')
    console.messagebox.showerror.assert_called_once()
    window.run_remote.assert_not_called()


def test_panel_refresh_preserves_draft_and_blocks_busy_stop():
    panel = console.AuxPanel.__new__(console.AuxPanel)
    panel.status, panel.stats, panel.idle = Mock(), Mock(), Mock()
    panel.start, panel.stop, panel.apply = Mock(), Mock(), Mock()
    panel.last_idle = ''
    panel.idle.get.return_value = ''
    data = dict(state='ready', loaded=True, ram_mib=512, active=0, pending=0,
                idle_seconds=90, idle_remaining_seconds=41)
    panel.paint(data)
    panel.idle.set.assert_called_once_with('90')
    panel.stop.configure.assert_called_with(state='normal')
    panel.start.configure.assert_called_with(state='disabled')
    assert '41 秒后回收' in panel.stats.configure.call_args.kwargs['text']
    panel.idle.get.return_value = '120'
    panel.paint(dict(data, pending=2, idle_remaining_seconds=None))
    panel.idle.set.assert_called_once_with('90')
    panel.stop.configure.assert_called_with(state='disabled')
    stats = panel.stats.configure.call_args.kwargs['text']
    assert all(text in stats for text in ('512 MiB', '活动 0', '排队 2', '计时暂停'))
    panel.paint(dict(data, state='offline', loaded=False, idle_seconds=0))
    panel.start.configure.assert_called_with(state='normal')
    assert '已关闭' in panel.stats.configure.call_args.kwargs['text']
