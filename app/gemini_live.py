"""
Gemini Live Translation client.
Manages the WebSocket session to gemini-4-live-translate,
streams input audio via a decoupled bounded asyncio queue, dispatches output
audio for hardware playback, and publishes transcription tokens to subscribers.

Each instance can be tagged with a channel_id ("outgoing" or "incoming")
to support bidirectional meeting translation with independent sessions.
Includes session resumption, automatic GoAway / disconnect recovery,
safety/refusal filtering, and optional digital-silence gating with proactive
standby for incoming virtual-cable audio.
"""

import asyncio
import base64
import time
from google import genai
from google.genai import types

from app.audio_stream_gate import (
    AudioStreamGate,
    DropSilent,
    EnterStandby,
    FlushAndGate,
    ResumeWithPreRoll,
    SendChunk,
)
from app.config import DEFAULT_MODEL_ID

_AUDIO_STREAM_END = object()

_SENTENCE_TERMINATORS = (
    ".", "!", "?", "\u2026",
    "\u1362", "\u1367", "\u1368",  # Ethiopic
    "\u3002", "\uff01", "\uff1f",  # CJK / fullwidth
    "\u061f", "\u06d4",            # Arabic
    "\u0964", "\u0965",            # Devanagari
    "\u0589",                      # Armenian
    "\u104b",                      # Myanmar
)

_SAFETY_FINISH_REASONS = frozenset({"SAFETY", "BLOCKLIST", "PROHIBITED_CONTENT"})


def is_model_refusal(text: str) -> bool:
    """Detect model safety/refusal text matching Android GeminiLiveClient.isModelRefusal()."""
    lower = text.strip().lower()
    return (
        "language model" in lower
        or "only a model" in lower
        or "i'm only a model" in lower
        or ("as an ai" in lower and ("cannot" in lower or "can't" in lower or "unable" in lower))
        or ("cannot provide" in lower and ("translation" in lower or "request" in lower or "output" in lower))
        or ("can't provide" in lower and ("translation" in lower or "request" in lower or "output" in lower))
        or ("unable to provide" in lower and "translation" in lower)
        or "cannot translate" in lower
        or "can't translate" in lower
        or "unable to translate" in lower
        or "safety guidelines" in lower
        or "safety policy" in lower
        or "violates safety" in lower
        or "harmful content" in lower
        or "unable to fulfill this request" in lower
        or "cannot fulfill this request" in lower
    )


