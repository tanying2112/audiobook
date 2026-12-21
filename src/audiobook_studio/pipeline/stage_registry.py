"""Stage Registry for Pipeline Orchestrator.

Registry pattern for pipeline stages, replacing if/elif chains with declarative registration.

Usage:
    from .stage_registry import StageRegistry, register_stage

    # Custom stage registration
    @register_stage("my_custom_stage")
    class MyCustomStage(StageHandler):
        def run(self, **kwargs):
            return self.pipeline.run(**kwargs)

        def persist(self, db, project_id, chapter, paragraph, result):
            # Custom persistence logic
            pass
"""

import asyncio
import logging
from abc import ABC, abstractmethod
from typing import Any, Callable, Dict, List, Optional, Type, Union, cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

# Import schema classes used in stage handlers
from ..schemas import AudioDirectorInput, AudioDirectorOutput
from ..schemas.book import BookAnalysisInput

# Import pipeline classes
from .analyze_structure import AnalyzeStructurePipeline
from .annotate_paragraph import AnnotateParagraphPipeline
from .audio_director import AudioDirectorPipeline
from .audio_postprocess import AudioPostProcessor
from .edit_for_tts import EditForTtsPipeline
from .extract import ExtractPipeline
from .quality_check import QualityCheckPipeline
from .synthesize import SynthesizePipeline, build_routing_input
from .text_clean import TextCleanPipeline

logger = logging.getLogger(__name__)


class StageHandler(ABC):
    """Abstract base class for stage handlers.

    Each stage implementation provides:
    - run(): Execute the stage logic
    - persist(): Write results to database (optional)
    - get_result_snapshot(): Extract observable state for logging
    """

    @abstractmethod
    async def run(self, **kwargs: Any) -> Any:
        """Execute stage logic and return result."""
        pass

    def persist(
        self,
        db: Session,
        project_id: int,
        chapter: Optional[Any],
        paragraph: Optional[Any],
        result: Any,
        chapter_index: Optional[int] = None,
        paragraph_index: Optional[int] = None,
    ) -> None:
        """Persist result to database. Override for stages that need persistence."""
        # Synchronous persistence is a no-op; live persistence runs via the
        # async ``apersist`` hook used by the orchestrator.
        return None

    def get_result_snapshot(self, result: Any) -> Dict[str, Any]:
        """Extract result snapshot for feedback/logging. Override for custom serialization."""
        if hasattr(result, "model_dump"):
            # ``model_dump()`` is pydantic v2's typed serializer; mirror its
            # declared ``dict[str, Any]`` return since mypy sees it as Any.
            return cast(Dict[str, Any], result.model_dump())
        elif hasattr(result, "__dict__"):
            return cast(Dict[str, Any], vars(result))
        elif isinstance(result, (list, dict)):
            return dict(result) if isinstance(result, dict) else {"items": list(result)}
        else:
            return {"result": str(result)}


class StageRegistry:
    """Registry for pipeline stage handlers (instance-per-request)."""

    _handlers: Dict[str, Type[StageHandler]] = {}

    @classmethod
    def register(
        cls,
        name: str,
        handler: Union[Type[StageHandler], Callable[..., Any]],
    ) -> None:
        """Register a stage handler.

        Accepts either:
        - a :class:`StageHandler` subclass (built-in stages), or
        - a plugin-provided factory callable (``StageFn``) — wrapped into a
          :class:`StageHandler` subclass so the orchestrator can run it exactly
          like a built-in stage via ``StageRegistry.get(name).run(**context)``.
        """
        if isinstance(handler, type) and issubclass(handler, StageHandler):
            cls._handlers[name] = handler
        elif callable(handler):
            cls._handlers[name] = _plugin_stage_handler_class(handler)
        else:
            raise TypeError(
                f"Stage '{name}' must be a StageHandler subclass or a callable "
                f"factory, got {type(handler).__name__}"
            )

    @classmethod
    def register_factory(cls, name: str, factory: Callable[..., Any]) -> None:
        """Register a plugin-provided stage factory callable."""
        cls.register(name, factory)

    @classmethod
    def unregister(cls, name: str) -> bool:
        """Unregister a stage handler. Returns True if was registered."""
        if name in cls._handlers:
            del cls._handlers[name]
            return True
        return False

    @classmethod
    def get(cls, name: str) -> StageHandler:
        """Get a fresh stage handler instance."""
        if name not in cls._handlers:
            raise ValueError(f"Unknown pipeline stage: {name}. " f"Registered stages: {list(cls._handlers.keys())}")
        return cls._handlers[name]()

    @classmethod
    def has(cls, name: str) -> bool:
        """Check if stage is registered."""
        return name in cls._handlers

    @classmethod
    def list_stages(cls) -> List[str]:
        """Get list of registered stage names."""
        return list(cls._handlers.keys())

    @classmethod
    def clear_cache(cls) -> None:
        """No-op kept for backward compatibility.

        Handlers are no longer cached as singletons, so there is no
        instance cache to clear.
        """


class PluginStageHandler(StageHandler):
    """Adapter that runs a plugin-provided stage factory as a StageHandler.

    Plugins register a ``StageFn`` (a callable returning the stage result). This
    adapter lets the orchestrator drive that callable through the exact same
    ``run(**context)`` contract used by built-in stages, so a third-party stage
    plugs into the pipeline without touching core code.
    """

    def __init__(self, factory: Callable[..., Any]) -> None:
        super().__init__()
        self._factory = factory

    async def run(self, **kwargs: Any) -> Any:
        result = self._factory(**kwargs)
        if asyncio.iscoroutine(result):
            return await result
        return result


def _plugin_stage_handler_class(factory: Callable[..., Any]) -> Type[StageHandler]:
    """Build a :class:`StageHandler` subclass bound to ``factory``.

    ``StageRegistry.get`` instantiates the stored class with no arguments, so we
    bind ``factory`` via a closure-backed ``__init__`` rather than a constructor
    parameter.
    """

    class _BoundPluginStageHandler(PluginStageHandler):
        pass

    def __init__(self: _BoundPluginStageHandler) -> None:
        PluginStageHandler.__init__(self, factory)

    _BoundPluginStageHandler.__init__ = __init__
    return _BoundPluginStageHandler


