import struct

import pytest

from app.audio_stream_gate import (
    AudioStreamGate,
    DropSilent,
    EnterStandby,
    FlushAndGate,
    GateState,
    ResumeWithPreRoll,
    SendChunk,
)


def _pcm(sample_value: int, num_samples: int = 640) -> bytes:
    return struct.pack(f'<{num_samples}h', *([sample_value] * num_samples))


def test_from_timing_matches_desktop_and_android_chunk_sizes():
    desktop_gate = AudioStreamGate.from_timing(rate_in=16000, chunk_size=640)
    assert desktop_gate._hangover_chunks == 50
    assert desktop_gate._standby_chunks == 2250
    assert desktop_gate._pre_roll_chunks == 10

    android_gate = AudioStreamGate.from_timing(rate_in=16000, chunk_size=1600)
    assert android_gate._hangover_chunks == 20
    assert android_gate._standby_chunks == 900
    assert android_gate._pre_roll_chunks == 4


def test_validation_rejects_invalid_thresholds():
    with pytest.raises(ValueError):
        AudioStreamGate(hangover_chunks=-1)
    with pytest.raises(ValueError):
        AudioStreamGate(hangover_chunks=5, standby_chunks=4)
    with pytest.raises(ValueError):
        AudioStreamGate(pre_roll_chunks=-1)
    with pytest.raises(ValueError):
        AudioStreamGate(digital_silence_max_abs=-1)


def test_internal_audio_full_lifecycle_with_preroll():
    gate = AudioStreamGate(hangover_chunks=20, standby_chunks=900, pre_roll_chunks=4)
    active = _pcm(500)
    silent = _pcm(0)

    assert isinstance(gate.process_chunk(active, is_internal_audio=True), SendChunk)
    assert gate.state == GateState.ACTIVE

    # 20 hangover chunks still sent
    for _ in range(20):
        action = gate.process_chunk(silent, is_internal_audio=True)
        assert isinstance(action, SendChunk)
    assert gate.state == GateState.HANGOVER

    # Chunk 21 flushes and gates
    assert isinstance(gate.process_chunk(silent, is_internal_audio=True), FlushAndGate)
    assert gate.state == GateState.GATED

    # Chunks 22..900 dropped
    for _ in range(900 - 21):
        assert isinstance(gate.process_chunk(silent, is_internal_audio=True), DropSilent)
    assert gate.state == GateState.GATED

    # Chunk 901 enters standby
    assert isinstance(gate.process_chunk(silent, is_internal_audio=True), EnterStandby)
    assert gate.state == GateState.STANDBY

    # Wake with non-silent chunk includes 4 pre-roll chunks + wake chunk
    wake = _pcm(800)
    action = gate.process_chunk(wake, is_internal_audio=True)
    assert isinstance(action, ResumeWithPreRoll)
    assert action.from_standby is True
    assert len(action.chunks) == 5
    assert action.chunks[-1] == wake
    assert gate.state == GateState.ACTIVE


def test_internal_audio_short_and_mid_pause():
    gate = AudioStreamGate(hangover_chunks=5, standby_chunks=20, pre_roll_chunks=2)
    silent = _pcm(0)
    active = _pcm(300)

    # Short pause (< hangover)
    for _ in range(5):
        assert isinstance(gate.process_chunk(silent, is_internal_audio=True), SendChunk)
    assert isinstance(gate.process_chunk(active, is_internal_audio=True), SendChunk)
    assert gate.state == GateState.ACTIVE

    # Mid pause (gated but not standby)
    for _ in range(5):
        assert isinstance(gate.process_chunk(silent, is_internal_audio=True), SendChunk)
    assert isinstance(gate.process_chunk(silent, is_internal_audio=True), FlushAndGate)
    for _ in range(3):
        assert isinstance(gate.process_chunk(silent, is_internal_audio=True), DropSilent)
    action = gate.process_chunk(active, is_internal_audio=True)
    assert isinstance(action, ResumeWithPreRoll)
    assert action.from_standby is False
    assert len(action.chunks) == 3


def test_dithered_silence_and_int16_min_overflow_safety():
    gate = AudioStreamGate(hangover_chunks=0, standby_chunks=5, pre_roll_chunks=1, digital_silence_max_abs=2)

    # ±2 treated as digital silence
    assert isinstance(gate.process_chunk(_pcm(2), is_internal_audio=True), FlushAndGate)
    assert gate.state == GateState.GATED

    # -32768 MUST NOT overflow np.abs(int16) and falsely count as silence
    int16_min_chunk = _pcm(-32768)
    action = gate.process_chunk(int16_min_chunk, is_internal_audio=True)
    assert isinstance(action, ResumeWithPreRoll)
    assert gate.state == GateState.ACTIVE

    # ±50 treated as active audio
    assert isinstance(gate.process_chunk(_pcm(50), is_internal_audio=True), SendChunk)


def test_unmuted_microphone_is_never_gated():
    gate = AudioStreamGate(hangover_chunks=0, standby_chunks=2, pre_roll_chunks=2)
    zeros = _pcm(0)
    for _ in range(1500):
        action = gate.process_chunk(zeros, is_internal_audio=False, is_explicit_mute=False)
        assert isinstance(action, SendChunk)
        assert action.chunk == zeros
    assert gate.state == GateState.ACTIVE


def test_explicit_mute_gates_immediately_and_wakes_on_unmute():
    gate = AudioStreamGate(hangover_chunks=2, standby_chunks=3, pre_roll_chunks=2)
    active = _pcm(400)

    assert isinstance(gate.process_chunk(b'', is_internal_audio=False, is_explicit_mute=True), FlushAndGate)
    assert isinstance(gate.process_chunk(b'', is_internal_audio=False, is_explicit_mute=True), DropSilent)
    assert isinstance(gate.process_chunk(b'', is_internal_audio=False, is_explicit_mute=True), DropSilent)
    assert isinstance(gate.process_chunk(b'', is_internal_audio=False, is_explicit_mute=True), EnterStandby)
    assert gate.state == GateState.STANDBY

    action = gate.process_chunk(active, is_internal_audio=False, is_explicit_mute=False)
    assert isinstance(action, ResumeWithPreRoll)
    assert action.from_standby is True
    assert action.chunks == [active]
    assert gate.state == GateState.ACTIVE


def test_reset_restores_initial_state():
    gate = AudioStreamGate(hangover_chunks=0, standby_chunks=1, pre_roll_chunks=1)
    assert isinstance(gate.process_chunk(_pcm(0), is_internal_audio=True), FlushAndGate)
    gate.reset()
    assert gate.state == GateState.ACTIVE
    assert isinstance(gate.process_chunk(_pcm(0), is_internal_audio=True), FlushAndGate)
