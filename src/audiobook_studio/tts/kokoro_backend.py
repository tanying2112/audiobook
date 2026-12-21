"""Kokoro-ONNX TTS Backend (Issue 1.1).

Local CPU-based TTS using Kokoro-ONNX model (~82M params).
Optimized for cloud_hybrid and potato hardware profiles.

Refactored to use kokoro_onnx.Kokoro class directly (fixes NpzFile .item() bug,
placeholder phonemizer, token_lengths input mismatch, style shape issues).
"""

import asyncio
import hashlib
import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

import numpy as np

from ..utils.pitch_shift import shift_semitones_array
from .engine import BaseTTSEngine, SynthesisResult, TTSTaskPayload, TTSTaskResult, TTSTaskStatus, VoiceInfo

logger = logging.getLogger(__name__)

# ── Official Kokoro Chinese G2P frontend (misaki[zh]) ──────────────────────
# Lazy module-level singleton: jieba's dictionary build costs ~0.7s once.
_ZHG2P_INSTANCE: Any = None


def _misaki_zh_phonemes(text: str) -> Optional[str]:
    """Convert Chinese text to Kokoro's misaki phoneme format.

    Returns None (caller falls back to espeak) when misaki[zh] is not
    installed or the text yields nothing. Char coverage of the misaki
    output against kokoro_onnx's vocab was verified at 100% (incl. the
    tone arrows ↘↗→↓), so the result feeds the model directly.
    """
    global _ZHG2P_INSTANCE
    try:
        if _ZHG2P_INSTANCE is None:
            from misaki.zh import ZHG2P

            _ZHG2P_INSTANCE = ZHG2P()
        phonemes, _ = _ZHG2P_INSTANCE(text)
        return phonemes or None
    except ImportError:
        logger.debug("misaki[zh] not installed; zh falls back to espeak G2P")
        return None
    except Exception as e:  # noqa: BLE001
        logger.warning(f"misaki zh G2P failed ({e}); falling back to espeak")
        return None


# Kokoro voice presets (from kokoro-onnx voice list)
KOKORO_VOICES: Dict[str, Dict[str, str]] = {
    "af": {
        "name": "af",
        "language": "en",
        "gender": "female",
        "description": "American Female",
    },
    "af_bella": {
        "name": "af_bella",
        "language": "en",
        "gender": "female",
        "description": "American Female - Bella",
    },
    "af_nicole": {
        "name": "af_nicole",
        "language": "en",
        "gender": "female",
        "description": "American Female - Nicole",
    },
    "af_sarah": {
        "name": "af_sarah",
        "language": "en",
        "gender": "female",
        "description": "American Female - Sarah",
    },
    "af_sky": {
        "name": "af_sky",
        "language": "en",
        "gender": "female",
        "description": "American Female - Sky",
    },
    "am_adam": {
        "name": "am_adam",
        "language": "en",
        "gender": "male",
        "description": "American Male - Adam",
    },
    "am_michael": {
        "name": "am_michael",
        "language": "en",
        "gender": "male",
        "description": "American Male - Michael",
    },
    "bf_emma": {
        "name": "bf_emma",
        "language": "en",
        "gender": "female",
        "description": "British Female - Emma",
    },
    "bf_isabella": {
        "name": "bf_isabella",
        "language": "en",
        "gender": "female",
        "description": "British Female - Isabella",
    },
    "bm_george": {
        "name": "bm_george",
        "language": "en",
        "gender": "male",
        "description": "British Male - George",
    },
    "bm_lewis": {
        "name": "bm_lewis",
        "language": "en",
        "gender": "male",
        "description": "British Male - Lewis",
    },
    "zf_xiaoxiao": {
        "name": "zf_xiaoxiao",
        "language": "zh",
        "gender": "female",
        "description": "中文女声 - Xiaoxiao",
    },
    "zf_xiaobei": {
        "name": "zf_xiaobei",
        "language": "zh",
        "gender": "female",
        "description": "中文女声 - Xiaobei",
    },
    "zf_xiaoni": {
        "name": "zf_xiaoni",
        "language": "zh",
        "gender": "female",
        "description": "中文女声 - Xiaoni",
    },
    "zf_xiaoxuan": {
        "name": "zf_xiaoxuan",
        "language": "zh",
        "gender": "female",
        "description": "中文女声 - Xiaoxuan",
    },
    "zm_yunjian": {
        "name": "zm_yunjian",
        "language": "zh",
        "gender": "male",
        "description": "中文男声 - Yunjian",
    },
    "zm_yunxi": {
        "name": "zm_yunxi",
        "language": "zh",
        "gender": "male",
        "description": "中文男声 - Yunxi",
    },
    "zm_yunxia": {
        "name": "zm_yunxia",
        "language": "zh",
        "gender": "male",
        "description": "中文男声 - Yunxia",
    },
    "zm_yunyang": {
        "name": "zm_yunyang",
        "language": "zh",
        "gender": "male",
        "description": "中文男声 - Yunyang",
    },
}


