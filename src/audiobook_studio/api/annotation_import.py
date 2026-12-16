"""Annotation JSON Import API — 预制标注导入 (Run A 实验形态前端复现).

把离线实验产出的预制标注 JSON (scratch/stockholm/annotations/chNN.json 全量
格式, 或逐行 records 的 .jsonl 归档) 写入 paragraphs / tts_edits / routings
表, 使「注入预制标注、跳过 LLM 标注链」的 Run A 形态可在前端复现: 导入后
auto-run 借 checkpoint 直达 synthesize 阶段续跑。

合并语义逐行复刻 scratch/stockholm_run.py build_inputs 的运行时行为 (Run A
合成的真实输入侧):
- cvm 归一 (Edge ID → Kokoro zh 池) + 无 narrator 绑定时注入一条
- 洞位置 (annotate min_length=10 拒收的短段) 用章节原文按位置补位:
  显式上传的章节原文文件 > chapter.raw_text 严格位置校验 > records-only
- 短段 (<10 字符) 并入前段, 无前段则 pending_prefix 直连首段 (无分隔符)
- 回落标题 (chapter01 / 第1章 等) 丢弃不读
- 纯合并碎段 (无对应 record) 复用前一个有效 record 的标注

保真链路: para.edited_text = textnorm(合并 synth 文本) —— 合成侧
build_routing_input 取 edited_text 作输入, 与实验 TtsRoutingInput.text 逐字
符一致; 句级 overrides 的 idx 前缀性质保证合并追加不破坏原句索引。

同章重复导入 = 先删后建 (AudioSegment + Paragraph 及其 ORM cascade 派生行),
checkpoint reset_chapter 后重标 —— 陈旧 synthesize/quality 标记不会错误跳过
重合成。
"""

import json
import logging
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, File, Form, UploadFile
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from .auto_run import _active_runs
from .dependencies import get_async_db
from .review import _preview_for_paragraph
from ..exceptions import BadRequestError, ConflictError, NotFoundError
from ..models.audio_segment import AudioSegment
from ..models.book import Project
from ..models.chapter import Chapter
from ..models.paragraph import Paragraph
from ..models.routing import Routing
from ..models.tts_edit import TTSEdit
from ..pipeline.checkpoint import CheckpointManager
from ..pipeline.synthesize import (
    _EDGE_TO_KOKORO,
    _find_voice_binding,
    _normalize_speaker_name,
)
from ..schemas.audio_director import SentenceOverrideSuggestion
from ..schemas.book import (
    BookAnalysisOutput,
    BookMeta,
    CharacterVoiceBinding,
    EmotionSnapshot,
)
from ..schemas.paragraph import ParagraphAnnotation

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/projects/{project_id}/annotations", tags=["annotation-import"])

_MAX_UPLOAD_BYTES = 64 * 1024 * 1024
# 与 stockholm_run.build_inputs 的回落标题丢弃规则同源
_LEFTOVER_TITLE_RE = re.compile(r"(chapter|第.{1,4}章)_?\d*")


# ─────────────────────────────────────────────────────────────────────────────
# Response Models
# ─────────────────────────────────────────────────────────────────────────────


class ImportedParagraphSummary(BaseModel):
    """导入段落的极简摘要 (全量字段经 paragraphs CRUD 端点查看)."""

    index: int
    source_idx: Optional[int] = None
    speaker: Optional[str] = None
    emotion: Optional[str] = None
    is_dialogue: bool = False
    engine: Optional[str] = None
    voice_id: Optional[str] = None
    chars: int = 0


class AnnotationImportResponse(BaseModel):
    project_id: int
    chapter_id: int
    chapter_index: int
    chapter_title: Optional[str] = None
    # uploaded_file | chapter_raw_text | records_only
    source_mode: str
    records_total: int = 0
    source_paragraphs: Optional[int] = None
    gap_positions: int = 0
    dropped_titles: List[str] = Field(default_factory=list)
    previous_paragraphs_removed: int = 0
    paragraphs_imported: int = 0
    paragraphs: List[ImportedParagraphSummary] = Field(default_factory=list)
    routing_rows: int = 0
    tts_edit_rows: int = 0
    analyzed_json_updated: bool = False
    warnings: List[str] = Field(default_factory=list)