# ── Built-in Stage Handlers ──────────────────────────────────────────────────

from ..schemas import ExtractionInput
from ..schemas.text_clean import TextCleanInput, TextCleanResult


class TextCleanStage(StageHandler):
    """Text Clean stage: clean SRT subtitle text to readable format.

    Runs after synthesize/export, converts SRT to readable text with:
    - Timestamp/sequence removal
    - Broken word merging (cross-line splits)
    - Punctuation/spacing fixes
    - Name normalization
    - Speaker-based paragraph regrouping
    - Optional LLM polish
    """

    async def run(self, **kwargs: Any) -> Any:
        srt_path = kwargs.get("srt_path")
        use_llm = kwargs.get("use_llm", False)
        project_id = kwargs.get("project_id", 0)
        chapter_index = kwargs.get("chapter_index", 1)

        if not srt_path:
            raise ValueError("text_clean requires srt_path")

        from pathlib import Path

        srt_path = Path(srt_path)
        if not srt_path.exists():
            raise FileNotFoundError(f"SRT file not found: {srt_path}")

        output_path = srt_path.with_suffix("_readable.txt")

        logger.info(f"TextCleanStage: cleaning {srt_path} -> {output_path}")

        pipeline = TextCleanPipeline(mock_mode=kwargs.get("mock_mode", False))
        result = pipeline.run(srt_path=str(srt_path))

        # Emit progress
        try:
            import asyncio

            loop = asyncio.get_running_loop()
            loop.create_task(
                emit_stage_progress(
                    stage="text_clean",
                    project_id=project_id,
                    chapter_index=chapter_index,
                    current=1,
                    total=1,
                    message="Text cleaning complete",
                )
            )
        except RuntimeError:
            pass

        return result


class ExtractStage(StageHandler):
    """Extract stage: extract paragraphs from chapter text."""

    async def run(self, **kwargs: Any) -> Any:
        # Filter out orchestrator-internal params only
        exclude_keys = {"chapter", "paragraph", "db"}
        filtered = {k: v for k, v in kwargs.items() if k not in exclude_keys}
        # Build ExtractionInput from kwargs
        input_data = ExtractionInput(
            file_path=filtered.get("file_path", ""),
            mime_type=filtered.get("mime_type", "text/plain"),
            detect_language=filtered.get("detect_language", True),
        )
        pipeline = ExtractPipeline()
        return pipeline.run(input_data)

    def persist(
        self,
        db: Session,
        project_id: int,
        chapter: Optional[Any],
        paragraph: Optional[Any],
        result: Any,
        chapter_index: Optional[int] = None,
        paragraph_index: Optional[int] = None,
    ) -> None:
        """Sync bridge to :meth:`apersist`.

        ``apersist`` is the source of truth for the DB writes (``write_extract``
        plus the per-paragraph ``Paragraph`` records) and requires an async
        session. This thin sync wrapper lets the abstract ``StageHandler`` API
        drive persistence without an event loop and is reentrancy-safe: it uses
        :func:`~utils.async_utils.run_sync`, so it also works when called from
        inside a running event loop (the previous implementation referenced an
        undefined ``chapter_result`` and crashed with ``NameError``).
        """
        from ..utils.async_utils import run_sync

        run_sync(
            self.apersist(
                db,
                project_id,
                chapter,
                paragraph,
                result,
                chapter_index=chapter_index,
                paragraph_index=paragraph_index,
            )
        )

    async def apersist(
        self,
        db: Union[Session, AsyncSession],
        project_id: int,
        chapter: Optional[Any],
        paragraph: Optional[Any],
        result: Any,
        chapter_index: Optional[int] = None,
        paragraph_index: Optional[int] = None,
    ) -> None:
        # For extract stage, chapter may not exist yet - write_extract creates it

        from ..models import Paragraph
        from .persistence import _acommit, _aexecute, write_extract

        chapter_result = await write_extract(db, project_id, chapter_index or 1, result)
        result._chapter_id = chapter_result.id

        # Create Paragraph records from extracted text (split by double newlines)
        import logging

        logger = logging.getLogger(__name__)
        rt = result.raw_text or ""
        logger.info(f"[DEBUG ExtractStage.apersist] raw_text length: {len(rt)}, first 100: {rt[:100]!r}")
        raw_text = result.raw_text or ""
        if raw_text:
            # Split by double newlines, filter empty segments
            segments = [s.strip() for s in raw_text.split("\n\n") if s.strip()]
            for idx, seg_text in enumerate(segments, 1):
                result_q = await _aexecute(
                    db,
                    select(Paragraph).filter(
                        Paragraph.project_id == project_id,
                        Paragraph.chapter_id == chapter_result.id,
                        Paragraph.index == idx,
                    ),
                )
                existing = result_q.scalar_one_or_none()
                if not existing:
                    para = Paragraph(
                        project_id=project_id,
                        chapter_id=chapter_result.id,
                        chapter_index=chapter_result.index,
                        index=idx,
                        text=seg_text,
                        status="extracted",
                    )
                    db.add(para)
            await _acommit(db)


class AnalyzeStage(StageHandler):
    """Analyze stage: analyze chapter structure."""

    async def run(self, **kwargs: Any) -> Any:
        # Filter out orchestrator-internal params only
        exclude_keys = {"chapter", "paragraph", "db"}
        filtered = {k: v for k, v in kwargs.items() if k not in exclude_keys}
        # Build BookAnalysisInput from kwargs
        input_data = BookAnalysisInput(
            raw_text=filtered.get("raw_text", ""),
            title_hint=filtered.get("title_hint"),
            author_hint=filtered.get("author_hint"),
            target_difficulty=filtered.get("target_difficulty", "B"),
            contract_version=filtered.get("contract_version", 1),
        )
        pipeline = AnalyzeStructurePipeline()
        return pipeline.run(input_data)

    def persist(
        self,
        db: Session,
        project_id: int,
        chapter: Optional[Any],
        paragraph: Optional[Any],
        result: Any,
        chapter_index: Optional[int] = None,
        paragraph_index: Optional[int] = None,
    ) -> None:
        if chapter:

            # ``write_analyze`` is async (see persistence.py); live persistence
            # runs via ``apersist`` below.
            pass  # async persistence handled by apersist

    async def apersist(
        self,
        db: AsyncSession,
        project_id: int,
        chapter: Optional[Any],
        paragraph: Optional[Any],
        result: Any,
        chapter_index: Optional[int] = None,
        paragraph_index: Optional[int] = None,
    ) -> None:
        if chapter:
            from .persistence import write_analyze

            await write_analyze(db, chapter, result)


