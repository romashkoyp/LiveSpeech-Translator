import json

from app import config as cfg


def test_defaults_and_uzbek_flag():
    assert cfg.DEFAULT_MODEL_ID == 'gemini-4-live-translate'
    assert cfg.LEGACY_MODEL_ID == 'gemini-3.5-live-translate-preview'
    assert cfg.DEFAULTS['model_id'] == 'gemini-4-live-translate'
    assert cfg.DEFAULTS['echo_target_language'] is False

    uz = next(lang for lang in cfg.SUPPORTED_LANGUAGES if lang['code'] == 'uz')
    assert uz['flag'] == '🇺🇿'


def test_normalize_model_id():
    assert cfg.normalize_model_id(None) == 'gemini-4-live-translate'
    assert cfg.normalize_model_id('   ') == 'gemini-4-live-translate'
    assert cfg.normalize_model_id('gemini-3.5-live-translate-preview') == 'gemini-4-live-translate'
    assert cfg.normalize_model_id('  gemini-3.5-live-translate-preview  ') == 'gemini-4-live-translate'
    assert cfg.normalize_model_id('custom-model') == 'custom-model'


def test_load_and_save_config_migrates_legacy_model_id(monkeypatch, tmp_path):
    cfg_path = tmp_path / 'config.json'
    cfg_path.write_text(
        json.dumps(
            {
                'api_key': 'test-key',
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

    loaded = cfg.load_config()
    assert loaded['model_id'] == 'gemini-4-live-translate'
    assert loaded['echo_target_language'] is False

    loaded['model_id'] = 'gemini-3.5-live-translate-preview'
    loaded['echo_target_language'] = True
    cfg.save_config(loaded)

    saved_raw = json.loads(cfg_path.read_text(encoding='utf-8'))
    assert saved_raw['model_id'] == 'gemini-4-live-translate'
    assert saved_raw['echo_target_language'] is True