class GeminiLiveTranslator:
    """
    Manages a live translation session with the Gemini Live API.

    Events are dispatched via callback functions:
        on_output_audio(data: bytes)         — translated PCM audio chunk
        on_input_transcript(text: str, lang: str | None) — original speech token + Gemini language
        on_output_transcript(text: str)      — translated speech transcription token
        on_turn_complete()                   — turn/generation completion or interruption
        on_status(state: str, detail: str)   — session state changes

    All callbacks include a `channel` keyword argument identifying
    the source channel ("outgoing" or "incoming").
    """

    # Bound upstream audio queue to ~800ms of audio (20 chunks @ 40ms)
    # so network stalls never cause unbounded latency drift.
    MAX_UPSTREAM_CHUNKS = 20

    def __init__(
        self,
        api_key: str,
        model_id: str = DEFAULT_MODEL_ID,
        target_language: str = "en",
        rate_in: int = 16000,
        echo_target_language: bool = False,
        channel_id: str = "outgoing",
        enable_silence_gating: bool | None = None,
        hangover_seconds: float = 2.0,
        standby_seconds: float = 90.0,
        pre_roll_seconds: float = 0.4,
    ):
        self.api_key = api_key
        self.model_id = model_id
        self.target_language = target_language
        self.rate_in = rate_in
        self.echo_target_language = echo_target_language
        self.channel_id = channel_id
        self.enable_silence_gating = (
            (channel_id == "incoming") if enable_silence_gating is None else bool(enable_silence_gating)
        )
        self._hangover_seconds = hangover_seconds
        self._standby_seconds = standby_seconds
        self._pre_roll_seconds = pre_roll_seconds

        self._client = genai.Client(api_key=api_key)
        self._session = None
        self._running = True  # Set True immediately on construction to prevent idle-monitor races
        self._state = "connecting"
        self._start_time = time.time()
        self._resumption_handle: str | None = None
        self._detected_input_lang: str | None = None

        # Callbacks (set by the server layer)
        self.on_output_audio = None
        self.on_input_transcript = None
        self.on_output_transcript = None
        self.on_turn_complete = None
        self.on_status = None

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def state(self) -> str:
        return self._state

    @property
    def elapsed_seconds(self) -> float:
        if self._start_time is None:
            return 0.0
        return time.time() - self._start_time

    def stop(self):
        """Signals the streaming loop to terminate."""
        self._running = False

    def _build_config(self, use_resumption: bool = True) -> types.LiveConnectConfig:
        """Build the Gemini Live connection configuration with session resumption."""
        if use_resumption and self._resumption_handle:
            resumption_config = types.SessionResumptionConfig(
                handle=self._resumption_handle,
            )
        else:
            resumption_config = types.SessionResumptionConfig()

        return types.LiveConnectConfig(
            response_modalities=["AUDIO"],
            input_audio_transcription=types.AudioTranscriptionConfig(),
            output_audio_transcription=types.AudioTranscriptionConfig(),
            translation_config=types.TranslationConfig(
                target_language_code=self.target_language,
                echo_target_language=self.echo_target_language,
            ),
            session_resumption=resumption_config,
        )

    async def run_streaming_loop(self, read_chunk_async_fn, chunk_size: int = 640):
        """
        Connects to Gemini Live API using async context manager and runs
        bi-directional audio & text streaming concurrently until stopped.
        Automatically handles session resumption, GoAway signals, and transient
        disconnects without losing resumption handles.
        """
        self._running = True
        self._start_time = time.time()
        retry_delay = 0.5
        consecutive_errors = 0
        max_consecutive_errors = 5
        mime_type = f"audio/pcm;rate={self.rate_in}"
        gate = AudioStreamGate.from_timing(
            rate_in=self.rate_in,
            chunk_size=chunk_size,
            hangover_seconds=self._hangover_seconds,
            standby_seconds=self._standby_seconds,
            pre_roll_seconds=self._pre_roll_seconds,
        )
        in_standby = False
        pre_roll_chunks: list[bytes] = []

        try:
            while self._running:
                if in_standby:
                    while self._running and in_standby:
                        data = await read_chunk_async_fn(chunk_size)
                        if not self._running:
                            break
                        if not data:
                            await asyncio.sleep(0.01)
                            continue
                        action = gate.process_chunk(
                            data,
                            is_internal_audio=self.enable_silence_gating,
                            is_explicit_mute=False,
                        )
                        if isinstance(action, ResumeWithPreRoll):
                            pre_roll_chunks = list(action.chunks)
                            in_standby = False
                            consecutive_errors = 0
                            retry_delay = 0.5
                            break
                    if not self._running:
                        break

                conn_active = asyncio.Event()
                conn_active.set()
                go_away_pending = False
                used_handle_on_connect = bool(self._resumption_handle)
                connected_successfully = False

                try:
                    config = self._build_config(use_resumption=True)
                    if self._resumption_handle:
                        self._emit_status("refreshing", f"[{self.channel_id}] Resuming live translation session...")
                    else:
                        self._emit_status("connecting", f"[{self.channel_id}] Connecting to Gemini Live API...")

                    async with self._client.aio.live.connect(model=self.model_id, config=config) as session:
                        self._session = session
                        connected_successfully = True
                        consecutive_errors = 0
                        retry_delay = 0.5
                        self._emit_status("connected", f"[{self.channel_id}] Connected to {self.model_id}")

                        queue_max = max(self.MAX_UPSTREAM_CHUNKS, len(pre_roll_chunks) + 1)
                        upstream_queue: asyncio.Queue[object] = asyncio.Queue(maxsize=queue_max)
                        if pre_roll_chunks:
                            for chunk in pre_roll_chunks:
                                if chunk:
                                    upstream_queue.put_nowait(chunk)
                            pre_roll_chunks.clear()

                        def _enqueue_item(item: object) -> None:
                            if upstream_queue.full():
                                try:
                                    upstream_queue.get_nowait()
                                except asyncio.QueueEmpty:
                                    pass
                            try:
                                upstream_queue.put_nowait(item)
                            except asyncio.QueueFull:
                                pass

                        async def audio_capture_producer():
                            """Continuously drains PortAudio hardware buffer independent of network backpressure."""
                            nonlocal in_standby
                            while self._running and conn_active.is_set():
                                data = await read_chunk_async_fn(chunk_size)
                                if not self._running or not conn_active.is_set():
                                    break
                                if not data:
                                    await asyncio.sleep(0.005)
                                    continue

                                action = gate.process_chunk(
                                    data,
                                    is_internal_audio=self.enable_silence_gating,
                                    is_explicit_mute=False,
                                )
                                if isinstance(action, SendChunk):
                                    _enqueue_item(action.chunk)
                                elif isinstance(action, FlushAndGate):
                                    _enqueue_item(_AUDIO_STREAM_END)
                                elif isinstance(action, DropSilent):
                                    continue
                                elif isinstance(action, EnterStandby):
                                    in_standby = True
                                    self._resumption_handle = None
                                    self._emit_status(
                                        "standby",
                                        f"[{self.channel_id}] Standby — waiting for audio...",
                                    )
                                    conn_active.clear()
                                    break
                                elif isinstance(action, ResumeWithPreRoll):
                                    for chunk in action.chunks:
                                        if chunk:
                                            _enqueue_item(chunk)

                        async def audio_network_sender():
                            """Streams queued PCM frames and audio_stream_end signals over the WebSocket."""
                            while self._running and conn_active.is_set():
                                try:
                                    data = await asyncio.wait_for(upstream_queue.get(), timeout=0.1)
                                except asyncio.TimeoutError:
                                    continue
                                if data is None or not self._running or not conn_active.is_set():
                                    break
                                try:
                                    if data is _AUDIO_STREAM_END:
                                        await session.send_realtime_input(audio_stream_end=True)
                                    else:
                                        await session.send_realtime_input(
                                            audio=types.Blob(data=data, mime_type=mime_type)
                                        )
                                except Exception:
                                    conn_active.clear()
                                    break

                        async def translation_receiver():
                            nonlocal go_away_pending
                            new_line = False
                            while self._running and conn_active.is_set():
                                received_any_in_turn = False
                                try:
                                    async for response in session.receive():
                                        received_any_in_turn = True
                                        if not self._running or not conn_active.is_set():
                                            break

                                        # Update session resumption handle if available
                                        if response.session_resumption_update:
                                            sru = response.session_resumption_update
                                            if getattr(sru, "resumable", False) and getattr(sru, "new_handle", None):
                                                self._resumption_handle = sru.new_handle

                                        # Handle GoAway signal: reconnect immediately when no server_content accompanies it
                                        # (or at the next turn boundary if server_content is present).
                                        if response.go_away:
                                            time_left = getattr(response.go_away, "time_left", "soon")
                                            self._emit_status(
                                                "refreshing",
                                                f"[{self.channel_id}] Session renewing (GoAway received, time left: {time_left})...",
                                            )
                                            go_away_pending = True

                                        sc = response.server_content
                                        if sc:
                                            reason = getattr(sc, "turn_complete_reason", None) or getattr(
                                                sc, "finish_reason", None
                                            )
                                            if reason:
                                                reason_name = getattr(reason, "name", str(reason)).upper()
                                                if reason_name in _SAFETY_FINISH_REASONS:
                                                    print(
                                                        f"[{self.channel_id}] Translation blocked by safety policy ({reason_name})"
                                                    )

                                            # Input transcription with Gemini language detection
                                            if sc.input_transcription:
                                                text = getattr(sc.input_transcription, "text", "") or ""
                                                detected_lang = getattr(sc.input_transcription, "language_code", None)
                                                if detected_lang:
                                                    self._detected_input_lang = detected_lang
                                                lang = detected_lang or self._detected_input_lang
                                                if text and self.on_input_transcript:
                                                    self.on_input_transcript(text, lang, channel=self.channel_id)

                                            # Output transcription (translated speech text)
                                            has_output_transcription = False
                                            if sc.output_transcription and sc.output_transcription.text:
                                                has_output_transcription = True
                                                text = sc.output_transcription.text
                                                if is_model_refusal(text):
                                                    print(
                                                        f'[{self.channel_id}] Model refusal filtered: "{text.strip()}"'
                                                    )
                                                else:
                                                    if new_line:
                                                        text = text.lstrip()
                                                    new_line = text.rstrip().endswith(_SENTENCE_TERMINATORS)
                                                    if self.on_output_transcript:
                                                        self.on_output_transcript(
                                                            text + ("\n" if new_line else ""),
                                                            channel=self.channel_id,
                                                        )

                                            # Model turn — contains translated audio data
                                            if sc.model_turn:
                                                for part in sc.model_turn.parts:
                                                    if part.inline_data and part.inline_data.data:
                                                        raw_audio = part.inline_data.data
                                                        if isinstance(raw_audio, str):
                                                            try:
                                                                raw_audio = base64.b64decode(raw_audio)
                                                            except Exception:
                                                                pass
                                                        if self.on_output_audio and raw_audio:
                                                            self.on_output_audio(raw_audio, channel=self.channel_id)
                                                    # Only fallback to part.text if output_transcription was not emitted
                                                    if part.text and not has_output_transcription:
                                                        if is_model_refusal(part.text):
                                                            print(
                                                                f'[{self.channel_id}] Model refusal filtered: "{part.text.strip()}"'
                                                            )
                                                        elif self.on_output_transcript:
                                                            self.on_output_transcript(
                                                                part.text, channel=self.channel_id
                                                            )

                                            turn_ended = bool(
                                                getattr(sc, "turn_complete", False)
                                                or getattr(sc, "generation_complete", False)
                                                or getattr(sc, "interrupted", False)
                                            )
                                            if turn_ended:
                                                self._detected_input_lang = None
                                                if self.on_turn_complete:
                                                    self.on_turn_complete(channel=self.channel_id)

                                            # If GoAway is pending and the current turn completed, reconnect gracefully
                                            if go_away_pending and getattr(sc, "turn_complete", False):
                                                conn_active.clear()
                                                break
                                        elif go_away_pending:
                                            conn_active.clear()
                                            break

                                except Exception as e:
                                    conn_active.clear()
                                    err_str = str(e)
                                    if "1000" in err_str or getattr(e, "code", None) in (1000, 1001):
                                        break
                                    raise

                                # Prevent 100% CPU spin loop if session.receive() iterator exhausted on clean EOF
                                if not received_any_in_turn or go_away_pending:
                                    conn_active.clear()
                                    break

                        producer_task = asyncio.create_task(audio_capture_producer())
                        sender_task = asyncio.create_task(audio_network_sender())
                        receiver_task = asyncio.create_task(translation_receiver())
                        tasks = [producer_task, sender_task, receiver_task]

                        done, pending = await asyncio.wait(
                            tasks,
                            return_when=asyncio.FIRST_COMPLETED,
                        )

                        conn_active.clear()
                        try:
                            upstream_queue.put_nowait(None)
                        except Exception:
                            pass

                        for t in pending:
                            t.cancel()
                        if pending:
                            await asyncio.gather(*pending, return_exceptions=True)

                        for t in done:
                            if not t.cancelled() and t.exception():
                                exc = t.exception()
                                exc_str = str(exc)
                                if "1000" in exc_str or getattr(exc, "code", None) in (1000, 1001):
                                    continue
                                raise exc

                except asyncio.CancelledError:
                    break
                except Exception as e:
                    if not self._running:
                        break

                    consecutive_errors += 1
                    err_str = str(e)

                    if "401" in err_str or "API_KEY_INVALID" in err_str or "PERMISSION_DENIED" in err_str:
                        self._emit_status("error", f"[{self.channel_id}] Fatal API Error: {e}")
                        raise

                    # Only invalidate the resumption handle if the connection handshake itself
                    # rejected the handle (not when an already-connected session drops mid-stream!)
                    if used_handle_on_connect and not connected_successfully:
                        self._resumption_handle = None
                        consecutive_errors = max(0, consecutive_errors - 1)

                    if consecutive_errors >= max_consecutive_errors:
                        self._emit_status("error", f"[{self.channel_id}] Max reconnection attempts reached: {e}")
                        raise

                    delay = min(retry_delay, 5.0)
                    self._emit_status(
                        "reconnecting",
                        f"[{self.channel_id}] Connection lost ({e}). Reconnecting in {delay:.1f}s...",
                    )
                    await asyncio.sleep(delay)
                    retry_delay = min(retry_delay * 1.5, 5.0)
                finally:
                    self._session = None

        except asyncio.CancelledError:
            pass
        finally:
            self._running = False
            self._session = None
            self._start_time = None
            self._resumption_handle = None
            self._emit_status("stopped", f"[{self.channel_id}] Session ended")

    def _emit_status(self, state: str, detail: str):
        """Dispatch a status event."""
        self._state = state
        if self.on_status:
            self.on_status(state, detail, channel=self.channel_id)