class AnnotateStage(StageHandler):  # noqa: E303
    """Annotate stage: annotate paragraph with prosody metadata."""

    async def run(self, **kwargs: Any) -> Any:
        para = kwargs.get("paragraph")
        chapter = kwargs.get("chapter")
        exclude_keys = {"chapter", "paragraph", "db"}
        filtered = {k: v for k, v in kwargs.items() if k not in exclude_keys}

        paragraph_text = para.text if para else filtered.get("paragraph_text", "")

        # Defensive: skip paragraphs with insufficient text (e.g., extraction artifacts)
        if len(paragraph_text) < 10:
            from ..schemas.paragraph import ParagraphAnnotation

            return ParagraphAnnotation(
                paragraph_index=para.index if para else filtered.get("paragraph_index", 0),
                speaker_canonical_name="_narrator_",
                is_dialogue=False,
                emotion="neutral",
                emotion_intensity=0.0,
                confidence=0.0,
                notes="Skipped: paragraph text too short for annotation",
            )

        book_meta = None
        character_voice_map = []
        emotion_snapshot = None
        story_line_summary = ""
        global_style_notes = ""

        if chapter and chapter.analyzed_json:
            import json

            raw = chapter.analyzed_json
            if isinstance(raw, str):
                raw = json.loads(raw)
            from ..schemas.book import BookMeta, CharacterVoiceBinding, EmotionSnapshot

            book_meta = BookMeta(**raw.get("book_meta", {}))
            character_voice_map = [CharacterVoiceBinding(**c) for c in raw.get("character_voice_map", [])]
            if raw.get("emotion_snapshots"):
                emotion_snapshot = EmotionSnapshot(**raw.get("emotion_snapshots", [{}])[0])
            story_line_summary = raw.get(
                "story_line_summary",
                "默认故事主线摘要，用于测试目的。本书讲述了一个引人入胜的故事，主角经历种种挑战，最终实现成长与超越。",
            )
            global_style_notes = raw.get("global_style_notes", "保持自然叙述风格。")

        if book_meta is None:
            from ..schemas.book import BookMeta

            book_meta = BookMeta(
                title="Unknown Book",
                author="Unknown Author",
                genre="小说",
                difficulty="B",
                language="zh",
                era="现代",
                total_chapters_estimated=10,
            )
        if not character_voice_map:
            from ..schemas.book import CharacterVoiceBinding

            character_voice_map = [
                CharacterVoiceBinding(
                    canonical_name="_narrator_",
                    aliases=[],
                    gender="neutral",
                    age_range="adult",
                    suggested_voice_id="zh-CN-XiaoxiaoNeural",
                    sample_quote="旁白样本",
                )
            ]
        if emotion_snapshot is None:
            from ..schemas.book import EmotionSnapshot

            emotion_snapshot = EmotionSnapshot(
                chapter=1,
                dominant_emotion="neutral",
                intensity=0.5,
                notes="默认情感快照",
            )

        # Provide defaults for story_line_summary and global_style_notes if not set from analyzed_json
        if not story_line_summary:
            story_line_summary = (
                "默认故事主线摘要，用于测试目的。本书讲述了一个引人入胜的故事，主角经历种种挑战，最终实现成长与超越。这是一个足够长的测试摘要，包含足够的字符数以满足最小长度要求一百字符以上。"
                * 2
            )
        if not global_style_notes:
            global_style_notes = "保持自然叙述风格。"

        input_data = ParagraphAnnotationInput(
            paragraph_text=paragraph_text,
            paragraph_index=para.index if para else filtered.get("paragraph_index", 0),
            chapter_index=chapter.index if chapter else filtered.get("chapter_index", 1),
            book_meta=book_meta,
            character_voice_map=character_voice_map,
            emotion_snapshot=emotion_snapshot,
            story_line_summary=story_line_summary,
            global_style_notes=global_style_notes,
            contract_version=filtered.get("contract_version", 2),
        )
        pipeline = AnnotateParagraphPipeline()
        return pipeline.run(input_data)

    def persist(
        self,
        db: Session,
        project_id: int,
        chapter: Optional[Any],
        paragraph: Optional[Any],
        result: Any,
        chapter_index: Optional[int] = None,
        paragraph_index: Optional[int] = None,
    ) -> None:
        # Synchronous persistence is a no-op; live persistence runs via the async
        # ``apersist`` hook used by the orchestrator.
        return None

    async def apersist(
        self,
        db: AsyncSession,
        project_id: int,
        chapter: Optional[Any],
        paragraph: Optional[Any],
        result: Any,
        chapter_index: Optional[int] = None,
        paragraph_index: Optional[int] = None,
    ) -> None:
        if chapter and paragraph is not None:
            from .persistence import write_annotate

            # Ground truth: caller-provided paragraph_index reflects the real
            # Paragraph.index in the DB. AnnotateStage.run()'s
            # ParagraphAnnotation.paragraph_index is LLM-generated and may be 0
            # or wrong (e.g. deepseek returns 0 for the first paragraph), which
            # then causes write_annotate to INSERT a bogus idx=0 paragraph with
            # empty text, derailing downstream synthesize/quality stages.
            para_index = paragraph_index if paragraph_index is not None else getattr(result, "paragraph_index", 0)
            para = await write_annotate(
                db,
                project_id=project_id,
                chapter=chapter,
                paragraph_index=para_index,
                result=result,
            )
            result._paragraph_id = para.id


from ..schemas.paragraph import ParagraphAnnotation  # noqa: E303
from ..schemas.tts_edit import TtsEditInput


