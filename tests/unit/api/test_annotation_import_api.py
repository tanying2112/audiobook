"""Annotation JSON Import API tests — Run A 预制标注导入端点.

覆盖:
- chNN.json 全量格式: 合并语义 (pending_prefix 直连 / 幽灵组复用前序标注 /
  回落标题丢弃) + paragraphs/tts_edits/routings 三表写入 + analyzed_json
  cvm 归一与 narrator 注入 + checkpoint 重标至 synthesize 前
- 重导入先删后建: 旧段落 / 音频段 / 陈旧 synthesize checkpoint 全清
- .jsonl 逐行格式: 缺 chapter_index 400 / 缺 analyzed_json 400 / 正常导入
- 章节原文双来源: uploaded_file / chapter_raw_text 严格位置校验 / 全不匹配
  回落 records_only
- 活跃 run 并发守卫 409; 扩展名 / JSON 解析 / 项目 / 章节 4xx
"""

import json
import os
import tempfile

# Set ALLOWED_HOSTS BEFORE importing the main app to configure TrustedHostMiddleware correctly
os.environ["ALLOWED_HOSTS"] = '["localhost", "127.0.0.1", "testserver"]'

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import sessionmaker

from src.audiobook_studio.api.auto_run import _active_runs
from src.audiobook_studio.api.dependencies import get_async_db
from src.audiobook_studio.auth.dependencies import get_current_user
from src.audiobook_studio.database import Base
from src.audiobook_studio.main import app
from src.audiobook_studio.models.audio_segment import AudioSegment
from src.audiobook_studio.models.book import Project
from src.audiobook_studio.models.chapter import Chapter
from src.audiobook_studio.models.paragraph import Paragraph
from src.audiobook_studio.models.routing import Routing
from src.audiobook_studio.models.tts_edit import TTSEdit
from src.audiobook_studio.models.user import User
from src.audiobook_studio.pipeline.checkpoint import CheckpointManager


# =============================================================================
# Fixtures (test_auto_run_api.py 同款 full-app 模式)
# =============================================================================


@pytest.fixture(autouse=True)
def clear_active_runs():
    _active_runs.clear()
    yield
    _active_runs.clear()


@pytest.fixture(autouse=True)
def isolated_storage(tmp_path, monkeypatch):
    """checkpoint 写入隔离到 tmp — storage._STORAGE_ROOT 是模块常量,
    project_dir 在调用时读取 → 可 monkeypatch (不污染仓库 storage/)."""
    import src.audiobook_studio.storage as storage_mod

    monkeypatch.setattr(storage_mod, "_STORAGE_ROOT", tmp_path / "storage")
    yield