# ─────────────────────────────────────────────────────────────────────────────
# Helpers — 合并语义 (stockholm_run.build_inputs 同源复刻)
# ─────────────────────────────────────────────────────────────────────────────


def _norm_voice(vid: Optional[str], narrator_voice: str) -> str:
    """Edge→Kokoro 音色归一 (stockholm_run.norm_voice 同源)."""
    if not vid or vid == "default":
        return narrator_voice
    if vid in _EDGE_TO_KOKORO:
        return _EDGE_TO_KOKORO[vid]
    if vid.startswith(("zm_", "zf_")):
        return vid
    return narrator_voice


def _apply_textnorm(text: str) -> str:
    """30 轮胜出 textnorm: nobullet + noquote (合成输入侧)."""
    text = re.sub(r"^•\s*", "", text)
    text = re.sub(r"[「」『』“”]", "", text)
    return text.strip()


def _split_source_paras(raw: str) -> List[str]:
    """与实验 chapter_paras / _create_paragraphs_from_chapters 同源的切分."""
    return [p.strip() for p in raw.split("\n\n") if p.strip()]


def _validate_records(raw_records: List[Any], warnings: List[str]) -> List[Dict[str, Any]]:
    """record 逐条校验: annotation 过 ParagraphAnnotation (extra=forbid) 验证,
    synth_text 缺失时兜底 source_text (do_annotate 的同款回退)。

    失败条目跳过并告警, 不阻断整批 —— 失败位置在合并阶段自然成为洞。
    """
    records: Dict[int, Dict[str, Any]] = {}
    for i, r in enumerate(raw_records):
        if not isinstance(r, dict):
            warnings.append(f"records[{i}] 非对象, 跳过")
            continue
        idx = r.get("idx")
        if not isinstance(idx, int) or isinstance(idx, bool):
            warnings.append(f"records[{i}] 缺 idx 或非整数, 跳过")
            continue
        if idx in records:
            warnings.append(f"records[{i}] idx={idx} 重复, 保留首条")
            continue
        if not r.get("ok", True):
            warnings.append(f"idx={idx} ok=false, 跳过")
            continue
        try:
            ann = ParagraphAnnotation.model_validate(r["annotation"])
        except KeyError:
            warnings.append(f"idx={idx} 缺 annotation, 跳过")
            continue
        except ValidationError as e:
            first = (e.errors() or [{}])[0]
            warnings.append(f"idx={idx} annotation 校验失败, 跳过: {first.get('msg', str(e))}")
            continue
        synth = (r.get("synth_text") or "").strip() or (r.get("source_text") or "").strip()
        if not synth:
            warnings.append(f"idx={idx} synth_text/source_text 均为空, 跳过")
            continue
        edit = r.get("edit") if isinstance(r.get("edit"), dict) else {}
        director = r.get("director") if isinstance(r.get("director"), dict) else {}
        records[idx] = {
            "idx": idx,
            "annotation": ann,
            "edit": edit,
            "director": director,
            "source_text": (r.get("source_text") or "").strip(),
            "synth_text": synth,
        }
    return [records[k] for k in sorted(records)]


