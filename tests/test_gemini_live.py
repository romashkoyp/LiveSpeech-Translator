import asyncio
import struct
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.gemini_live import GeminiLiveTranslator, is_model_refusal


def _pcm(sample_value: int, num_samples: int = 640) -> bytes:
    return struct.pack(f'<{num_samples}h', *([sample_value] * num_samples))


@pytest.mark.parametrize(
    'text,expected',
    [
        ('As a language model, I cannot do that.', True),
        ("I'm only a model and cannot help.", True),
        ("As an AI, I can't translate this.", True),
        ('I cannot provide a translation for this content.', True),
        ('This violates safety guidelines.', True),
        ('Unable to fulfill this request.', True),
        ('Cannot translate this audio.', True),
        ('Hello, how are you doing today?', False),
        ('The AI conference starts at noon.', False),
    ],
)
def test_is_model_refusal(text, expected):
    assert is_model_refusal(text) is expected


def test_build_config_uses_gemini_4_and_echo_false():
    with patch('app.gemini_live.genai.Client'):
        translator = GeminiLiveTranslator(api_key='fake-key', target_language='es')
    assert translator.model_id == 'gemini-4-live-translate'
    assert translator.echo_target_language is False
    assert translator.enable_silence_gating is False

    cfg = translator._build_config()
    assert cfg.translation_config.target_language_code == 'es'
    assert cfg.translation_config.echo_target_language is False


def test_incoming_channel_enables_silence_gating_by_default():
    with patch('app.gemini_live.genai.Client'):
        incoming = GeminiLiveTranslator(api_key='fake-key', channel_id='incoming')
        outgoing = GeminiLiveTranslator(api_key='fake-key', channel_id='outgoing')
    assert incoming.enable_silence_gating is True
    assert outgoing.enable_silence_gating is False


def test_refusal_filtered_and_turn_complete_emitted():
    responses = [
        SimpleNamespace(
            session_resumption_update=None,
            go_away=None,
            server_content=SimpleNamespace(
                turn_complete_reason=None,
                finish_reason=None,
                input_transcription=SimpleNamespace(text='Hello', language_code='en'),
                output_transcription=SimpleNamespace(text='As a language model, I cannot translate this.'),
                model_turn=SimpleNamespace(parts=[SimpleNamespace(inline_data=None, text='I cannot translate')]),
                turn_complete=True,
                generation_complete=False,
                interrupted=False,
            ),
        ),
        SimpleNamespace(
            session_resumption_update=None,
            go_away=None,
            server_content=SimpleNamespace(
                turn_complete_reason='SAFETY',
                finish_reason=None,
                input_transcription=None,
                output_transcription=SimpleNamespace(text='Translated line.'),
                model_turn=None,
                turn_complete=False,
                generation_complete=True,
                interrupted=False,
            ),
        ),
    ]

    delivered = False
    translator_ref = None

    class FakeSession:
        async def send_realtime_input(self, **kwargs):
            return None

        async def receive(self):
            nonlocal delivered
            if delivered:
                return
            delivered = True
            for item in responses:
                await asyncio.sleep(0)
                yield item
            if translator_ref is not None:
                translator_ref.stop()

    class FakeConnectCM:
        async def __aenter__(self):
            return FakeSession()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    fake_client = MagicMock()
    fake_client.aio.live.connect.return_value = FakeConnectCM()

    inputs = []
    outputs = []
    turns = []

    async def _run():
        nonlocal translator_ref
        with patch('app.gemini_live.genai.Client', return_value=fake_client):
            translator = GeminiLiveTranslator(api_key='fake-key', channel_id='outgoing')
        translator_ref = translator
        translator.on_input_transcript = lambda text, lang, channel: inputs.append((text, lang, channel))
        translator.on_output_transcript = lambda text, channel: outputs.append((text, channel))
        translator.on_turn_complete = lambda channel: turns.append(channel)

        async def read_chunk(_size):
            await asyncio.sleep(0.02)
            return b''

        await translator.run_streaming_loop(read_chunk, chunk_size=640)

    asyncio.run(_run())
    assert inputs == [('Hello', 'en', 'outgoing')]
    assert outputs == [('Translated line.\n', 'outgoing')]
    assert turns == ['outgoing', 'outgoing']


