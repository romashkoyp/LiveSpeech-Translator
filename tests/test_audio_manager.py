from unittest.mock import patch

from app.audio_manager import AudioManager


def _make_manager():
    with patch('app.audio_manager.pyaudio.PyAudio'):
        return AudioManager()


def test_diagnostics_and_suggested_with_full_virtual_cables():
    mgr = _make_manager()
    inputs = [
        {'index': 0, 'name': 'Stereo Mix (Realtek(R) Audio)'},
        {'index': 1, 'name': 'Microphone Array (Realtek(R) Audio)'},
        {'index': 2, 'name': 'CABLE Output (VB-Audio Virtual Cable)'},
        {'index': 3, 'name': 'HiFi Cable Output (VB-Audio Hi-Fi Cable)'},
    ]
    outputs = [
        {'index': 10, 'name': 'Headphones (Sony WH-1000XM5)'},
        {'index': 11, 'name': 'CABLE Input (VB-Audio Virtual Cable)'},
        {'index': 12, 'name': 'HiFi Cable Input (VB-Audio Hi-Fi Cable)'},
    ]

    with patch.object(mgr, 'get_default_input_index', return_value=0), patch.object(
        mgr, 'get_default_output_index', return_value=10
    ):
        suggested = mgr.get_suggested_devices(inputs, outputs)
        diag = mgr.get_device_diagnostics(inputs, outputs)

    assert suggested == {
        'outgoing_input': 1,
        'outgoing_output': 11,
        'incoming_input': 3,
        'incoming_output': 10,
    }
    assert diag == {
        'has_vb_cable': True,
        'vb_cable_output_index': 11,
        'vb_cable_output_name': 'CABLE Input (VB-Audio Virtual Cable)',
        'has_hifi_cable': True,
        'hifi_cable_input_index': 3,
        'hifi_cable_input_name': 'HiFi Cable Output (VB-Audio Hi-Fi Cable)',
        'has_mic': True,
        'has_headphones': True,
    }


def test_diagnostics_missing_hifi_cable():
    mgr = _make_manager()
    inputs = [
        {'index': 1, 'name': 'USB Microphone'},
        {'index': 2, 'name': 'CABLE Output (VB-Audio Virtual Cable)'},
    ]
    outputs = [
        {'index': 10, 'name': 'Speakers (Realtek)'},
        {'index': 11, 'name': 'CABLE Input (VB-Audio Virtual Cable)'},
    ]

    diag = mgr.get_device_diagnostics(inputs, outputs)
    assert diag['has_vb_cable'] is True
    assert diag['vb_cable_output_index'] == 11
    assert diag['has_hifi_cable'] is False
    assert diag['hifi_cable_input_index'] is None
    assert diag['has_mic'] is True
    assert diag['has_headphones'] is True


def test_diagnostics_missing_both_virtual_cables():
    mgr = _make_manager()
    inputs = [
        {'index': 0, 'name': 'Stereo Mix (Realtek)'},
        {'index': 1, 'name': 'Laptop Mic'},
    ]
    outputs = [
        {'index': 10, 'name': 'Speakers (Realtek)'},
    ]

    diag = mgr.get_device_diagnostics(inputs, outputs)
    assert diag['has_vb_cable'] is False
    assert diag['has_hifi_cable'] is False
    assert diag['vb_cable_output_index'] is None
    assert diag['hifi_cable_input_index'] is None
    assert diag['has_mic'] is True
    assert diag['has_headphones'] is True