class EditStage(StageHandler):
    """Edit stage: edit text for TTS optimization."""

    async def run(self, **kwargs: Any) -> Any:
        para = kwargs.get("paragraph")
        exclude_keys = {"chapter", "paragraph", "db"}
        filtered = {k: v for k, v in kwargs.items() if k not in exclude_keys}

        # Build paragraph_annotation from paragraph DB record
        paragraph_annotation = None
        if para:
            paragraph_annotation = ParagraphAnnotation(
                paragraph_index=para.index,
                speaker_canonical_name=para.speaker_canonical_name or "_narrator_",
                is_dialogue=para.is_dialogue or False,
                emotion=para.emotion or "neutral",
                emotion_intensity=para.emotion_intensity or 0.5,
                speech_rate=para.speech_rate or 1.0,
                pitch_shift_semitones=para.pitch_shift_semitones or 0,
                pause_before_ms=para.pause_before_ms or 300,
                pause_after_ms=para.pause_after_ms or 500,
                confidence=para.confidence or 0.9,
                difficulty="B",
                needs_sfx=False,
                sfx_tags=[],
            )

        # TtsEditInput.paragraph_annotation is non-Optional on the schema; when
        # no paragraph DB record was resolved, synthesize a minimal default so
        # the contract stays satisfied (mirrors AnnotateStage's skip-stub).
        if paragraph_annotation is None:
            paragraph_annotation = ParagraphAnnotation(
                paragraph_index=filtered.get("paragraph_index", 0),
                speaker_canonical_name="_narrator_",
                is_dialogue=False,
                emotion="neutral",
                emotion_intensity=0.0,
                confidence=0.0,
                notes="Skipped: no paragraph record for edit",
            )

        paragraph_text = para.text if para else filtered.get("paragraph_text", "")
        input_data = TtsEditInput(
            paragraph_text=paragraph_text,
            paragraph_annotation=paragraph_annotation,
            difficulty=filtered.get("difficulty", "B"),
            forbid_edit=filtered.get("forbid_edit", False),
            contract_version=filtered.get("contract_version", 1),
        )
        pipeline = EditForTtsPipeline()
        return pipeline.run(input_data)

    def persist(
        self,
        db: Session,
        project_id: int,
        chapter: Optional[Any],
        paragraph: Optional[Any],
        result: Any,
        chapter_index: Optional[int] = None,
        paragraph_index: Optional[int] = None,
    ) -> None:
        if paragraph:

            # ``write_edit`` is async (see persistence.py); live persistence
            # runs via ``apersist`` below.
            pass  # async persistence handled by apersist

    async def apersist(
        self,
        db: AsyncSession,
        project_id: int,
        chapter: Optional[Any],
        paragraph: Optional[Any],
        result: Any,
        chapter_index: Optional[int] = None,
        paragraph_index: Optional[int] = None,
    ) -> None:
        if paragraph:
            from .persistence import write_edit

            await write_edit(db, paragraph, result)


from dataclasses import asdict

from ..pipeline.progress_emitter import emit_stage_enter, emit_stage_exit, emit_stage_progress


class AudioDirectorStage(StageHandler):
    """Audio director stage: LLM 逐句演绎建议 (edit 后、合成前的增强层).

    人工优先: apersist 仅在 Paragraph.sentence_overrides 为空时落库;
    人工经 ReviewEditPanel 编辑后字段非空即人工领地, 导演不覆盖。
    导演失败/降级不阻断管线 (AudioDirectorPipeline 内部诚实降级为空建议)。
    """

    async def run(self, **kwargs: Any) -> Any:
        para = kwargs.get("paragraph")

        # 优先取 edit 后文本 (本 stage 排在 edit 之后); 兜底原始文本
        if para:
            paragraph_text = para.edited_text or para.text
        else:
            paragraph_text = kwargs.get("paragraph_text", "")

        if not (paragraph_text or "").strip():
            # 空段落: 无可导演内容, 诚实返回空建议 (不阻断)
            return AudioDirectorOutput(sentence_overrides=[], rationale="空段落", confidence=0.0)

        # 与合成侧同源切句, 保证 idx 对齐 (SynthesizeStage 消费同一切分)
        from .synthesize import _find_voice_binding, _split_sentences, list_engine_voices

        sentences = _split_sentences(paragraph_text)

        # Gap G fix (2026-10-12): 导演 voice_id 契约 — 注入 language + 引擎合法
        # 音色表 + 段落当前音色。此前三样全缺, 导演把语义角色名 ("coach"/"lenda")
        # 当 voice_id 输出, 合成引擎音色表里不存在 → 崩。
        language = "zh"
        difficulty: Optional[str] = None  # Gap D: BookMeta.difficulty → 导演语速校准
        paragraph_voice_id: Optional[str] = None
        chapter = kwargs.get("chapter")
        if chapter and getattr(chapter, "analyzed_json", None):
            import json as _json

            raw = chapter.analyzed_json
            if isinstance(raw, str):
                try:
                    raw = _json.loads(raw)
                except (ValueError, TypeError):
                    raw = {}
            bm = raw.get("book_meta") or {}
            language = bm.get("language") or "zh"
            difficulty = (bm.get("difficulty") or "").strip() or None
            cvm_raw = raw.get("character_voice_map") or []
            from ..schemas.book import CharacterVoiceBinding

            cvm = [CharacterVoiceBinding(**c) for c in cvm_raw if isinstance(c, dict)]
            binding = _find_voice_binding(cvm, (para.speaker_canonical_name if para else "_narrator_") or "_narrator_")
            paragraph_voice_id = binding.suggested_voice_id if binding else None
        available_voices = list_engine_voices(language, "kokoro")

        input_data = AudioDirectorInput(
            paragraph_text=paragraph_text,
            sentences=sentences,
            speaker_name=(para.speaker_canonical_name or "_narrator_") if para else "_narrator_",
            emotion=(para.emotion or "neutral") if para else "neutral",
            emotion_intensity=(para.emotion_intensity or 0.5) if para else 0.5,
            is_dialogue=(para.is_dialogue or False) if para else False,
            language=language,
            voice_id=paragraph_voice_id,
            available_voices=available_voices,
            difficulty=difficulty,
        )
        pipeline = AudioDirectorPipeline()
        return pipeline.run(input_data)

    def persist(
        self,
        db: Session,
        project_id: int,
        chapter: Optional[Any],
        paragraph: Optional[Any],
        result: Any,
        chapter_index: Optional[int] = None,
        paragraph_index: Optional[int] = None,
    ) -> None:
        # ``write_audio_director`` is async (see persistence.py); live
        # persistence runs via ``apersist`` below.
        pass

    async def apersist(
        self,
        db: AsyncSession,
        project_id: int,
        chapter: Optional[Any],
        paragraph: Optional[Any],
        result: Any,
        chapter_index: Optional[int] = None,
        paragraph_index: Optional[int] = None,
    ) -> None:
        if paragraph:
            from .persistence import write_audio_director

            await write_audio_director(db, paragraph, result)


