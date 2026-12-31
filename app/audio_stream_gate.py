"""
Silence gating and proactive WebSocket standby state machine.

Ported from LiveSpeech-Translator-Android's AudioStreamGate.kt to avoid
uploading continuous digital silence on the incoming (virtual cable) channel
and to enter proactive standby before Gemini's 120-second inactivity timeout.

Hard guardrail: unmuted microphone audio (is_internal_audio=False,
is_explicit_mute=False) is NEVER inspected or gated.
"""

from collections import deque
from dataclasses import dataclass
from enum import Enum

import numpy as np


class GateState(Enum):
    ACTIVE = "active"
    HANGOVER = "hangover"
    GATED = "gated"
    STANDBY = "standby"


@dataclass(frozen=True)
class SendChunk:
    chunk: bytes


@dataclass(frozen=True)
class FlushAndGate:
    pass


@dataclass(frozen=True)
class DropSilent:
    pass


@dataclass(frozen=True)
class EnterStandby:
    pass


@dataclass(frozen=True)
class ResumeWithPreRoll:
    chunks: list[bytes]
    from_standby: bool


GateAction = SendChunk | FlushAndGate | DropSilent | EnterStandby | ResumeWithPreRoll


class AudioStreamGate:
    """
    3-stage silence gate (ACTIVE/HANGOVER -> GATED -> STANDBY) for internal
    virtual-cable audio and explicit mute states.
    """

    def __init__(
        self,
        hangover_chunks: int = 50,
        standby_chunks: int = 2250,
        pre_roll_chunks: int = 10,
        digital_silence_max_abs: int = 2,
    ):
        if hangover_chunks < 0:
            raise ValueError("hangover_chunks must be >= 0")
        if standby_chunks < hangover_chunks:
            raise ValueError("standby_chunks must be >= hangover_chunks")
        if pre_roll_chunks < 0:
            raise ValueError("pre_roll_chunks must be >= 0")
        if digital_silence_max_abs < 0:
            raise ValueError("digital_silence_max_abs must be >= 0")

        self._hangover_chunks = hangover_chunks
        self._standby_chunks = standby_chunks
        self._pre_roll_chunks = pre_roll_chunks
        self._digital_silence_max_abs = digital_silence_max_abs

        self._state = GateState.ACTIVE
        self._silent_chunk_count = 0
        self._pre_roll: deque[bytes] = deque(maxlen=pre_roll_chunks if pre_roll_chunks > 0 else 0)

    @classmethod
    def from_timing(
        cls,
        rate_in: int = 16000,
        chunk_size: int = 640,
        hangover_seconds: float = 2.0,
        standby_seconds: float = 90.0,
        pre_roll_seconds: float = 0.4,
        digital_silence_max_abs: int = 2,
    ) -> "AudioStreamGate":
        """Build a gate with chunk thresholds derived from sample rate and chunk size."""
        if rate_in <= 0:
            raise ValueError("rate_in must be > 0")
        if chunk_size <= 0:
            raise ValueError("chunk_size must be > 0")
        chunk_seconds = chunk_size / float(rate_in)
        hangover_chunks = max(0, round(hangover_seconds / chunk_seconds))
        standby_chunks = max(hangover_chunks, round(standby_seconds / chunk_seconds))
        pre_roll_chunks = max(0, round(pre_roll_seconds / chunk_seconds))
        return cls(
            hangover_chunks=hangover_chunks,
            standby_chunks=standby_chunks,
            pre_roll_chunks=pre_roll_chunks,
            digital_silence_max_abs=digital_silence_max_abs,
        )

    @property
    def state(self) -> GateState:
        return self._state

    def reset(self) -> None:
        self._state = GateState.ACTIVE
        self._silent_chunk_count = 0
        self._pre_roll.clear()

    def process_chunk(
        self,
        pcm_chunk: bytes,
        is_internal_audio: bool,
        is_explicit_mute: bool = False,
    ) -> GateAction:
        if is_explicit_mute:
            self._pre_roll.clear()
            if self._state in (GateState.ACTIVE, GateState.HANGOVER):
                self._state = GateState.GATED
                self._silent_chunk_count = 1
                return FlushAndGate()
            if self._state == GateState.GATED:
                self._silent_chunk_count += 1
                if self._silent_chunk_count > self._standby_chunks:
                    self._state = GateState.STANDBY
                    return EnterStandby()
                return DropSilent()
            self._silent_chunk_count += 1
            return DropSilent()

        if not is_internal_audio:
            # Unmuted microphone mode: NEVER inspect PCM amplitude or gate audio.
            if self._state in (GateState.ACTIVE, GateState.HANGOVER):
                self._state = GateState.ACTIVE
                self._silent_chunk_count = 0
                self._pre_roll.clear()
                return SendChunk(pcm_chunk)
            from_standby = self._state == GateState.STANDBY
            self._state = GateState.ACTIVE
            self._silent_chunk_count = 0
            self._pre_roll.clear()
            return ResumeWithPreRoll(chunks=[pcm_chunk], from_standby=from_standby)

        if not self._is_digital_silence(pcm_chunk):
            if self._state in (GateState.ACTIVE, GateState.HANGOVER):
                self._state = GateState.ACTIVE
                self._silent_chunk_count = 0
                self._pre_roll.clear()
                return SendChunk(pcm_chunk)
            from_standby = self._state == GateState.STANDBY
            chunks = [*self._pre_roll, pcm_chunk]
            self._pre_roll.clear()
            self._state = GateState.ACTIVE
            self._silent_chunk_count = 0
            return ResumeWithPreRoll(chunks=chunks, from_standby=from_standby)

        if self._state in (GateState.ACTIVE, GateState.HANGOVER):
            self._silent_chunk_count += 1
            if self._silent_chunk_count <= self._hangover_chunks:
                self._state = GateState.HANGOVER
                return SendChunk(pcm_chunk)
            self._state = GateState.GATED
            self._append_pre_roll(pcm_chunk)
            return FlushAndGate()

        if self._state == GateState.GATED:
            self._silent_chunk_count += 1
            self._append_pre_roll(pcm_chunk)
            if self._silent_chunk_count > self._standby_chunks:
                self._state = GateState.STANDBY
                return EnterStandby()
            return DropSilent()

        self._silent_chunk_count += 1
        self._append_pre_roll(pcm_chunk)
        return DropSilent()

    def _is_digital_silence(self, pcm_chunk: bytes) -> bool:
        even_len = len(pcm_chunk) & ~1
        if even_len < 2:
            return True
        samples = np.frombuffer(pcm_chunk[:even_len], dtype="<i2")
        if samples.size == 0:
            return True
        threshold = self._digital_silence_max_abs
        # Avoid np.abs() on int16 because abs(-32768) overflows to -32768 <= threshold.
        return not bool(((samples > threshold) | (samples < -threshold)).any())

    def _append_pre_roll(self, chunk: bytes) -> None:
        if self._pre_roll_chunks <= 0:
            return
        self._pre_roll.append(bytes(chunk))
