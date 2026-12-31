import json
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from app import config as cfg


def _load_server(monkeypatch, tmp_path):
    cfg_path = tmp_path / 'config.json'
    cfg_path.write_text(
        json.dumps(
            {
                'api_key': 'saved-key',
                'model_id': 'gemini-3.5-live-translate-preview',
                'echo_target_language': False,
                'mode': 'bidirectional',
            }
        ),
        encoding='utf-8',
    )
    monkeypatch.setattr(cfg, 'CONFIG_PATH', cfg_path)
    monkeypatch.setattr(cfg, '_cached_config', None)
    monkeypatch.setattr(cfg, '_cached_mtime', -1.0)

    with patch('app.audio_manager.pyaudio.PyAudio'):
        import importlib
        import app.server as server_mod
        importlib.reload(server_mod)
    return server_mod


def test_config_update_persists_echo_and_normalizes_model(monkeypatch, tmp_path):
    server_mod = _load_server(monkeypatch, tmp_path)
    client = TestClient(server_mod.app)

    res = client.post(
        '/api/config',
        json={'model_id': 'gemini-3.5-live-translate-preview', 'echo_target_language': True},
    )
    assert res.status_code == 200
    body = res.json()['config']
    assert body['model_id'] == 'gemini-4-live-translate'
    assert body['echo_target_language'] is True


def test_test_connection_endpoint_success_and_error(monkeypatch, tmp_path):
    server_mod = _load_server(monkeypatch, tmp_path)
    client = TestClient(server_mod.app)

    class FakeConnectCM:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    fake_client = MagicMock()
    fake_client.aio.live.connect.return_value = FakeConnectCM()

    with patch('app.server.genai.Client', return_value=fake_client):
        res = client.post('/api/test-connection', json={'api_key': 'abc-key'})
    assert res.status_code == 200
    data = res.json()
    assert data['status'] == 'ok'
    assert data['model_id'] == 'gemini-4-live-translate'
    assert isinstance(data['latency_ms'], int)

    failing_client = MagicMock()
    failing_client.aio.live.connect.side_effect = RuntimeError('API_KEY_INVALID')
    with patch('app.server.genai.Client', return_value=failing_client):
        res_err = client.post('/api/test-connection', json={'api_key': 'bad-key'})
    assert res_err.status_code == 200
    err_data = res_err.json()
    assert err_data['status'] == 'error'
    assert 'API_KEY_INVALID' in err_data['detail']


def test_status_and_ws_report_per_channel_state(monkeypatch, tmp_path):
    server_mod = _load_server(monkeypatch, tmp_path)
    fake_incoming = MagicMock(is_running=True, elapsed_seconds=12.0, state='standby')
    fake_outgoing = MagicMock(is_running=True, elapsed_seconds=12.0, state='connected')
    server_mod.translators['incoming'] = fake_incoming
    server_mod.translators['outgoing'] = fake_outgoing

    client = TestClient(server_mod.app)
    res = client.get('/api/status')
    assert res.status_code == 200
    data = res.json()
    assert data['channels']['incoming']['state'] == 'standby'
    assert data['channels']['outgoing']['state'] == 'connected'

    with client.websocket_connect('/ws/live') as ws:
        msg = ws.receive_json()
        assert msg['event'] == 'status'
        assert msg['data']['state'] == 'connected'

    # When all active translators are in standby, WS reports standby
    fake_outgoing.state = 'standby'
    with client.websocket_connect('/ws/live') as ws:
        msg = ws.receive_json()
        assert msg['event'] == 'status'
        assert msg['data']['state'] == 'standby'


def test_devices_endpoint_includes_diagnostics(monkeypatch, tmp_path):
    server_mod = _load_server(monkeypatch, tmp_path)
    fake_inputs = [
        {'index': 1, 'name': 'Mic', 'raw_name': 'Mic', 'host_api': 'MME', 'channels': 1, 'default_rate': 16000},
        {'index': 2, 'name': 'HiFi Cable Output (VB-Audio Hi-Fi Cable)', 'raw_name': 'HiFi Cable Output (VB-Audio Hi-Fi Cable)', 'host_api': 'MME', 'channels': 2, 'default_rate': 48000},
    ]
    fake_outputs = [
        {'index': 10, 'name': 'Headphones', 'raw_name': 'Headphones', 'host_api': 'MME', 'channels': 2, 'default_rate': 48000},
        {'index': 11, 'name': 'CABLE Input (VB-Audio Virtual Cable)', 'raw_name': 'CABLE Input (VB-Audio Virtual Cable)', 'host_api': 'MME', 'channels': 2, 'default_rate': 48000},
    ]
    monkeypatch.setattr(server_mod.audio_mgr, 'list_input_devices', lambda: fake_inputs)
    monkeypatch.setattr(server_mod.audio_mgr, 'list_output_devices', lambda: fake_outputs)
    monkeypatch.setattr(server_mod.audio_mgr, 'get_default_input_index', lambda: 1)
    monkeypatch.setattr(server_mod.audio_mgr, 'get_default_output_index', lambda: 10)

    client = TestClient(server_mod.app)
    res = client.get('/api/devices')
    assert res.status_code == 200
    data = res.json()
    assert data['diagnostics']['has_vb_cable'] is True
    assert data['diagnostics']['has_hifi_cable'] is True
    assert data['diagnostics']['vb_cable_output_index'] == 11
    assert data['diagnostics']['hifi_cable_input_index'] == 2


def test_open_external_allowlist_and_rejection(monkeypatch, tmp_path):
    server_mod = _load_server(monkeypatch, tmp_path)
    opened = []
    monkeypatch.setattr(server_mod.webbrowser, 'open', lambda url: opened.append(url) or True)

    client = TestClient(server_mod.app)
    res = client.post('/api/open-external', json={'target': 'vb_cable'})
    assert res.status_code == 200
    assert res.json()['status'] == 'ok'
    assert opened == ['https://vb-audio.com/Cable/index.htm']

    res_bad = client.post('/api/open-external', json={'target': 'https://evil.example'})
    assert res_bad.status_code == 400