# v6-validated blend voices (dual-timbre: weighted linear mix of style tensors).
KOKORO_BLEND_VOICES: Dict[str, Dict[str, str]] = {
    "am_onyx*0.65+am_fenrir*0.35": {
        "name": "am_onyx*0.65+am_fenrir*0.35",
        "language": "en",
        "gender": "male",
        "description": "Blend: American Male Onyx 65% + Fenrir 35% (v6 coach voice)",
    },
}


_BLEND_VOICE_RE = re.compile(r"^[A-Za-z0-9_]+(\*[0-9.]+)?(\+[A-Za-z0-9_]+(\*[0-9.]+)?)*$")


def parse_blend_voice(voice_id: str) -> Optional[List[Tuple[str, float]]]:
    """Parse blend voice syntax: "a*0.65+b*0.35" -> [("a", 0.65), ("b", 0.35)].

    - No weights ("a+b+c") -> equal weights normalized to sum 1.0.
    - Partial weights -> missing weights share the remainder (1 - sum_explicit);
      if remainder <= 0, fall back to equal weights then normalize.
    - Returns None when voice_id is not blend syntax.
    """
    if not voice_id or "+" not in voice_id:
        return None
    if not _BLEND_VOICE_RE.match(voice_id):
        return None
    parts = voice_id.split("+")
    comps: List[Tuple[str, Optional[float]]] = []
    for p in parts:
        if "*" in p:
            name, _, w = p.partition("*")
            try:
                comps.append((name, float(w)))
            except ValueError:
                return None
        else:
            comps.append((p, None))
    # Resolve weights
    names = [n for n, _ in comps]
    explicit_sum = sum(w for _, w in comps if w is not None)
    n_missing = sum(1 for _, w in comps if w is None)
    n_total = len(comps)
    if n_missing == 0:
        weights = [w for _, w in comps]
        total = sum(weights)
        if total <= 0:  # all weights zero ("a*0+b*0") -> equal weights
            return [(name, 1.0 / n_total) for name in names]
        return [(name, w / total) for name, w in zip(names, weights, strict=False)]
    elif explicit_sum < 1.0:
        missing_share = (1.0 - explicit_sum) / n_missing
    else:
        missing_share = (explicit_sum / (n_total - n_missing)) if (n_total - n_missing) else 1.0
    weights = [w if w is not None else missing_share for _, w in comps]
    total = sum(weights)
    if total <= 0:  # degenerate weights -> equal weights
        return [(name, 1.0 / n_total) for name in names]
    return [(name, w / total) for name, w in zip(names, weights, strict=False)]


def _kokoro_voice_lang(voice_id: str) -> str:
    """Resolve language for a voice_id (supports blend syntax)."""
    comps = parse_blend_voice(voice_id)
    if comps:
        return KOKORO_VOICES.get(comps[0][0], {}).get("language", "en")
    return KOKORO_VOICES.get(voice_id, {}).get("language", "en")