def _merge_groups(
    records: List[Dict[str, Any]], paras: Optional[List[str]]
) -> Tuple[List[List[Any]], List[str], int]:
    """复刻 build_inputs 分组: 洞补位 + 短段并入 + 回落标题丢弃 + pending_prefix.

    每组 [leading_rec|None, synth_text, source_text]: synth 是实验合成输入
    (与 build_inputs 逐字符一致); source 是并行的原文侧 (仅审计展示)。
    返回 (groups, dropped_titles, gap_positions)。
    """
    if paras is not None:
        by_idx = {r["idx"]: r for r in records}
        entries: List[List[Any]] = []
        for pi, para in enumerate(paras):
            if pi in by_idx:
                rec = by_idx[pi]
                entries.append([rec, rec["synth_text"], rec["source_text"] or para])
            else:
                entries.append([None, para, para])
    else:
        entries = [[r, r["synth_text"], r["source_text"] or r["synth_text"]] for r in records]

    out: List[List[Any]] = []
    pending = ["", ""]
    dropped_titles: List[str] = []
    gap_positions = 0
    for rec, synth, src in entries:
        if rec is None:
            gap_positions += 1
        t = (synth or "").strip()
        s = (src or "").strip()
        is_leftover_title = rec is None and _LEFTOVER_TITLE_RE.fullmatch(t) is not None
        if len(t) < 10 or is_leftover_title:
            if is_leftover_title:
                dropped_titles.append(s or t)
                continue
            if out:
                out[-1][1] = (out[-1][1].rstrip() + "," + t).strip()
                out[-1][2] = (out[-1][2].rstrip() + "," + s).strip()
            else:
                pending[0] += t
                pending[1] += s
            continue
        if pending[0]:
            t = pending[0] + t
            s = pending[1] + s
            pending[0] = pending[1] = ""
        out.append([rec, t, s])
    return out, dropped_titles, gap_positions


def _build_cvm(
    book: Dict[str, Any], narrator_voice: str, warnings: List[str]
) -> List[CharacterVoiceBinding]:
    """cvm 逐条验证 + 音色归一 + narrator 注入 (build_inputs 同源)。"""
    cvm: List[CharacterVoiceBinding] = []
    for i, c in enumerate(book.get("character_voice_map") or []):
        try:
            b = CharacterVoiceBinding.model_validate(c)
        except ValidationError as e:
            first = (e.errors() or [{}])[0]
            warnings.append(f"character_voice_map[{i}] 校验失败, 跳过: {first.get('msg', str(e))}")
            continue
        b.suggested_voice_id = _norm_voice(b.suggested_voice_id, narrator_voice)
        cvm.append(b)
    if not any(_normalize_speaker_name(c.canonical_name) == "narrator" for c in cvm):
        cvm.append(
            CharacterVoiceBinding(
                canonical_name="narrator",
                suggested_voice_id=narrator_voice,
                sample_quote="旁白",
            )
        )
    return cvm


def _build_analyzed_json(
    book: Dict[str, Any],
    cvm: List[CharacterVoiceBinding],
    chapter_index: int,
    warnings: List[str],
) -> Dict[str, Any]:
    """生产形态 analyzed_json (write_analyze_sync 同款 BookAnalysisOutput dump)。

    校验不过 (genre/story_line_summary 值域等) 时回退存归一化 raw dict ——
    build_routing_input 只读 character_voice_map + book_meta 两键, 两形态均满足。
    """
    snap: Optional[EmotionSnapshot] = None
    try:
        snap = EmotionSnapshot.model_validate(book["emotion_snapshot"])
    except (KeyError, ValidationError):
        pass
    snapshots = (
        [snap]
        if snap is not None
        else [
            EmotionSnapshot(
                chapter=max(chapter_index, 1),
                dominant_emotion="neutral",
                intensity=0.5,
                notes="imported without emotion_snapshot",
            )
        ]
    )
    try:
        analysis = BookAnalysisOutput(
            book_meta=BookMeta.model_validate(book["book_meta"]),
            character_voice_map=cvm,
            emotion_snapshots=snapshots,
            story_line_summary=book["story_line_summary"],
            global_style_notes=book.get("global_style_notes") or "",
            scene_tags=book.get("scene_tags") or [],
        )
        return json.loads(analysis.model_dump_json())
    except (KeyError, ValidationError) as e:
        warnings.append(
            f"analyzed_json: BookAnalysisOutput 校验失败, 存归一化 raw dict ({type(e).__name__})"
        )
        return {
            "book_meta": book.get("book_meta") or {},
            "character_voice_map": [c.model_dump() for c in cvm],
            "emotion_snapshots": [s.model_dump() for s in snapshots],
            "story_line_summary": book.get("story_line_summary") or "",
            "global_style_notes": book.get("global_style_notes") or "",
            "scene_tags": book.get("scene_tags") or [],
            "contract_version": 1,
        }