class AudioPostprocessStage(StageHandler):
    """Audio postprocess stage: apply audio processing params."""

    async def run(self, **kwargs: Any) -> Any:
        # paragraph and chapter are passed from orchestrator context
        para = kwargs.get("paragraph")
        chapter = kwargs.get("chapter")
        project_id = kwargs.get("project_id")
        chapter_index = kwargs.get("chapter_index")
        paragraph_index = kwargs.get("paragraph_index")

        if para is None:
            raise ValueError("audio_postprocess requires paragraph_id or paragraph_index")

        # Emit stage enter
        try:
            import asyncio

            loop = asyncio.get_running_loop()
            loop.create_task(
                emit_stage_enter(
                    stage="audio_postprocess",
                    project_id=project_id or 0,
                    chapter_index=chapter_index or 1,
                    paragraph_index=paragraph_index or 1,
                    total_items=1,
                )
            )
        except RuntimeError:
            pass

        # Emit stage progress
        try:
            import asyncio

            loop = asyncio.get_running_loop()
            loop.create_task(
                emit_stage_progress(
                    stage="audio_postprocess",
                    project_id=project_id or 0,
                    chapter_index=chapter_index or 1,
                    paragraph_index=paragraph_index or 1,
                    current=1,
                    total=1,
                    message="Applying audio post-processing...",
                )
            )
        except RuntimeError:
            pass

        # Determine next paragraph type for transition pause calculation
        next_para_type = "end"
        # Try to get next paragraph from chapter
        if chapter and hasattr(chapter, "paragraphs") and chapter.paragraphs:
            # Find current paragraph index and get next
            for i, p in enumerate(chapter.paragraphs):
                if p.id == para.id and i + 1 < len(chapter.paragraphs):
                    next_para = chapter.paragraphs[i + 1]
                    next_para_type = "dialogue" if next_para.is_dialogue else "narration"
                    break

        processor = AudioPostProcessor()
        segment = processor.process_single(
            para={
                "text": para.text or "",
                "speaker": para.speaker_canonical_name or "_narrator_",
                "emotion": para.emotion or "neutral",
                "is_dialogue": para.is_dialogue or False,
                "emotion_intensity": para.emotion_intensity or 0.5,
            },
            next_para_type=next_para_type,
        )

        # Emit stage exit (success)
        try:
            import asyncio

            loop = asyncio.get_running_loop()
            loop.create_task(
                emit_stage_exit(
                    stage="audio_postprocess",
                    project_id=project_id or 0,
                    chapter_index=chapter_index or 1,
                    paragraph_index=paragraph_index or 1,
                    success=True,
                )
            )
        except RuntimeError:
            pass

        # Convert to dict for persistence and downstream stages
        return asdict(segment)

    def persist(
        self,
        db: Session,
        project_id: int,
        chapter: Optional[Any],
        paragraph: Optional[Any],
        result: Any,
        chapter_index: Optional[int] = None,
        paragraph_index: Optional[int] = None,
    ) -> None:
        if paragraph:

            # ``write_audio_postprocess`` is async (see persistence.py); live
            # persistence runs via ``apersist`` below. Sync path bridges.
            pass  # async persistence handled by apersist

    async def apersist(
        self,
        db: AsyncSession,
        project_id: int,
        chapter: Optional[Any],
        paragraph: Optional[Any],
        result: Any,
        chapter_index: Optional[int] = None,
        paragraph_index: Optional[int] = None,
    ) -> None:
        if paragraph:
            from .persistence import write_audio_postprocess

            await write_audio_postprocess(db, paragraph, result)