class KokoroBackend(BaseTTSEngine):
    """Kokoro-ONNX TTS Backend for local CPU synthesis.

    Wraps kokoro_onnx.Kokoro class which handles tokenization, phonemization,
    and ONNX inference correctly (fixes bugs in prior manual implementation).
    """

    def __init__(
        self,
        model_path: Optional[str] = None,
        voices_path: Optional[str] = None,
        device: str = "cpu",
        sample_rate: int = 24000,
        providers: Optional[List[str]] = None,
        session_options: Optional[Dict[str, Any]] = None,
        mock_mode: bool = False,
        output_dir: str = "./output",
        max_concurrent: int = 2,
        zh_g2p: str = "espeak",
        sentence_pause: float = 0.25,
        clause_pause: float = 0.1,
        **kwargs: Any,
    ):
        super().__init__(output_dir=output_dir, max_concurrent=max_concurrent)
        self.model_path = model_path
        self.voices_path = voices_path
        # Chinese G2P frontend: "espeak" (kokoro_onnx default) or "misaki"
        # (official Kokoro zh frontend; noticeably better tone/prosody).
        self.zh_g2p = zh_g2p
        # Prosodic pauses (seconds) kokoro_onnx inserts at sentence/clause
        # punctuation. Defaults mirror kokoro_onnx's own, so omitting both
        # leaves behavior unchanged.
        self.sentence_pause = sentence_pause
        self.clause_pause = clause_pause
        self.device = device
        self.sample_rate = sample_rate
        self.providers = providers or ["CPUExecutionProvider"]
        self.session_options = session_options or {}
        self.mock_mode = mock_mode
        self._kokoro = None
        self._loaded = False
        self._initialized = False
        self._session = None
        self._voice_embeddings: Dict[str, Any] = {}
        self._blended_voices: Dict[str, Any] = {}
        # In mock mode, pre-populate voice embeddings from KOKORO_VOICES registry
        if self.mock_mode:
            self._voice_embeddings = KOKORO_VOICES.copy()

    @property
    def engine_name(self) -> str:
        return "kokoro"

    @property
    def is_available(self) -> bool:
        return self._loaded

    async def initialize(self) -> None:
        """Initialize kokoro_onnx.Kokoro instance."""
        if self.mock_mode:
            self._loaded = True
            self._initialized = True
            # In mock mode, voice_embeddings is already populated in __init__
            logger.info("KokoroBackend initialized in mock mode")
            return

        try:
            from kokoro_onnx import Kokoro

            # Resolve model path
            if self.model_path is None:
                self.model_path = str(Path("models/kokoro-v1.0.onnx").absolute())

            if not Path(self.model_path).exists():
                raise FileNotFoundError(f"Kokoro model not found: {self.model_path}")

            # Resolve voices path
            if self.voices_path is None:
                self.voices_path = str(Path("models/voices-v1.0.bin").absolute())

            if not Path(self.voices_path).exists():
                raise FileNotFoundError(f"Kokoro voices not found: {self.voices_path}")

            # Create Kokoro instance - this handles ONNX session, phonemizer, voice embeddings correctly
            self._kokoro = Kokoro(self.model_path, self.voices_path)
            # For backward compatibility with tests that check _session attribute
            self._session = getattr(self._kokoro, "session", None)

            self._loaded = True
            self._initialized = True
            logger.info(
                f"Kokoro-ONNX initialized via kokoro_onnx.Kokoro: "
                f"model={self.model_path}, voices={self.voices_path}"
            )

        except ImportError:
            logger.error("kokoro-onnx not installed. Run: pip install kokoro-onnx")
            raise
        except Exception as e:
            logger.error(f"Failed to initialize Kokoro backend: {e}")
            raise

    async def _synthesize_internal(
        self,
        text: str,
        voice_id: str,
        output_path: Path,
        prosody: Optional[Dict[str, Any]] = None,
        reference_audio: Optional[str] = None,
        embedding: Optional[np.ndarray] = None,
        **kwargs: Any,
    ) -> SynthesisResult:
        """Internal synthesis method using kokoro_onnx.Kokoro.create()."""
        if not self._loaded:
            await self.initialize()

        # Mock mode: create empty audio file
        if self.mock_mode:
            import soundfile as sf

            dummy_audio = np.zeros(48000, dtype=np.float32)  # 1 second silence
            sf.write(str(output_path), dummy_audio, self.sample_rate)
            text_hash = hashlib.sha256(text.encode(), usedforsecurity=False).hexdigest()[:12]
            return SynthesisResult(
                audio_path=str(output_path),
                duration_ms=1000,
                engine="kokoro",
                voice_id=voice_id,
                text_hash=text_hash,
                sample_rate=self.sample_rate,
            )

        else:  # pragma: no cover
            # ─── Real inference path (requires kokoro_onnx model + weights) ───
            # Determine language from voice_id (blend-aware; fallback to 'en')
            lang = _kokoro_voice_lang(voice_id)

            # Map language codes for phonemizer (espeak-ng):
            #   - 'zh' -> 'cmn' (espeak uses cmn for Mandarin)
            #   - 'en' -> 'en-us' (espeak rejects the bare 'en' code; kokoro_onnx
            #     tokenizer expects a region-specific code like 'en-us'/'en-gb')
            phonemizer_lang = "cmn" if lang == "zh" else ("en-us" if lang == "en" else lang)

            # Map prosody rate to speed
            speed = prosody.get("rate", 1.0) if prosody else 1.0

            # ── Emotion tag → prosody mapping for Kokoro ──
            # Kokoro supports speed control; pitch/volume handled post-synthesis
            emotion_prosody_map = {
                "happy": {"speed": 1.15, "volume_db": 2.0},
                "sad": {"speed": 0.85, "volume_db": -2.0},
                "angry": {"speed": 1.2, "volume_db": 3.0},
                "fearful": {"speed": 1.25, "volume_db": 1.5},
                "surprised": {"speed": 1.3, "volume_db": 2.0},
                "calm": {"speed": 0.85, "volume_db": -1.5},
                "neutral": {"speed": 1.0, "volume_db": 0.0},
            }

            if prosody:
                emotion = prosody.get("emotion", "neutral")
                if emotion in emotion_prosody_map:
                    ep = emotion_prosody_map[emotion]
                    # An explicit rate is an absolute production setting (e.g. 1.25x);
                    # emotion may adjust timbre/volume but must not silently replace speed.
                    if not prosody or prosody.get("rate") is None:
                        speed = ep["speed"]
                    # Volume adjustment applied post-synthesis
                    prosody["volume"] = prosody.get("volume", 0) + ep["volume_db"]

            # Voice cloning: if embedding provided, we'd need custom handling
            # For now, use standard voice_id mapping
            if embedding is not None:
                logger.warning(
                    "Custom voice embedding provided but not supported by kokoro_onnx.Kokoro yet; using voice_id"
                )

            # Run synthesis via kokoro_onnx.Kokoro.create()
            # This handles tokenization, phonemization, and inference correctly
            # Blend voice syntax ("am_onyx*0.65+am_fenrir*0.35") resolves to a
            # weighted-sum style tensor; kokoro_onnx.create() accepts NDArray.
            voice_arg = self._resolve_blend_voice(voice_id)
            try:
                # kokoro_onnx.Kokoro.create() returns (audio_array, sample_rate).
                # Kokoro's context window is 510 phonemes — longer texts crash with
                # "index 510 is out of bounds" — so long paragraphs are split into
                # sentence-bounded chunks and the audio is concatenated.
                audio, sample_rate = await asyncio.get_running_loop().run_in_executor(
                    None,
                    lambda: self._create_chunked(
                        text=text,
                        voice=voice_arg,
                        speed=speed,
                        lang=phonemizer_lang,
                    ),
                )
            except Exception as e:
                logger.error(f"Kokoro synthesis failed: {e}")
                raise

            # ── H4: Duration rationality guard ──
            # Detect when Kokoro produces excessively long audio for short text
            # (observed: 2s text → 31.7s audio with 58/63 half-second windows non-silent)
            estimated_ms = self.estimate_duration(text, voice_id, prosody={"rate": speed})
            actual_ms = int(len(audio) / sample_rate * 1000)
            ratio = actual_ms / max(estimated_ms, 1)
            if ratio > 3.0:  # Actual duration > 3x estimate
                logger.warning(
                    f"H4 guard triggered: Kokoro produced suspiciously long audio "
                    f"(actual={actual_ms}ms, estimated={estimated_ms}ms, ratio={ratio:.1f}x). "
                    f"text_len={len(text)}, voice={voice_id}, lang={phonemizer_lang}. "
                    f"Audio may contain repeated chunks or excessive silence."
                )
                # Optional: truncate to reasonable limit (3x estimate)
                max_samples = int(sample_rate * estimated_ms * 3.0 / 1000)
                if len(audio) > max_samples:
                    logger.warning(f"Truncating audio from {actual_ms}ms to {max_samples/sample_rate*1000:.0f}ms")
                    audio = audio[:max_samples]

            # Apply prosody adjustments (volume, pitch - pitch not directly supported)
            if prosody:
                volume = prosody.get("volume", 0)  # dB
                if volume != 0:
                    audio = audio * (10 ** (volume / 20.0))

            # ── Pitch shift (v6 evidence: ffmpeg band-shift keeps UTMOS ~4.46;
            # librosa phase-vocoder collapses to 1.33) ──
            # Applied in-memory via temp float WAV round-trip; atempo restores
            # duration so duration_ms stays correct. Fails soft: on ffmpeg
            # error the un-shifted audio is kept (module-level one-time warn).
            pitch_st = float(prosody.get("pitch", 0.0) or 0.0) if prosody else 0.0
            if abs(pitch_st) >= 0.001:
                audio = shift_semitones_array(np.asarray(audio, dtype=np.float32), sample_rate, pitch_st)

            # Save as WAV then convert to MP3
            import soundfile as sf

            wav_path = output_path.with_suffix(".wav")
            # Ensure output directory exists
            output_path.parent.mkdir(parents=True, exist_ok=True)
            sf.write(str(wav_path), audio, sample_rate)

            # Convert to MP3 if needed
            if output_path.suffix == ".mp3":
                import subprocess

                result = subprocess.run(
                    [
                        "ffmpeg",
                        "-y",
                        "-i",
                        str(wav_path),
                        "-c:a",
                        "libmp3lame",
                        "-b:a",
                        "128k",
                        str(output_path),
                    ],
                    capture_output=True,
                )
                if result.returncode != 0:
                    logger.warning(f"ffmpeg MP3 conversion failed: {result.stderr.decode()}")
                    # Fall back to WAV
                    output_path = wav_path
                else:
                    wav_path.unlink(missing_ok=True)

            duration_ms = int(len(audio) / sample_rate * 1000)
            text_hash = hashlib.sha256(text.encode(), usedforsecurity=False).hexdigest()[:12]

            return SynthesisResult(
                audio_path=str(output_path),
                duration_ms=duration_ms,
                engine=self.engine_name,
                voice_id=voice_id,
                text_hash=text_hash,
                sample_rate=sample_rate,
                metadata={"speed": speed},
            )

    # --- TTSEngine Protocol Implementation ---

    async def synthesize(
        self,
        payload: TTSTaskPayload,
        output_path: Path,
    ) -> TTSTaskResult:
        """Synthesize text to speech using TTSTaskPayload."""
        text = payload.text
        voice_anchor = payload.voice_anchor
        prosody = payload.prosody
        metadata = payload.metadata

        # Extract parameters from payload
        voice_id = voice_anchor.voice_id
        reference_audio = voice_anchor.reference_audio_path
        embedding = metadata.get("embedding") if metadata else None

        prosody_dict = None
        if prosody:
            prosody_dict = {
                "rate": prosody.rate,
                "pitch": prosody.pitch,
                "volume": prosody.volume,
                "emotion": prosody.emotion,
            }

        try:
            result = await self._synthesize_internal(
                text=text,
                voice_id=voice_id,
                output_path=output_path,
                prosody=prosody_dict,
                reference_audio=reference_audio,
                embedding=embedding,
            )
            return TTSTaskResult(
                task_id=self._generate_task_id(),
                status="DONE",
                audio_path=result.audio_path,
                duration_ms=result.duration_ms,
                engine=result.engine,
                text_hash=result.text_hash,
                voice_id=result.voice_id,
                started_at=None,
                metadata=getattr(result, "metadata", None),
            )
        except Exception as e:
            logger.error(f"Synthesis failed: {e}")
            return TTSTaskResult(
                task_id=self._generate_task_id(),
                status="FAILED",
                error_message=str(e),
                engine=self.engine_name,
            )

    async def submit(self, task_id: str, payload: TTSTaskPayload) -> bool:
        """Submit a task for async processing."""
        if task_id in self._tasks:
            return False
        self._tasks[task_id] = {"status": "PENDING", "payload": payload}
        asyncio.create_task(self._run_task(task_id, payload))
        return True

    async def _run_task(self, task_id: str, payload: TTSTaskPayload) -> None:
        """Background task runner."""
        try:
            self._tasks[task_id]["status"] = "RUNNING"
            output_path = self._build_output_path(task_id, payload.voice_anchor.voice_id)
            result = await self.synthesize(payload, output_path)
            self._tasks[task_id] = {"status": "DONE", "result": result}
        except Exception as e:
            self._tasks[task_id] = {"status": "FAILED", "error": str(e)}

    async def get_status(self, task_id: str) -> TTSTaskStatus:
        """Poll for task status."""
        task = self._tasks.get(task_id)
        if not task:
            return TTSTaskStatus(
                task_id=task_id,
                status="PENDING",
                error_message=f"Task {task_id} not found",
            )
        return TTSTaskStatus(
            task_id=task_id,
            status=task["status"],
            error_message=task.get("error"),
        )

    async def get_result(self, task_id: str) -> TTSTaskResult:
        """Get full task result."""
        task = self._tasks.get(task_id)
        if not task or "result" not in task:
            raise KeyError(f"Task {task_id} not found or not ready")
        return task["result"]

    async def cancel(self, task_id: str) -> bool:
        """Cancel a pending/running task."""
        task = self._tasks.get(task_id)
        if not task:
            return False
        if task["status"] in ("DONE", "FAILED"):
            return False
        task["status"] = "FAILED"
        task["error"] = "Cancelled"
        return True

    async def health_check(self) -> Dict[str, Any]:
        """Check engine health."""
        return {
            "healthy": self._loaded,
            "engine": self.engine_name,
            "loaded": self._loaded,
            "mock_mode": self.mock_mode,
            "sample_rate": self.sample_rate,
            "device": self.device,
        }

    async def warmup(self) -> bool:
        """Quick warmup for health probe - verifies model files and initializes session.

        Returns True if warmup completes within 100ms, False otherwise.
        This is a lightweight check that doesn't load full model weights.
        """
        import time

        start = time.perf_counter()

        try:
            # In mock mode, warmup is instant
            if self.mock_mode:
                self._loaded = True
                self._initialized = True
                return True
            else:  # pragma: no cover
                # ─── Real warmup (requires kokoro_onnx model files) ───
                # Verify model files exist
                if self.model_path is None:
                    self.model_path = str(Path("models/kokoro-v1.0.onnx").absolute())
                if not Path(self.model_path).exists():
                    logger.warning(f"Kokoro model not found: {self.model_path}")
                    return False

                if self.voices_path is None:
                    self.voices_path = str(Path("models/voices-v1.0.bin").absolute())
                if not Path(self.voices_path).exists():
                    logger.warning(f"Kokoro voices not found: {self.voices_path}")
                    return False

                # If already loaded, warmup is instant
                if self._loaded:
                    return True

                # Quick initialization - create ONNX session but don't load full weights
                from kokoro_onnx import Kokoro

                self._kokoro = Kokoro(self.model_path, self.voices_path)
                self._session = getattr(self._kokoro, "session", None)
                self._loaded = True
                self._initialized = True

                elapsed_ms = (time.perf_counter() - start) * 1000
                logger.info(f"KokoroBackend warmup completed in {elapsed_ms:.1f}ms")
                return elapsed_ms < 100

        except Exception as e:
            logger.error(f"KokoroBackend warmup failed: {e}")
            return False

    async def close(self) -> None:
        """Clean up kokoro instance."""
        self._kokoro = None
        self._session = None
        self._voice_embeddings = None
        self._blended_voices = {}
        self._loaded = False
        self._initialized = False
        logger.info("Kokoro backend cleaned up")

    # Kokoro's hard context limit is 510 phonemes; a phoneme count is always
    # ≤ the character count, so a conservative char budget keeps every chunk
    # safely under the limit without needing to phonemize first.
    _MAX_CHUNK_CHARS = 400

    def _split_text_for_kokoro(self, text: str) -> List[str]:
        """Split text into chunks of at most _MAX_CHUNK_CHARS characters,
        breaking on sentence boundaries (then clause boundaries, then words)
        so prosody is preserved as much as possible."""
        import re

        text = text.strip()
        if len(text) <= self._MAX_CHUNK_CHARS:
            return [text]

        sentences = re.split(r"(?<=[.!?…])\s+", text)
        chunks: List[str] = []
        current = ""
        for sent in sentences:
            if len(sent) > self._MAX_CHUNK_CHARS:
                # A single sentence longer than the budget: flush and split it
                # further on clause punctuation, then on word boundaries.
                if current:
                    chunks.append(current)
                    current = ""
                clauses = re.split(r"(?<=[,;:—–-])\s*", sent)
                piece = ""
                for cl in clauses:
                    if len(cl) > self._MAX_CHUNK_CHARS:
                        if piece:
                            chunks.append(piece)
                            piece = ""
                        words = cl.split()
                        for w in words:
                            cand = f"{piece} {w}".strip()
                            if len(cand) > self._MAX_CHUNK_CHARS and piece:
                                chunks.append(piece)
                                piece = w
                            else:
                                piece = cand
                    else:
                        cand = f"{piece} {cl}".strip()
                        if len(cand) > self._MAX_CHUNK_CHARS and piece:
                            chunks.append(piece)
                            piece = cl
                        else:
                            piece = cand
                if piece:
                    current = piece
            else:
                cand = f"{current} {sent}".strip()
                if len(cand) > self._MAX_CHUNK_CHARS and current:
                    chunks.append(current)
                    current = sent
                else:
                    current = cand
        if current:
            chunks.append(current)
        return [c for c in chunks if c]

    def _resolve_blend_voice(self, voice_id: str) -> Union[str, np.ndarray]:
        """Resolve blend voice syntax to a weighted-sum style tensor (cached).

        For "am_onyx*0.65+am_fenrir*0.35": loads each component's style tensor
        via kokoro_onnx.get_voice_style(), computes the weighted sum, caches by
        the composite key. Returns the original string when voice_id isn't
        blend syntax or no component resolves (kokoro_onnx then raises its own
        clear "Voice X not found" error for genuinely unknown voices).
        """
        comps = parse_blend_voice(voice_id)
        if comps is None or self._kokoro is None:
            return voice_id
        cached = self._blended_voices.get(voice_id)
        if cached is not None:
            return cached
        parts: List[Tuple[str, float, np.ndarray]] = []
        for name, weight in comps:
            try:
                style = np.asarray(self._kokoro.get_voice_style(name), dtype=np.float32)
            except Exception:  # noqa: BLE001 — skip missing, blend the rest
                logger.warning(f"Kokoro blend {voice_id}: component {name!r} missing; skipped")
                continue
            parts.append((name, weight, style))
        if not parts:
            logger.warning(f"Kokoro blend {voice_id}: no resolvable components; using raw id")
            return voice_id
        total = sum(w for _, w, _ in parts)
        if total <= 0:
            parts = [(n, 1.0 / len(parts), s) for n, _, s in parts]
            total = 1.0
        blended = parts[0][2] * (parts[0][1] / total)
        for _, w, s in parts[1:]:
            blended = blended + s * (w / total)
        blended = np.asarray(blended, dtype=np.float32)
        self._blended_voices[voice_id] = blended
        logger.info(f"Kokoro blend voice cached: {voice_id} from {[(n, round(w/total, 3)) for n, w, _ in parts]}")
        return blended

    def _create_chunked(
        self,
        text: str,
        voice: Union[str, np.ndarray],
        speed: float,
        lang: str,
    ):
        """Synthesize text, chunking on sentence boundaries when it exceeds
        Kokoro's 510-phoneme context window, and concatenate the audio with
        a short inter-chunk pause."""
        chunks = self._split_text_for_kokoro(text)
        if len(chunks) == 1:
            return self._create_one(chunks[0], voice, speed, lang)

        logger.info(f"Kokoro: splitting {len(text)} chars into {len(chunks)} chunks (510-phoneme limit)")
        audios = []
        sample_rate = self.sample_rate
        for i, chunk in enumerate(chunks):
            audio, sample_rate = self._create_one(chunk, voice, speed, lang)
            audios.append(audio)
            if i < len(chunks) - 1:
                audios.append(np.zeros(int(sample_rate * 0.2), dtype=audio.dtype))  # 200ms pause
        return np.concatenate(audios), sample_rate

    def _create_one(self, chunk: str, voice: Union[str, np.ndarray], speed: float, lang: str):
        """Synthesize one chunk, honoring the configured Chinese G2P frontend.

        Kokoro's zh voices were trained on misaki[zh] phonemes (tone-marked
        IPA). kokoro_onnx's default path phonemizes Chinese through espeak-ng
        ("cmn"), which drops tone/prosody info — the voices then read a phoneme
        distribution they never saw in training, audibly degrading quality.
        With zh_g2p="misaki" the chunk is converted by the official frontend
        and fed via is_phonemes=True; anything else keeps the espeak path.
        """
        if lang == "cmn" and self.zh_g2p == "misaki":
            phonemes = _misaki_zh_phonemes(chunk)
            if phonemes:
                return self._kokoro.create(
                    text=phonemes,
                    voice=voice,
                    speed=speed,
                    is_phonemes=True,
                    sentence_pause=self.sentence_pause,
                    clause_pause=self.clause_pause,
                )
            logger.warning("Kokoro: misaki G2P produced no phonemes; falling back to espeak")
        return self._kokoro.create(
            text=chunk,
            voice=voice,
            speed=speed,
            lang=lang,
            sentence_pause=self.sentence_pause,
            clause_pause=self.clause_pause,
        )

    def _phonemize(self, text: str, voice_id: str):
        """Phonemize text for given voice.

        In mock mode, returns mock tokens and lengths.
        In real mode, uses kokoro_onnx tokenizer.
        """
        import numpy as np

        KOKORO_VOICES.get(voice_id, {}).get("language", "en")

        if self.mock_mode or self._kokoro is None:
            # Mock mode: return dummy tokens
            tokens = np.array([[1, 2, 3, 4, 5]], dtype=np.int64)
            lengths = np.array([5], dtype=np.int64)
            return tokens, lengths

        # Real mode: use kokoro_onnx tokenizer
        # Note: kokoro_onnx.Kokoro doesn't expose _phonemize directly,
        # but we can use its tokenizer via the session
        try:
            # The kokoro_onnx tokenizer is internal; we'll return mock for now
            # In practice, the tokenizer is used inside create()
            tokens = np.array([[1] * len(text)], dtype=np.int64)
            lengths = np.array([len(text)], dtype=np.int64)
            return tokens, lengths
        except (AttributeError, RuntimeError):
            # Fallback
            tokens = np.array([[1, 2, 3, 4, 5]], dtype=np.int64)
            lengths = np.array([5], dtype=np.int64)
            return tokens, lengths

    def get_voices(self) -> List[VoiceInfo]:
        """Get available Kokoro voices (base presets + blend voices)."""
        voices = []
        all_voices = {**KOKORO_VOICES, **KOKORO_BLEND_VOICES}
        for voice_id, info in all_voices.items():
            voices.append(
                VoiceInfo(
                    voice_id=voice_id,
                    name=info["name"],
                    language=info["language"],
                    gender=info["gender"],
                    description=info["description"],
                    sample_rate=self.sample_rate,
                    supports_prosody=True,
                    supports_reference_audio=False,
                    engine=self.engine_name,
                )
            )
        return voices

    def estimate_duration(self, text: str, voice_id: str, **kwargs: Any) -> int:
        """Estimate duration based on text length and average speech rate."""
        lang = _kokoro_voice_lang(voice_id)
        chinese_chars = sum(1 for c in text if "\u4e00" <= c <= "\u9fff")
        english_chars = len(text) - chinese_chars

        if lang == "zh":
            est_sec = chinese_chars / 5.0 + english_chars / 10.0
        else:
            est_sec = chinese_chars / 5.0 + english_chars / 12.5

        speed = kwargs.get("prosody", {}).get("rate", 1.0) if "prosody" in kwargs else 1.0
        est_sec = est_sec / speed

        return max(500, int(est_sec * 1000))

    async def stream(
        self,
        payload: TTSTaskPayload,
    ):
        """Stream audio chunks for real-time playback.

        Kokoro generates full audio first, then yields in chunks.
        This is pseudo-streaming (not true incremental generation).
        """
        if not self._loaded:
            await self.initialize()

        if self.mock_mode:
            import numpy as np

            yield np.zeros(4800, dtype=np.int16).tobytes()  # ~100ms silence
            return

        else:  # pragma: no cover
            # ─── Real streaming path (requires kokoro_onnx model + weights) ───
            text = payload.text
            voice_anchor = payload.voice_anchor
            prosody = payload.prosody

            voice_id = voice_anchor.voice_id
            reference_audio = voice_anchor.reference_audio_path
            embedding = payload.metadata.get("embedding") if payload.metadata else None

            prosody_dict = None
            if prosody:
                prosody_dict = {
                    "rate": prosody.rate,
                    "pitch": prosody.pitch,
                    "volume": prosody.volume,
                    "emotion": prosody.emotion,
                }

            # Generate full audio first (Kokoro doesn't support incremental generation)
            import tempfile
            from pathlib import Path

            import numpy as np
            import soundfile as sf

            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
                tmp_path = Path(tmp.name)

            try:
                result = await self._synthesize_internal(
                    text=text,
                    voice_id=voice_id,
                    output_path=tmp_path,
                    prosody=prosody_dict,
                    reference_audio=reference_audio,
                    embedding=embedding,
                )

                # Read the generated audio and yield in chunks
                audio_data, sr = sf.read(result.audio_path)
                if audio_data.ndim > 1:
                    audio_data = audio_data.mean(axis=1)  # Convert to mono

                # ── H4: Duration rationality guard for streaming ──
                actual_ms = int(len(audio_data) / sr * 1000)
                estimated_ms = self.estimate_duration(text, voice_id, prosody=prosody_dict)
                ratio = actual_ms / max(estimated_ms, 1)
                if ratio > 3.0:
                    logger.warning(
                        f"H4 streaming guard: audio={actual_ms}ms, estimate={estimated_ms}ms, "
                        f"ratio={ratio:.1f}x. text_len={len(text)}, voice={voice_id}"
                    )

                # Convert to int16
                audio_int16 = (audio_data * 32767).astype(np.int16)

                # Yield in ~100ms chunks (2400 samples at 24kHz)
                chunk_size = int(sr * 0.1)  # 100ms chunks
                for i in range(0, len(audio_int16), chunk_size):
                    chunk = audio_int16[i : i + chunk_size]
                    yield chunk.tobytes()

            finally:
                tmp_path.unlink(missing_ok=True)


async def create_kokoro_backend(
    model_path: Optional[str] = None,
    voices_path: Optional[str] = None,
    device: str = "cpu",
    **kwargs: Any,
) -> KokoroBackend:
    """Factory function to create and initialize Kokoro backend."""
    backend = KokoroBackend(model_path=model_path, voices_path=voices_path, device=device, **kwargs)
    await backend.initialize()
    return backend


# Alias for compatibility with engine.py
create_kokoro_engine = create_kokoro_backend