@pytest.fixture(scope="function")
def sync_engine():
    """Create a synchronous SQLite engine for testing."""
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    engine = create_engine(f"sqlite:///{tmp.name}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    yield engine
    engine.dispose()


@pytest.fixture(scope="function")
def db_session(sync_engine):
    """Provide a SQLAlchemy session bound to the test engine.

    expire_on_commit=False: 事务提交后属性访问不再触发隐式 SELECT ——
    否则该 SELECT 打开的读事务会阻塞 async 写 (SQLite 锁陷阱)。
    """
    SessionLocal = sessionmaker(
        autocommit=False, autoflush=False, expire_on_commit=False, bind=sync_engine
    )
    session = SessionLocal()
    try:
        test_user = User(
            id=1,
            email="test@example.com",
            username="testuser",
            hashed_password="hashed",
            is_active=True,
            is_superuser=True,
        )
        session.merge(test_user)
        session.commit()
        yield session
    finally:
        session.close()


@pytest.fixture(scope="function")
async def async_client(sync_engine, db_session):
    """Async HTTP client for FastAPI with database dependencies overridden."""
    import src.audiobook_studio.database as database_module

    test_async_url = str(sync_engine.url).replace("sqlite:///", "sqlite+aiosqlite:///")
    test_async_engine = create_async_engine(test_async_url, pool_pre_ping=True)
    test_async_session_factory = async_sessionmaker(
        test_async_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )

    orig_async_engine = database_module._async_engine
    orig_async_session_factory = database_module._async_session_factory
    database_module._async_engine = test_async_engine
    database_module._async_session_factory = test_async_session_factory

    async def get_test_async_db():
        async with test_async_session_factory() as session:
            yield session

    async def override_get_current_user():
        async with test_async_session_factory() as session:
            result = await session.execute(select(User).where(User.id == 1))
            return result.scalar_one_or_none()

    from audiobook_studio.config.loader import reset_settings

    reset_settings()

    app.dependency_overrides[get_async_db] = get_test_async_db
    app.dependency_overrides[get_current_user] = override_get_current_user

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client

    app.dependency_overrides.clear()
    reset_settings()

    database_module._async_engine = orig_async_engine
    database_module._async_session_factory = orig_async_session_factory
    await test_async_engine.dispose()


# =============================================================================
# Helpers
# =============================================================================


def _mk_project_chapter(db_session, chapter_index=2, raw_text=None, title=None):
    """同步建 project + chapter (已 commit; expire_on_commit=False 下
    返回 ORM 对象的属性访问不触发查询, POST 前无未决事务)."""
    project = Project(
        title="Import Test",
        author="Tester",
        genre="fiction",
        language="zh",
        difficulty="B",
        global_style_notes="Test style",
        story_line_summary="A test story.",
    )
    db_session.add(project)
    db_session.flush()
    chapter = Chapter(
        project_id=project.id,
        index=chapter_index,
        title=title or f"Chapter {chapter_index}",
        raw_text=raw_text,
    )
    db_session.add(chapter)
    db_session.commit()
    return project, chapter


def _rec(idx, source, synth=None, speaker="罗伯特", emotion="tender", overrides=None):
    """实验 record 八键形态 (annotation 过 ParagraphAnnotation extra=forbid 校验)."""
    return {
        "idx": idx,
        "ok": True,
        "source_text": source,
        "synth_text": synth if synth is not None else source,
        "annotation": {
            "paragraph_index": idx,
            "speaker_canonical_name": speaker,
            "is_dialogue": speaker != "旁白",
            "emotion": emotion,
            "emotion_intensity": 0.6,
            "confidence": 0.9,
            "speech_rate": 0.95,
            "pitch_shift_semitones": -1,
            "needs_sfx": False,
            "sfx_tags": [],
            "pause_before_ms": 300,
            "pause_after_ms": 500,
            "content_rating": "大众",
        },
        "edit": {
            "edited_text": synth if synth is not None else source,
            "changes_made": ["数字归一化"],
            "forbidden_content_removed": [],
            "confidence": 0.9,
            "rationale": "导入测试",
            "difficulty": "A",
            "forbid_edit": False,
        },
        "director": {
            "sentence_overrides": overrides or [],
            "rationale": "导演",
            "confidence": 0.85,
        },
    }


def _book():
    """实验 book 档案: Edge 音色 (验证归一 zm_yunxi) + 无 narrator 绑定 (验证注入).
    genre/summary/story_line_summary 均在 BookAnalysisOutput 值域内 → 生产形态 dump."""
    return {
        "book_meta": {
            "title": "测试书",
            "author": "测试作者",
            "genre": "科普",
            "difficulty": "A",
            "language": "zh",
            "era": "现代",
            "total_chapters_estimated": 15,
            "contract_version": 1,
        },
        "character_voice_map": [
            {
                "canonical_name": "罗伯特",
                "aliases": ["鲍勃"],
                "gender": "male",
                "age_range": "elderly",
                "suggested_voice_id": "zh-CN-Yunxi",
                "sample_quote": "我自称是偶然的科学家。",
                "contract_version": 1,
            }
        ],
        "emotion_snapshot": {
            "chapter": 2,
            "dominant_emotion": "tender",
            "intensity": 0.6,
            "notes": "测试",
            "contract_version": 1,
        },
        "story_line_summary": "这是一段用于验证导入端点的故事主线摘要内容。" * 6,
        "global_style_notes": "回忆录口吻。",
        "scene_tags": ["医院"],
    }


def _json_bytes(records, chapter_index=2, book="default"):
    """chNN.json 全量格式; book='default' 用 _book(), None 不带 book 档案."""
    payload = {"chapter_index": chapter_index, "title": "重磅赞誉", "records": records}
    if book == "default":
        payload["book"] = _book()
    elif book is not None:
        payload["book"] = book
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _jsonl_bytes(records):
    """逐行 records 的 .jsonl 归档格式."""
    return "\n".join(json.dumps(r, ensure_ascii=False) for r in records).encode("utf-8")


async def _post_import(
    client, project_id, file_bytes, filename="ch02.json", chapter_index=None, source_txt=None
):
    mime = "application/x-ndjson" if filename.endswith(".jsonl") else "application/json"
    data = {} if chapter_index is None else {"chapter_index": str(chapter_index)}
    files = [("file", (filename, file_bytes, mime))]
    if source_txt is not None:
        files.append(("source_text", ("ch02.txt", source_txt.encode("utf-8"), "text/plain")))
    return await client.post(
        f"/api/projects/{project_id}/annotations/import", data=data, files=files
    )


# =============================================================================
# Tests
# =============================================================================


@pytest.mark.anyio
async def test_import_json_full_flow(async_client, db_session):
    """chNN.json 全量导入: 合并语义 + 三表写入 + analyzed_json + checkpoint."""
    raw_text = (
        "重磅赞誉\n\n"
        "第一段正文这里是第一段的内容呀\n\n"
        "这一段是长文本但没有对应标注记录的情况\n\n"
        "第1章\n\n"
        "最后一段正文这里是结尾段的内容呀"
    )
    project, chapter = _mk_project_chapter(db_session, chapter_index=2, raw_text=raw_text)
    project_id, chapter_id = project.id, chapter.id

    records = [
        _rec(
            1,
            "第一段正文这里是第一段的内容呀",
            synth="第一段正文这里是第一段编辑后的内容呀",
            overrides=[{"idx": 0, "speed": 0.9}],
        ),
        _rec(
            4,
            "最后一段正文这里是结尾段的内容呀",
            synth="「最后一段」正文这里是结尾段的内容呀",
            speaker="旁白",
            emotion="neutral",
        ),
    ]
    resp = await _post_import(async_client, project_id, _json_bytes(records))
    assert resp.status_code == 200, resp.text
    body = resp.json()

    # ── 响应: 合并语义 (pending 直连 / 幽灵组 / 回落标题) ──
    assert body["source_mode"] == "chapter_raw_text"
    assert body["records_total"] == 2
    assert body["source_paragraphs"] == 5
    assert body["gap_positions"] == 3
    assert body["dropped_titles"] == ["第1章"]
    assert body["paragraphs_imported"] == 3
    assert body["routing_rows"] == 3
    assert body["tts_edit_rows"] == 3
    assert body["analyzed_json_updated"] is True
    assert body["previous_paragraphs_removed"] == 0
    assert body["warnings"] == []

    paras = body["paragraphs"]
    assert len(paras) == 3
    assert paras[0]["source_idx"] == 1
    assert paras[0]["speaker"] == "罗伯特"
    assert paras[1]["source_idx"] is None  # 幽灵组复用前序标注
    assert paras[1]["speaker"] == "罗伯特"
    assert paras[2]["source_idx"] == 4
    assert paras[2]["speaker"] == "旁白"
    assert paras[2]["is_dialogue"] is False
    for p in paras:  # 路由预览或 fallback 均满足 (test_review_gate_api 同口径)
        assert p["voice_id"]
        assert p["engine"] in ("edge", "kokoro", "piper")

    # ── DB: paragraphs (1-based 连续 index, 全标注列) ──
    rows = (
        db_session.execute(
            select(Paragraph).where(Paragraph.chapter_id == chapter_id).order_by(Paragraph.index)
        )
        .scalars()
        .all()
    )
    assert [r.index for r in rows] == [1, 2, 3]
    p1, p2, p3 = rows
    assert p1.text == "重磅赞誉第一段正文这里是第一段的内容呀"  # pending_prefix 直连无分隔符
    assert p1.edited_text == "重磅赞誉第一段正文这里是第一段编辑后的内容呀"
    assert p1.speaker_canonical_name == "罗伯特"
    assert p1.speech_rate == 0.95
    assert p1.pitch_shift_semitones == -1
    assert p1.sentence_overrides == [{"idx": 0, "speed": 0.9}]
    assert p1.edit_changes_made == ["数字归一化"]
    assert p1.edit_difficulty == "A"
    assert p1.status == "audio_processed"
    assert p2.speaker_canonical_name == "罗伯特"  # 幽灵组复用前一个有效 record
    assert p2.sentence_overrides is None
    assert p2.edited_text == "这一段是长文本但没有对应标注记录的情况"
    assert p3.speaker_canonical_name == "旁白"
    assert p3.edited_text == "最后一段正文这里是结尾段的内容呀"  # textnorm 剥「」

    # ── DB: tts_edits / routings ──
    edits = (
        db_session.execute(select(TTSEdit).where(TTSEdit.chapter_id == chapter_id)).scalars().all()
    )
    assert len(edits) == 3
    assert all(e.source == "imported" for e in edits)
    assert all(e.version == 1 for e in edits)
    routings = (
        db_session.execute(select(Routing).where(Routing.chapter_id == chapter_id)).scalars().all()
    )
    assert len(routings) == 3
    assert all(r.status == "customer_approved" for r in routings)

    # ── DB: chapter 状态列 + analyzed_json (生产形态) + records 归档 ──
    db_session.expire_all()
    ch = db_session.get(Chapter, chapter_id)
    assert ch.analyze_status == "completed"
    assert ch.annotate_status == "completed"
    assert ch.edit_status == "completed"
    assert ch.route_status == "completed"
    assert ch.synthesize_status == "pending"
    assert ch.quality_status == "pending"
    assert ch.review_status is None
    aj = ch.analyzed_json
    cvm = aj["character_voice_map"]
    assert cvm[0]["canonical_name"] == "罗伯特"
    assert cvm[0]["suggested_voice_id"] == "zm_yunxi"  # Edge → Kokoro 归一
    assert "narrator" in [c["canonical_name"] for c in cvm]  # narrator 注入
    assert "emotion_snapshots" in aj  # 复数键 → BookAnalysisOutput 生产形态
    assert aj["emotion_snapshots"][0]["dominant_emotion"] == "tender"
    arch = ch.annotated_json
    assert arch["source"] == "annotation_import"
    assert len(arch["records"]) == 2

    # ── checkpoint: 文本侧全标, auto-run 直达 synthesize ──
    cp = CheckpointManager(project_id)
    assert cp.is_stage_done("analyze", 2)
    for pi in (1, 2, 3):
        assert cp.is_stage_done("annotate", 2, pi)
        assert cp.is_stage_done("edit", 2, pi)
        assert cp.is_stage_done("audio_director", 2, pi)
        assert cp.is_stage_done("audio_postprocess", 2, pi)
    assert not cp.is_stage_done("synthesize", 2, 1)


@pytest.mark.anyio
async def test_reimport_replaces_and_resets(async_client, db_session):
    """重导入先删后建: 旧段落 / 音频段清零, 陈旧 synthesize checkpoint 重置."""
    project, chapter = _mk_project_chapter(db_session, chapter_index=2, raw_text=None)
    project_id, chapter_id = project.id, chapter.id

    old_para = Paragraph(
        project_id=project_id,
        chapter_id=chapter_id,
        chapter_index=2,
        index=1,
        text="旧段落内容",
        speaker="narrator",
    )
    db_session.add(old_para)
    db_session.flush()
    db_session.add(
        AudioSegment(
            project_id=project_id,
            chapter_id=chapter_id,
            paragraph_id=old_para.id,
            file_path="/tmp/old.wav",
        )
    )
    db_session.commit()
    cp = CheckpointManager(project_id)
    cp.mark_stage_done("synthesize", 2, 1)  # 陈旧标记: 不应错误跳过重合成

    records = [
        _rec(1, "新记录第一段的内容超过十个字符"),
        _rec(2, "新记录第二段的内容超过十个字符"),
    ]
    resp = await _post_import(async_client, project_id, _json_bytes(records))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["previous_paragraphs_removed"] == 1
    assert body["paragraphs_imported"] == 2
    assert body["records_total"] == 2
    assert body["source_mode"] == "records_only"  # chapter.raw_text 缺失

    # 先删后建使 SQLite rowid 复用 (新段 id 又从 1 起); identity map 里的旧段
    # 对象同 PK 命中会遮蔽 DB 行 → 必须先 expire 再查
    db_session.expire_all()
    rows = (
        db_session.execute(select(Paragraph).where(Paragraph.chapter_id == chapter_id))
        .scalars()
        .all()
    )
    assert len(rows) == 2
    assert all(r.text != "旧段落内容" for r in rows)
    segs = (
        db_session.execute(select(AudioSegment).where(AudioSegment.chapter_id == chapter_id))
        .scalars()
        .all()
    )
    assert segs == []
    cp2 = CheckpointManager(project_id)
    assert not cp2.is_stage_done("synthesize", 2, 1)  # reset_chapter 清陈旧标记
    assert cp2.is_stage_done("edit", 2, 2)


@pytest.mark.anyio
async def test_jsonl_import(async_client, db_session):
    """.jsonl 逐行格式: 缺 chapter_index / 缺 analyzed_json 400; 正常导入不动 analyzed_json."""
    project, chapter = _mk_project_chapter(db_session, chapter_index=2, raw_text=None)
    project_id = project.id

    records = [
        _rec(1, "逐行格式第一段的内容超过十个字符"),
        _rec(2, "逐行格式第二段的内容超过十个字符"),
    ]
    blob = _jsonl_bytes(records)

    # 1) .jsonl 无章节归属 → 400
    resp = await _post_import(async_client, project_id, blob, filename="ch02.jsonl")
    assert resp.status_code == 400

    # 2) 有 chapter_index 但章无 analyzed_json (jsonl 不带 book 档案) → 400
    resp = await _post_import(async_client, project_id, blob, filename="ch02.jsonl", chapter_index=2)
    assert resp.status_code == 400

    # 3) 补 analyzed_json 后导入成功; jsonl 路径不重写 analyzed_json (不注入 narrator)
    chapter.analyzed_json = {
        "book_meta": {"language": "zh", "difficulty": "B"},
        "character_voice_map": [
            {"canonical_name": "罗伯特", "suggested_voice_id": "zm_yunxi", "sample_quote": "引用"}
        ],
    }
    db_session.commit()
    resp = await _post_import(async_client, project_id, blob, filename="ch02.jsonl", chapter_index=2)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["analyzed_json_updated"] is False
    assert body["source_mode"] == "records_only"
    assert body["paragraphs_imported"] == 2
    assert body["routing_rows"] == 2
    assert body["tts_edit_rows"] == 2
    for p in body["paragraphs"]:
        assert p["voice_id"]

    db_session.expire_all()
    ch = db_session.get(Chapter, chapter.id)
    names = [c["canonical_name"] for c in ch.analyzed_json["character_voice_map"]]
    assert names == ["罗伯特"]  # 原样保留, 无 narrator 注入
    assert ch.annotate_status == "completed"
    assert ch.synthesize_status == "pending"


@pytest.mark.anyio
async def test_active_run_conflict(async_client, db_session):
    """活跃 auto-run 期间导入 → 409 (先删后建与段落循环竞态)."""
    project, _ = _mk_project_chapter(db_session, chapter_index=2, raw_text=None)
    _active_runs[project.id] = {"status": "running", "mode": "full", "started_at": "now"}

    resp = await _post_import(async_client, project.id, _json_bytes([_rec(1, "并发守卫段内容超过十个字符")]))
    assert resp.status_code == 409
    assert resp.json()["error"]["error_code"] == "CONFLICT"


@pytest.mark.anyio
async def test_bad_requests(async_client, db_session):
    """扩展名 / JSON 解析 / records 缺失 / 项目 / 章节 4xx."""
    project, _ = _mk_project_chapter(db_session, chapter_index=2, raw_text=None)
    pid = project.id

    # 非白名单扩展名
    resp = await _post_import(async_client, pid, b"{}", filename="ch02.txt")
    assert resp.status_code == 400
    # 坏 JSON
    resp = await _post_import(async_client, pid, b"this is not json", filename="ch02.json")
    assert resp.status_code == 400
    # .json 缺 records
    resp = await _post_import(async_client, pid, json.dumps({"chapter_index": 2}).encode())
    assert resp.status_code == 400
    # .jsonl 缺 chapter_index (文件逐行 records 不携带)
    resp = await _post_import(async_client, pid, _jsonl_bytes([_rec(1, "无归属格式段落内容超过十个")]), filename="ch02.jsonl")
    assert resp.status_code == 400
    # 项目不存在
    resp = await _post_import(async_client, 999999, _json_bytes([_rec(1, "项目缺失段内容超过十个字符")]))
    assert resp.status_code == 404
    # 章节不存在 (form chapter_index 覆盖文件内值)
    resp = await _post_import(
        async_client, pid, _json_bytes([_rec(1, "章节缺失段内容超过十个字符")]), chapter_index=99
    )
    assert resp.status_code == 404


@pytest.mark.anyio
async def test_source_modes(async_client, db_session):
    """章节原文双来源: uploaded_file 位置补位 / 配错文件回落 records_only."""
    # (a) 上传配对 source txt → 忠实洞合并 (短标题并入 pending_prefix)
    project_a, chapter_a = _mk_project_chapter(db_session, chapter_index=2, raw_text=None)
    source_txt = "开头标题\n\n甲段原始文本内容超过十个字符\n\n乙段原始文本内容超过十个字符"
    records = [
        _rec(1, "甲段原始文本内容超过十个字符"),
        _rec(2, "乙段原始文本内容超过十个字符"),
    ]
    resp = await _post_import(
        async_client, project_a.id, _json_bytes(records), source_txt=source_txt
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["source_mode"] == "uploaded_file"
    assert body["source_paragraphs"] == 3
    assert body["gap_positions"] == 1
    assert body["paragraphs_imported"] == 2
    rows = (
        db_session.execute(
            select(Paragraph).where(Paragraph.chapter_id == chapter_a.id).order_by(Paragraph.index)
        )
        .scalars()
        .all()
    )
    assert len(rows) == 2
    assert rows[0].text.startswith("开头标题")  # 短段 pending 直连首段
    assert rows[0].text.endswith("甲段原始文本内容超过十个字符")

    # (b) 上传完全无关 txt → 配对校验全不匹配, 回落 records_only + 告警
    project_b, _ = _mk_project_chapter(db_session, chapter_index=2, raw_text=None)
    resp = await _post_import(
        async_client,
        project_b.id,
        _json_bytes(records),
        source_txt="毫无关系的文本内容毫无关系的文本内容毫无关系的文本内容",
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["source_mode"] == "records_only"
    assert body["source_paragraphs"] is None
    assert any("配对文件错误" in w for w in body["warnings"])