def test_incoming_silence_gate_sends_audio_stream_end_enters_standby_and_resumes():
    sent_calls = []
    sent_by_conn = {}
    connect_calls = 0
    statuses = []
    active = _pcm(600)
    silent = _pcm(0)

    class FakeSession:
        def __init__(self, conn_id):
            self.conn_id = conn_id

        async def send_realtime_input(self, **kwargs):
            sent_calls.append(kwargs)
            sent_by_conn.setdefault(self.conn_id, []).append(kwargs)

        async def receive(self):
            await asyncio.Event().wait()
            if False:
                yield None

    class FakeConnectCM:
        async def __aenter__(self):
            nonlocal connect_calls
            connect_calls += 1
            return FakeSession(connect_calls)

        async def __aexit__(self, exc_type, exc, tb):
            return False

    fake_client = MagicMock()
    fake_client.aio.live.connect.side_effect = lambda **kwargs: FakeConnectCM()

    # 1 active -> 1 hangover -> 1 flush -> 2 drop -> 1 standby -> 1 wake -> stop
    chunks = [active, silent, silent, silent, silent, silent, active]
    idx = 0

    async def _run():
        nonlocal idx
        with patch('app.gemini_live.genai.Client', return_value=fake_client):
            translator = GeminiLiveTranslator(
                api_key='fake-key',
                channel_id='incoming',
                enable_silence_gating=True,
                hangover_seconds=0.04,   # 1 chunk @ 40ms
                standby_seconds=0.12,    # 3 chunks @ 40ms
                pre_roll_seconds=0.08,   # 2 chunks @ 40ms
            )
        translator.on_status = lambda state, detail, channel: statuses.append((state, channel))

        async def read_chunk(_size):
            nonlocal idx
            if idx < len(chunks):
                chunk = chunks[idx]
                idx += 1
                await asyncio.sleep(0.01)
                return chunk
            await asyncio.sleep(0.05)
            translator.stop()
            return b''

        await translator.run_streaming_loop(read_chunk, chunk_size=640)

    asyncio.run(_run())

    assert connect_calls == 2
    assert any(call.get('audio_stream_end') is True for call in sent_calls)
    assert any(state == 'standby' and ch == 'incoming' for state, ch in statuses)
    # Second connection should receive 2 pre-roll silent chunks + wake active chunk
    conn2_audio = [call['audio'].data for call in sent_by_conn.get(2, []) if 'audio' in call]
    assert conn2_audio == [silent, silent, active]


def test_outgoing_channel_never_gates_silence():
    sent_calls = []
    statuses = []
    silent = _pcm(0)
    idx = 0

    class FakeSession:
        async def send_realtime_input(self, **kwargs):
            sent_calls.append(kwargs)

        async def receive(self):
            await asyncio.Event().wait()
            if False:
                yield None

    class FakeConnectCM:
        async def __aenter__(self):
            return FakeSession()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    fake_client = MagicMock()
    fake_client.aio.live.connect.side_effect = lambda **kwargs: FakeConnectCM()

    async def _run():
        nonlocal idx
        with patch('app.gemini_live.genai.Client', return_value=fake_client):
            translator = GeminiLiveTranslator(
                api_key='fake-key',
                channel_id='outgoing',
                hangover_seconds=0.04,
                standby_seconds=0.08,
            )
        translator.on_status = lambda state, detail, channel: statuses.append((state, channel))

        async def read_chunk(_size):
            nonlocal idx
            if idx < 10:
                idx += 1
                await asyncio.sleep(0.005)
                return silent
            await asyncio.sleep(0.03)
            translator.stop()
            return b''

        await translator.run_streaming_loop(read_chunk, chunk_size=640)

    asyncio.run(_run())

    assert not any(call.get('audio_stream_end') is True for call in sent_calls)
    assert not any(state == 'standby' for state, _ in statuses)
    assert len([call for call in sent_calls if 'audio' in call]) == 10