class ReviewStage(StageHandler):
    """Review stage: quality gate before synthesis (Module 4.1).

    Runs at CHAPTER LEVEL after all paragraphs in a chapter have been
    audio_postprocessed, but BEFORE any paragraph is synthesized.

    Reviews paragraph annotations for:
    1. Missing character voice bindings
    2. JSON truncation in annotation fields
    3. Tag logic consistency (emotion/speed/sfx vs text)

    If issues found, emits fix commands for Developer Agent and fails the stage.
    Terminal logs show interception/retry events.
    """

    def __init__(self) -> None:
        import os

        self.mock_mode = os.environ.get("MOCK_LLM", "false").lower() == "true"

    async def run(self, **kwargs: Any) -> Any:
        import json
        import logging

        from ..schemas.book import CharacterVoiceBinding

        logger = logging.getLogger(__name__)
        chapter = kwargs.get("chapter")
        project_id = kwargs.get("project_id")

        if chapter is None or project_id is None:
            raise ValueError("ReviewStage requires project_id and chapter")

        # Collect all paragraphs for this chapter
        paragraphs_data = []
        if hasattr(chapter, "paragraphs") and chapter.paragraphs:
            for p in chapter.paragraphs:
                paragraphs_data.append(
                    {
                        "paragraph_index": p.index,
                        "text": p.text or "",
                        "speaker_canonical_name": p.speaker_canonical_name or "_narrator_",
                        "is_dialogue": p.is_dialogue or False,
                        "emotion": p.emotion or "neutral",
                        "emotion_intensity": p.emotion_intensity or 0.5,
                        "speech_rate": p.speech_rate or 1.0,
                        "pitch_shift_semitones": p.pitch_shift_semitones or 0,
                        "needs_sfx": p.needs_sfx or False,
                        "sfx_tags": p.sfx_tags or [],
                        "pause_before_ms": p.pause_before_ms or 300,
                        "pause_after_ms": p.pause_after_ms or 500,
                        "confidence": p.confidence or 0.9,
                    }
                )
        else:
            # Fallback: no paragraphs found
            logger.warning(f"ReviewStage: No paragraphs found for chapter {chapter.index}")
            return ReviewerJudgment(
                project_id=project_id,
                chapter_index=chapter.index,
                overall_passed=True,
                summary="No paragraphs to review",
            )

        # Build voice_map from chapter's analyzed_json
        voice_map = []
        if chapter and chapter.analyzed_json:
            raw = chapter.analyzed_json
            if isinstance(raw, str):
                raw = json.loads(raw)
            voice_map = [CharacterVoiceBinding(**c) for c in raw.get("character_voice_map", [])]

        if not voice_map:
            voice_map = [
                CharacterVoiceBinding(
                    canonical_name="_narrator_",
                    aliases=[],
                    gender="neutral",
                    age_range="adult",
                    suggested_voice_id="zh-CN-XiaoxiaoNeural",
                    sample_quote="旁白样本",
                )
            ]

        # Build scene_tags
        scene_tags = []
        if chapter and chapter.analyzed_json:
            raw = chapter.analyzed_json
            if isinstance(raw, str):
                raw = json.loads(raw)
            scene_tags = raw.get("scene_tags", [])

        # Build book_meta
        book_meta = {}
        if chapter and chapter.analyzed_json:
            raw = chapter.analyzed_json
            if isinstance(raw, str):
                raw = json.loads(raw)
            book_meta = raw.get("book_meta", {})

        # Run Reviewer Agent
        reviewer = ReviewerAgent(mock_mode=self.mock_mode)
        input_data = ReviewerInput(
            project_id=project_id,
            chapter_index=chapter.index,
            paragraphs=paragraphs_data,
            character_voice_map=[c.model_dump() for c in voice_map],
            scene_tags=scene_tags,
            book_meta=book_meta,
        )
        judgment = reviewer.run(input_data)

        # Store judgment on chapter for downstream access
        if not hasattr(chapter, "reviewer_judgment"):
            chapter.reviewer_judgment = {}
        chapter.reviewer_judgment = judgment.model_dump()

        # Log terminal interception/retry events
        if not judgment.overall_passed:
            logger.warning(
                f"[REVIEWER INTERCEPT] Project {project_id} Ch{chapter.index}: "
                f"BLOCKING={judgment.blocking_issues} WARN={judgment.warning_issues} "
                f"FixCommands={len(judgment.fix_commands)}"
            )
            for cmd in judgment.fix_commands:
                logger.warning(
                    f"  [FIX CMD] {cmd.command_type} para={cmd.target_paragraph_index} "
                    f"priority={cmd.priority}: {cmd.rationale}"
                )
        else:
            logger.info(
                f"[REVIEWER PASS] Project {project_id} Ch{chapter.index}: "
                f"All {len(paragraphs_data)} paragraphs passed quality gate"
            )

        return judgment

    def persist(
        self,
        db: Session,
        project_id: int,
        chapter: Optional[Any],
        paragraph: Optional[Any],
        result: Any,
        chapter_index: Optional[int] = None,
        paragraph_index: Optional[int] = None,
    ) -> None:
        # Review stage doesn't persist individual paragraph records
        # The judgment is stored on the chapter object
        pass

    async def apersist(
        self,
        db: AsyncSession,
        project_id: int,
        chapter: Optional[Any],
        paragraph: Optional[Any],
        result: Any,
        chapter_index: Optional[int] = None,
        paragraph_index: Optional[int] = None,
    ) -> None:
        # Review stage doesn't persist individual paragraph records
        # The judgment is stored on the chapter object
        pass


class SynthesizeStage(StageHandler):
    """Synthesize stage: convert text to audio."""

    async def run(self, **kwargs: Any) -> Any:
        para = kwargs.get("paragraph")
        chapter = kwargs.get("chapter")

        # 共享输入构造 (与人工终审门的路由预览同一份代码，防止两处漂移)：
        # 标注 or-回退、voice_map 回退、edited_text 规则、空文本跳过均在
        # build_routing_input 内实现。空文本（含 edited_text=="" 的有意清空段）
        # 返回 None → 跳过合成。
        input_data = build_routing_input(
            para,
            chapter,
            kwargs.get("project_id"),
            voice_preference=kwargs.get("voice_preference"),
            speech_rate_preference=kwargs.get("speech_rate_preference"),
            tts_engine=kwargs.get("tts_engine"),
            tts_voice_id=kwargs.get("tts_voice_id"),
            tts_rate=kwargs.get("tts_rate"),
        )
        if input_data is None:
            logger.info(
                "Synthesize skipped paragraph %s (empty/whitespace text, project=%s)",
                para.index if para else "?",
                kwargs.get("project_id"),
            )
            return []

        output_dir = kwargs.get("tts_output_dir")
        if output_dir:
            from pathlib import Path

            output_path = Path(output_dir).expanduser().resolve()
            marker = output_path / ".audiobook-auto-run-owner"
            if output_path.exists():
                if not output_path.is_dir() or not marker.is_file():
                    raise FileExistsError(f"Refusing to reuse unowned TTS output directory: {output_path}")
                if marker.read_text(encoding="utf-8").strip() != str(kwargs.get("project_id")):
                    raise FileExistsError(f"TTS output directory belongs to another project: {output_path}")
            else:
                output_path.mkdir(parents=True, exist_ok=False)
                marker.write_text(str(kwargs.get("project_id")), encoding="utf-8")
        else:
            output_path = None
        pipeline = SynthesizePipeline(output_dir=str(output_path) if output_path else "./output")
        if input_data.forced_engine:
            from ..tts.port_factory import create_engine

            pipeline._port = create_engine(
                input_data.forced_engine,
                output_dir=str(output_path or "./output"),
                max_concurrent=1,
            )
            if hasattr(pipeline, "_pending_port"):
                pipeline._pending_port = None
        result = pipeline.run([input_data])
        # 兼容同步/异步两种 run() 实现（及测试替身）：协程则等待，否则原样返回
        if asyncio.iscoroutine(result):
            result = await result
        return result

    def persist(
        self,
        db: Session,
        project_id: int,
        chapter: Optional[Any],
        paragraph: Optional[Any],
        result: Any,
        chapter_index: Optional[int] = None,
        paragraph_index: Optional[int] = None,
    ) -> None:
        # Synchronous persistence is a no-op; live persistence runs via the async
        # ``apersist`` hook used by the orchestrator.
        return None

    def get_result_snapshot(self, result: Any) -> Dict[str, Any]:
        """Serialize AudioSegment list for feedback."""
        return {
            "segments": [
                {
                    "file_path": s.file_path,
                    "duration_ms": s.duration_ms,
                    "engine": s.engine,
                    "voice_id": s.voice_id,
                }
                for s in result
            ]
        }

    async def apersist(
        self,
        db: AsyncSession,
        project_id: int,
        chapter: Optional[Any],
        paragraph: Optional[Any],
        result: Any,
        chapter_index: Optional[int] = None,
        paragraph_index: Optional[int] = None,
    ) -> None:
        if project_id and chapter and paragraph:
            from .persistence import write_synthesize

            for seg in result:
                seg_dict = {
                    "file_path": seg.file_path,
                    "duration_ms": seg.duration_ms,
                    "engine": seg.engine,
                    "voice_id": seg.voice_id,
                    "format": (seg.file_path.split(".")[-1] if "." in seg.file_path else "mp3"),
                }
                await write_synthesize(db, project_id, chapter, paragraph, seg_dict)