def _chapter_cvm(chapter: Chapter) -> List[CharacterVoiceBinding]:
    """从 chapter.analyzed_json 解析 cvm (预览失败时的回退查表)。"""
    raw = chapter.analyzed_json
    if isinstance(raw, str):
        raw = json.loads(raw)
    cvm: List[CharacterVoiceBinding] = []
    for c in (raw or {}).get("character_voice_map", []):
        try:
            cvm.append(CharacterVoiceBinding.model_validate(c))
        except ValidationError:
            continue
    return cvm


# ─────────────────────────────────────────────────────────────────────────────
# Endpoint
# ─────────────────────────────────────────────────────────────────────────────


@router.post("/import", response_model=AnnotationImportResponse)
async def import_annotations(
    project_id: int,
    file: UploadFile = File(..., description="标注 JSON (.json 全量格式 / .jsonl 逐行 records)"),
    chapter_index: Optional[int] = Form(default=None, description="覆盖文件内 chapter_index (.jsonl 必需)"),
    narrator_voice: str = Form(default="zm_yunxi", description="narrator 注入与未知音色回退"),
    apply_textnorm: bool = Form(default=True, description="对 edited_text 应用实验 textnorm (nobullet+noquote)"),
    source_text: Optional[UploadFile] = File(default=None, description="章节原文 .txt (启用忠实洞合并)"),
    db: AsyncSession = Depends(get_async_db),
) -> AnnotationImportResponse:
    warnings: List[str] = []

    # 0) 并发守卫: 活跃 run 的段落循环会与本端点的先删后建竞态
    run = _active_runs.get(project_id)
    if run and run.get("status") in ("running", "paused", "awaiting_review"):
        raise ConflictError(
            f"Project {project_id} has an active run ({run.get('status')}); "
            "pause or cancel it before importing annotations",
            resource="auto_run",
            stage="annotation_import",
        )

    project = (await db.execute(select(Project).where(Project.id == project_id))).scalar_one_or_none()
    if not project:
        raise NotFoundError("Project", str(project_id), stage="annotation_import")

    # 1) 读标注文件 (扩展名白名单 + 大小上限 + BOM 容错)
    raw = await file.read()
    if len(raw) > _MAX_UPLOAD_BYTES:
        raise BadRequestError("file exceeds 64MB limit", field="file", stage="annotation_import")
    name = (file.filename or "").lower()
    if not name.endswith((".json", ".jsonl")):
        raise BadRequestError("file must be .json or .jsonl", field="file", stage="annotation_import")
    try:
        payload_text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as e:
        raise BadRequestError(f"file is not valid UTF-8: {e}", field="file", stage="annotation_import") from e

    # 2) 解析双格式: .json 全量 {chapter_index, title, book, records} / .jsonl 逐行
    file_title: Optional[str] = None
    file_chapter_index: Optional[int] = None
    book: Optional[Dict[str, Any]] = None
    if name.endswith(".jsonl"):
        raw_records: List[Any] = []
        for line_no, line in enumerate(payload_text.splitlines(), 1):
            if not line.strip():
                continue
            try:
                raw_records.append(json.loads(line))
            except json.JSONDecodeError as e:
                raise BadRequestError(
                    f"line {line_no} is not valid JSON: {e}", field="file", stage="annotation_import"
                ) from e
    else:
        try:
            data = json.loads(payload_text)
        except json.JSONDecodeError as e:
            raise BadRequestError(f"file is not valid JSON: {e}", field="file", stage="annotation_import") from e
        if not isinstance(data, dict) or not isinstance(data.get("records"), list):
            raise BadRequestError(
                ".json expects {chapter_index, title, book, records:[...]}",
                field="file",
                stage="annotation_import",
            )
        raw_records = data["records"]
        book = data.get("book") if isinstance(data.get("book"), dict) else None
        title = data.get("title")
        file_title = title if isinstance(title, str) else None
        ci = data.get("chapter_index")
        if ci is not None and (not isinstance(ci, int) or isinstance(ci, bool)):
            raise BadRequestError(
                f"chapter_index in file must be an integer, got {ci!r}",
                field="chapter_index",
                stage="annotation_import",
            )
        file_chapter_index = ci

    ch_idx = chapter_index if chapter_index is not None else file_chapter_index
    if ch_idx is None:
        raise BadRequestError(
            "chapter_index required (neither in file nor given) — .jsonl 归档必须显式指定",
            field="chapter_index",
            stage="annotation_import",
        )

    chapter = (
        await db.execute(select(Chapter).where(Chapter.project_id == project_id, Chapter.index == ch_idx))
    ).scalar_one_or_none()
    if not chapter:
        raise NotFoundError("Chapter", f"index={ch_idx}", stage="annotation_import")

    records = _validate_records(raw_records, warnings)

    # 3) book 档案 → analyzed_json; 无 book (.jsonl) → 要求章已有 analyzed_json
    analyzed_json_updated = False
    if book is not None:
        cvm = _build_cvm(book, narrator_voice, warnings)
        chapter.analyzed_json = _build_analyzed_json(book, cvm, ch_idx, warnings)
        analyzed_json_updated = True
    elif not chapter.analyzed_json:
        raise BadRequestError(
            "jsonl records carry no book profile and chapter has no analyzed_json "
            "(先跑 analyze 或改用 chNN.json 全量格式)",
            field="file",
            stage="annotation_import",
        )
    if file_title and not chapter.title:
        chapter.title = file_title

    # 4) 章节原文: 显式上传文件 > chapter.raw_text 严格位置校验 > records-only
    source_paras: Optional[List[str]] = None
    source_mode = "records_only"
    if source_text is not None:
        sraw = await source_text.read()
        try:
            source_paras = _split_source_paras(sraw.decode("utf-8-sig"))
        except UnicodeDecodeError as e:
            raise BadRequestError(
                f"source_text is not valid UTF-8: {e}", field="source_text", stage="annotation_import"
            ) from e
        source_mode = "uploaded_file"
    elif chapter.raw_text and records:
        cand = _split_source_paras(chapter.raw_text)
        mismatched = [
            r["idx"] for r in records if r["idx"] >= len(cand) or cand[r["idx"]] != r["source_text"]
        ]
        if not mismatched:
            source_paras = cand
            source_mode = "chapter_raw_text"
        else:
            warnings.append(
                f"chapter.raw_text 与 records 位置不匹配 ({len(mismatched)} 处, 首处 idx={mismatched[0]}), "
                "按 records-only 导入 —— 上传章节原文文件可启用忠实洞合并"
            )

    # 上传文件与 records 完全对不上 → 大概率配错文件, 回落 records-only
    if source_paras is not None and records:
        mismatched = [
            r["idx"] for r in records if r["idx"] >= len(source_paras) or source_paras[r["idx"]] != r["source_text"]
        ]
        if records and len(mismatched) == len(records):
            source_paras = None
            source_mode = "records_only"
            warnings.append("source_text 与任何 record 位置都不匹配 (配对文件错误?), 按 records-only 导入")
        elif mismatched:
            warnings.append(
                f"source_text 有 {len(mismatched)} 处与 record source_text 不一致, 仍按位置补位 "
                f"(首处 idx={mismatched[0]})"
            )

    groups, dropped_titles, gap_positions = _merge_groups(records, source_paras)

    # 5) 组 → 段落载荷: 幽灵组 (无 record 的长段) 复用前一个有效 record 的标注
    payloads: List[Dict[str, Any]] = []
    prev_rec: Optional[Dict[str, Any]] = None
    for rec, synth, src in groups:
        if rec is None:
            if prev_rec is None:
                warnings.append(f"首组即无 record (前置碎段无法归属), 跳过: {(src or '')[:20]}…")
                continue
            lead = prev_rec
            overrides = None
        else:
            lead = prev_rec = rec
            overrides = []
            for j, o in enumerate(rec["director"].get("sentence_overrides") or []):
                try:
                    overrides.append(SentenceOverrideSuggestion.model_validate(o).model_dump(exclude_none=True))
                except ValidationError:
                    warnings.append(f"idx={rec['idx']} sentence_overrides[{j}] 校验失败, 丢弃")
            overrides = overrides or None
        ann: ParagraphAnnotation = lead["annotation"]
        edit: Dict[str, Any] = lead["edit"]
        final_text = _apply_textnorm(synth) if apply_textnorm else synth.strip()
        if not final_text:
            warnings.append(f"idx={lead['idx']} 合成文本 textnorm 后为空, 该段将跳过合成")
        payloads.append(
            {
                "source_idx": rec["idx"] if rec else None,
                "text": (src or "").strip() or final_text,
                "edited_text": final_text,
                "ann": ann,
                "edit": edit,
                "overrides": overrides,
            }
        )

    # 6) 重导入 = 先删后建。顺序关键: 先 Core 删本章音频段, 再 ORM 删旧段
    #    (cascade 清派生 tts_edits/routings/qualities/feedback 行)。反序会在
    #    删段 flush 时触发 ORM 对 Paragraph.audio_segment (selectin) 的 FK
    #    nullify → audio_segments.paragraph_id NOT NULL 炸; 音频段行先没了,
    #    nullify 的 SELECT 命中 0 行, 无 UPDATE 发出。
    await db.execute(delete(AudioSegment).where(AudioSegment.chapter_id == chapter.id))
    old_paras = (
        await db.execute(select(Paragraph).where(Paragraph.chapter_id == chapter.id))
    ).scalars().all()
    for op in old_paras:
        await db.delete(op)
    await db.flush()

    # 7) 建段落: 1-based 连续 index, 全标注列 + edited_text=textnorm(合并文本)
    new_paras: List[Paragraph] = []
    for pos, p in enumerate(payloads, start=1):
        ann, edit = p["ann"], p["edit"]
        para = Paragraph(
            project_id=project_id,
            chapter_id=chapter.id,
            chapter_index=chapter.index,
            book_id=project_id,
            index=pos,
            text=p["text"],
            speaker=ann.speaker_canonical_name,
            speaker_canonical_name=ann.speaker_canonical_name,
            is_dialogue=ann.is_dialogue,
            emotion=ann.emotion,
            emotion_intensity=ann.emotion_intensity,
            speech_rate=ann.speech_rate,
            pitch_shift_semitones=ann.pitch_shift_semitones,
            needs_sfx=ann.needs_sfx,
            sfx_tags=list(ann.sfx_tags or []),
            pause_before_ms=ann.pause_before_ms or 0,
            pause_after_ms=ann.pause_after_ms or 0,
            confidence=ann.confidence,
            notes=ann.notes,
            content_rating=ann.content_rating,
            edited_text=p["edited_text"],
            edit_changes_made=list(edit.get("changes_made") or []),
            edit_forbidden_removed=list(edit.get("forbidden_content_removed") or []),
            edit_confidence=edit.get("confidence"),
            edit_rationale=edit.get("rationale"),
            edit_difficulty=edit.get("difficulty"),
            edit_forbid_edit=bool(edit.get("forbid_edit", False)),
            sentence_overrides=p["overrides"],
            status="audio_processed",
        )
        db.add(para)
        new_paras.append(para)
    await db.flush()  # 分配段落 id, 供 Routing / TTSEdit 外键

    # 8) 路由审计: 复用 review._preview_for_paragraph (与合成零漂移), best-effort
    routing_rows = 0
    for para, p in zip(new_paras, payloads, strict=False):
        try:
            preview = _preview_for_paragraph(para, chapter, project_id)
            base_reason = (preview.skip_reason if preview.skipped else preview.reasoning) or ""
            para.routing_engine = preview.engine_choice or ("skip" if preview.skipped else None)
            para.routing_voice_id = preview.voice_id
            para.routing_prosody_overrides = preview.prosody_overrides
            para.routing_fallback = preview.fallback_engine
            para.routing_reasoning = f"{base_reason} (imported from annotation JSON)".strip()
        except Exception as e:  # noqa: BLE001 — best-effort 审计 (_freeze_chapter_routing 同款容错)
            logger.warning("routing preview failed for imported para %s: %s", para.id, e)
            binding = _find_voice_binding(_chapter_cvm(chapter), p["ann"].speaker_canonical_name)
            para.routing_engine = "kokoro"
            para.routing_voice_id = _norm_voice(binding.suggested_voice_id if binding else None, narrator_voice)
            para.routing_reasoning = f"import fallback (preview failed: {e})"
        db.add(
            Routing(
                project_id=project_id,
                chapter_id=chapter.id,
                paragraph_id=para.id,
                engine_choice=para.routing_engine,
                voice_id=para.routing_voice_id,
                prosody_overrides=para.routing_prosody_overrides,
                fallback_engine=para.routing_fallback,
                reasoning=para.routing_reasoning,
                status="customer_approved",
            )
        )
        routing_rows += 1
        db.add(
            TTSEdit(
                project_id=project_id,
                chapter_id=chapter.id,
                paragraph_id=para.id,
                version=1,
                edited_text=para.edited_text or "",
                changes_made=list(p["edit"].get("changes_made") or []),
                forbidden_content_removed=list(p["edit"].get("forbidden_content_removed") or []),
                confidence=p["edit"].get("confidence"),
                rationale=p["edit"].get("rationale"),
                difficulty=p["edit"].get("difficulty"),
                forbid_edit=bool(p["edit"].get("forbid_edit", False)),
                voice=para.routing_voice_id,
                source="imported",
            )
        )

    # 9) 状态列 + 原始 records 归档 (annotated_json 为管线摆设列, 仅审计)
    chapter.annotated_json = {
        "source": "annotation_import",
        "imported_at": datetime.now(timezone.utc).isoformat(),
        "chapter_index": ch_idx,
        "title": file_title,
        "records": raw_records,
    }
    chapter.analyze_status = "completed"
    chapter.annotate_status = "completed"
    chapter.edit_status = "completed"
    chapter.route_status = "completed"
    chapter.synthesize_status = "pending"
    chapter.quality_status = "pending"
    chapter.review_status = None

    # 10) checkpoint: 清整章陈旧标记 (含 synthesize/quality, 防错误跳过重合成)
    #     后重标至「文本侧全部完成」—— auto-run 直达 synthesize。
    #     audio_director / audio_postprocess 双标: 前者是 _stage_order 阶段名,
    #     后者是 review 预检与段落循环实际检查的阶段名。
    cp = CheckpointManager(project_id)
    cp.reset_chapter(chapter.index)
    cp.mark_stage_done("analyze", chapter.index)
    for para in new_paras:
        for stage in ("annotate", "edit", "audio_director", "audio_postprocess"):
            cp.mark_stage_done(stage, chapter.index, para.index)

    # 响应数据在 commit 前构建 (不依赖 post-commit 的属性读取)
    paragraphs_summary = [
        ImportedParagraphSummary(
            index=para.index,
            source_idx=p["source_idx"],
            speaker=para.speaker_canonical_name,
            emotion=para.emotion,
            is_dialogue=bool(para.is_dialogue),
            engine=para.routing_engine,
            voice_id=para.routing_voice_id,
            chars=len(para.edited_text or ""),
        )
        for para, p in zip(new_paras, payloads, strict=False)
    ]
    chapter_id = chapter.id
    chapter_index_val = chapter.index
    chapter_title = chapter.title

    await db.commit()

    return AnnotationImportResponse(
        project_id=project_id,
        chapter_id=chapter_id,
        chapter_index=chapter_index_val,
        chapter_title=chapter_title,
        source_mode=source_mode,
        records_total=len(records),
        source_paragraphs=len(source_paras) if source_paras is not None else None,
        gap_positions=gap_positions,
        dropped_titles=dropped_titles,
        previous_paragraphs_removed=len(old_paras),
        paragraphs_imported=len(new_paras),
        paragraphs=paragraphs_summary,
        routing_rows=routing_rows,
        tts_edit_rows=len(new_paras),
        analyzed_json_updated=analyzed_json_updated,
        warnings=warnings,
    )