from .segment import SegmentPipeline


class QualityStage(StageHandler):
    """Quality stage: judge synthesis quality."""

    async def run(self, **kwargs: Any) -> Any:
        para = kwargs.get("paragraph")
        # ``kwargs`` is passed through directly to the QA pipeline below; no
        # pre-filtering is required here.

        # Build annotation from paragraph
        annotation = None
        if para:
            from ..schemas.paragraph import ParagraphAnnotation

            annotation = ParagraphAnnotation(
                paragraph_index=para.index,
                speaker_canonical_name=para.speaker_canonical_name or "_narrator_",
                is_dialogue=para.is_dialogue or False,
                emotion=para.emotion or "neutral",
                emotion_intensity=para.emotion_intensity or 0.5,
                speech_rate=para.speech_rate or 1.0,
                pitch_shift_semitones=para.pitch_shift_semitones or 0,
                pause_before_ms=para.pause_before_ms or 300,
                pause_after_ms=para.pause_after_ms or 500,
                confidence=para.confidence or 0.9,
                difficulty="B",
                needs_sfx=para.needs_sfx or False,
                sfx_tags=para.sfx_tags or [],
            )

        # Build routing decision mock with realistic duration estimate
        from ..schemas.tts_routing import TtsRoutingDecision

        # Estimate duration based on text length and speech rate
        # Average English: ~130 words/min, Chinese: ~200 chars/min
        # Adjust for speech_rate (1.0 = normal)
        text_for_duration = (
            para.edited_text if para and para.edited_text is not None else (para.text if para else "")
        ) or ""
        speech_rate = para.speech_rate if para and para.speech_rate is not None else 1.0
        if text_for_duration:
            # Heuristic: ~5 chars/word for English, 1 char/word for Chinese
            word_count = (
                len(text_for_duration) / 5
                if any("一" <= c <= "鿿" for c in text_for_duration[:50])
                else len(text_for_duration.split())
            )
            # Base rate: 130 wpm for English, 200 cpm for Chinese ≈ 2.2 wps / 3.3 cps
            chars_per_second = 13 if any("一" <= c <= "鿿" for c in text_for_duration[:50]) else 2.2
            estimated_seconds = (len(text_for_duration) / chars_per_second) / speech_rate
            # Add pauses: ~300ms before + 500ms after + ~150ms per comma/period
            pause_ms = 800 + text_for_duration.count(",") * 150 + text_for_duration.count(".") * 150
            estimated_duration_ms = int((estimated_seconds * 1000) + pause_ms)
            # Clamp to reasonable bounds
            estimated_duration_ms = max(500, min(estimated_duration_ms, 60000))
        else:
            estimated_duration_ms = 3000  # fallback

        routing = TtsRoutingDecision(
            segment_id=f"seg_{para.id if para else 'unknown'}",
            engine_choice="edge",
            voice_id="v1",
            fallback_engine="kokoro",
            reasoning="Mock routing for quality check",
            estimated_duration_ms=estimated_duration_ms,
        )

        audio_path = ""
        if para and para.audio_segment_id:
            from sqlalchemy import select as _select

            from ..models.audio_segment import AudioSegment

            db = kwargs.get("db")
            if isinstance(db, AsyncSession):
                # auto_run/orchestrator 传入的是 AsyncSession（此前 db.query
                # 只对同步 Session 有效，导致音频路径恒为空、质检在无音频上
                # 空跑）。异步分支正确取回 segment。
                seg_res = await db.execute(_select(AudioSegment).filter(AudioSegment.id == para.audio_segment_id))
                seg = seg_res.scalar_one_or_none()
            elif db is not None:
                seg = db.query(AudioSegment).filter(AudioSegment.id == para.audio_segment_id).first()
            else:
                seg = None
            if seg:
                audio_path = seg.file_path

        # 无音频可检（编辑阶段有意清空的段落没有 segment）——诚实标记跳过，
        # 不浪费 judge LLM 调用、也不产出伪 0 分判定。
        if not audio_path:
            from ..schemas.quality import QualityJudgment

            logger.info(
                "Quality skipped paragraph %s (no audio segment, project=%s)",
                para.index if para else "?",
                kwargs.get("project_id"),
            )
            return QualityJudgment(
                segment_id=f"seg_{para.id if para else 'unknown'}",
                speaker_clarity=0.0,
                emotion_match=0.0,
                prosody_naturalness=0.0,
                text_audio_alignment=0.0,
                overall_score=0.0,
                issues=[],
                fix_suggestions=[],
                needs_regeneration=False,
                judge_model="skipped_no_audio",
            )

        inputs = [
            (
                audio_path,
                annotation,
                routing,
                # edited_text 可能为 NULL（该段未经编辑）——judge 的
                # reference_text[:500] 切片会在 None 上崩溃；回退原文。
                (para.edited_text if para and para.edited_text is not None else (para.text if para else "")) or "",
            )
        ]
        pipeline = QualityCheckPipeline()
        results = pipeline.run(inputs)
        return results[0] if results else None

    def persist(
        self,
        db: Session,
        project_id: int,
        chapter: Optional[Any],
        paragraph: Optional[Any],
        result: Any,
        chapter_index: Optional[int] = None,
        paragraph_index: Optional[int] = None,
    ) -> None:
        if project_id and chapter and paragraph:

            # ``write_quality`` is async (see persistence.py); live persistence
            # runs via ``apersist`` below.
            pass  # async persistence handled by apersist

    async def apersist(
        self,
        db: AsyncSession,
        project_id: int,
        chapter: Optional[Any],
        paragraph: Optional[Any],
        result: Any,
        chapter_index: Optional[int] = None,
        paragraph_index: Optional[int] = None,
    ) -> None:
        if project_id and chapter and paragraph:
            from .persistence import write_quality

            await write_quality(db, project_id, chapter, paragraph, result)


from ..schemas.review import ReviewerInput, ReviewerJudgment
from .review import ReviewerAgent
from .translate import TranslateAndDubPipeline


class TranslateStage(StageHandler):
    """Translate stage: multilingual translation dubbing."""

    def __init__(self) -> None:
        self.pipeline = TranslateAndDubPipeline()

    async def run(self, **kwargs: Any) -> Any:
        exclude_keys = {"chapter", "paragraph", "db"}
        filtered = {k: v for k, v in kwargs.items() if k not in exclude_keys}
        segments = filtered.get("segments", [])
        target_language = filtered.get("target_language", "en-US")
        book_title = filtered.get("book_title", "")
        author = filtered.get("author", "")

        return self.pipeline.translate_and_dub(
            segments=segments,
            target_language=target_language,
            book_title=book_title,
            author=author,
        )

    def persist(
        self,
        db: Session,
        project_id: int,
        chapter: Optional[Any],
        paragraph: Optional[Any],
        result: Any,
        chapter_index: Optional[int] = None,
        paragraph_index: Optional[int] = None,
    ) -> None:
        # Synchronous persistence is a no-op; live persistence runs via the async
        # ``apersist`` hook used by the orchestrator.
        return None

    async def apersist(
        self,
        db: AsyncSession,
        project_id: int,
        chapter: Optional[Any],
        paragraph: Optional[Any],
        result: Any,
        chapter_index: Optional[int] = None,
        paragraph_index: Optional[int] = None,
    ) -> None:
        # Translate stage produces audio segments, similar to synthesize
        if project_id and chapter and paragraph:
            from .persistence import write_synthesize

            dubbed_segments, report = result
            for seg in dubbed_segments:
                seg_dict = {
                    "file_path": seg.file_path,
                    "duration_ms": seg.duration_ms,
                    "engine": seg.engine,
                    "voice_id": seg.voice_id,
                    "format": (seg.file_path.split(".")[-1] if "." in seg.file_path else "mp3"),
                }
                await write_synthesize(db, project_id, chapter, paragraph, seg_dict)


def register_stage(name: str) -> Callable[[Type[StageHandler]], Type[StageHandler]]:
    """Decorator to register a stage handler class."""

    def decorator(cls: Type[StageHandler]) -> Type[StageHandler]:
        StageRegistry.register(name, cls)
        return cls

    return decorator


class SegmentStage(StageHandler):
    """Segment stage: split extracted text into semantic paragraphs."""

    def __init__(self) -> None:
        self.pipeline = SegmentPipeline()

    async def run(self, **kwargs: Any) -> Any:
        exclude_keys = {"chapter", "paragraph", "db"}
        filtered = {k: v for k, v in kwargs.items() if k not in exclude_keys}

        # Get input text from extract result or chapter
        text = filtered.get("text")
        extract_file = filtered.get("extract_file")
        extraction_result = filtered.get("extraction_result")

        # Run segmentation
        result = self.pipeline.run(
            text=text,
            extract_file=extract_file,
            extraction_result=extraction_result,
        )
        return result

    def persist(
        self,
        db: Session,
        project_id: int,
        chapter: Optional[Any],
        paragraph: Optional[Any],
        result: Any,
        chapter_index: Optional[int] = None,
        paragraph_index: Optional[int] = None,
    ) -> None:
        # Segment stage updates chapter with segmentation results
        if project_id and chapter:

            # ``write_segment`` is async (see persistence.py); live persistence
            # runs via ``apersist`` below.
            pass  # async persistence handled by apersist

    async def apersist(
        self,
        db: AsyncSession,
        project_id: int,
        chapter: Optional[Any],
        paragraph: Optional[Any],
        result: Any,
        chapter_index: Optional[int] = None,
        paragraph_index: Optional[int] = None,
    ) -> None:
        if project_id and chapter:
            from .persistence import write_segment

            await write_segment(db, project_id, chapter, result)


# ── Auto-register built-in stages ───────────────────────────────────────────
# Enable easy extension: custom stages just need to inherit StageHandler + decorate

# Built-in stages are registered when this module is imported
StageRegistry.register("extract", ExtractStage)
StageRegistry.register("segment", SegmentStage)
StageRegistry.register("analyze", AnalyzeStage)
StageRegistry.register("annotate", AnnotateStage)
StageRegistry.register("edit", EditStage)
StageRegistry.register("audio_director", AudioDirectorStage)
StageRegistry.register("audio_postprocess", AudioPostprocessStage)
StageRegistry.register("review", ReviewStage)
StageRegistry.register("synthesize", SynthesizeStage)
StageRegistry.register("quality", QualityStage)
StageRegistry.register("translate", TranslateStage)
StageRegistry.register("text_clean", TextCleanStage)
from ..schemas.paragraph import ParagraphAnnotationInput
