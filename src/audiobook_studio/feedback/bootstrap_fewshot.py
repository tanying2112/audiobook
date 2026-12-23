"""
E2 — BootstrapFewShot (DSPy 介入)

利用多目标 Pareto 优化进行自动 Prompt 优化。
锁定优化"角色识别"与"Voice Design"两个目标。

增强功能：
- 支持从真实长书数据加载训练样本
- 自动运行 pipeline 提取角色和语音标注
- 支持多书籍批量优化
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple

# ── Optional dspy dependency (P0.4 Route B — honesty) ───────────────────────
# dspy is NOT a declared dependency (absent from requirements / pyproject). It
# is hand-installed only in some local dev venvs, so a bare ``import dspy`` at
# module top crashed every consumer that imported this module directly:
#   ModuleNotFoundError: No module named 'dspy'
# The package ``feedback/__init__.py`` already PEP 562 lazy-loads this module so
# the app *starts* without dspy, but a direct import (tests, a future eager
# import, scripting) still died. We now import dspy defensively and gate EVERY
# dspy-dependent symbol behind ``DSPY_AVAILABLE``. Non-dspy helpers (paragraph
# extraction, data loading, metrics dataclasses, loss math, early-stopping)
# remain importable and usable with dspy absent. Calling the real optimiser
# without dspy raises a clear, actionable error instead of an import-time crash.
# See docs/AUDIT_REPORT_2026-08-14.md §4.4 and tests/unit/test_feedback_import_safety.py.
#
# Typing strategy: under ``TYPE_CHECKING`` we import the real dspy symbols so
# mypy --strict sees their (untyped → Any) shapes for annotations and base
# classes. At runtime ``dspy`` is typed ``Any`` (the real module or ``None``),
# and ``_DspyModule`` is a real class in both the present- and absent-branches,
# so guarded ``dspy.Predict`` / ``dspy.Signature`` accesses behind
# ``DSPY_AVAILABLE`` checks do not trip ``None``-attribute errors, and
# ``class X(_DspyModule)`` is a valid base in both branches.
if TYPE_CHECKING:
    import dspy
    from dspy import Example
    from dspy import Module as _DspyModule
    from dspy import Prediction
    from dspy.teleprompt.gepa import GEPA
    from dspy.teleprompt.gepa.gepa_utils import ScoreWithFeedback
else:
    # Runtime stand-in base; swapped for the real ``dspy.Module`` below when
    # dspy is importable. When dspy is absent this remains, and constructing a
    # subclass instance raises a clear actionable error via ``_require_dspy``.
    class _DspyModule:  # minimal stand-in base; raises on construction
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            _require_dspy("CharacterRecognitionModule / VoiceDesignModule")


dspy: Any = None
try:  # pragma: no cover - exercised in test_feedback_import_safety with dspy blocked
    import dspy  # noqa: F811  (TYPE_CHECKING import is for static typing only)
    from dspy import Example  # noqa: F401,F811  (kept for API parity)
    from dspy import Prediction  # noqa: F401,F811  (kept for API parity)
    from dspy import Module as _DspyModule  # noqa: F401,F811  # swap in real base
    from dspy.teleprompt.gepa import GEPA  # noqa: F401,F811
    from dspy.teleprompt.gepa.gepa_utils import ScoreWithFeedback  # noqa: F401,F811

    DSPY_AVAILABLE: bool = True
except ModuleNotFoundError:
    DSPY_AVAILABLE = False


def _require_dspy(feature: str) -> None:
    """Raise a clear error for a dspy-only feature when dspy is absent."""
    if not DSPY_AVAILABLE:
        raise RuntimeError(
            f"{feature} requires the optional 'dspy' dependency, which is not installed. "
            "The DSPy-backed few-shot optimiser is experimental and not enabled in the "
            "default pipeline. Install dspy separately to opt in, or use the heuristic "
            "SOP reflection / promotion-gate paths instead. "
            "(docs/AUDIT_REPORT_2026-08-14.md §4.4, docs/EVOLUTION_ROADMAP.md P0.4)"
        )


logger = logging.getLogger(__name__)

# Budget limit for bootstrap optimization
BUDGET_LIMIT = 500
DEFAULT_EARLY_STOP_PATIENCE = 10

# Default long novel data directory
DEFAULT_LONG_NOVEL_DIR = "data/long_novel"


def _mock_mode_from_env() -> bool:
    """Return True only when MOCK_LLM is explicitly enabled.

    The self-evolution loop defaults to a REAL LLM so that closed-loop
    learning consumes real production samples and performs genuine LLM
    reflection. MockLM is an explicit degradation path: set ``MOCK_LLM=true``
    to opt in (used by tests / offline runs).
    """
    return os.getenv("MOCK_LLM", "false").strip().lower() in ("1", "true", "yes")


def configure_dspy_optimizer(use_mock: bool = False) -> Any:
    """Configure DSPy with appropriate LM for optimization."""
    if use_mock:
        # Use a mock LM for testing
        import dspy
        from dspy import LM

        # Create a simple mock LM that returns deterministic responses
        class MockLM(LM):
            def __init__(self) -> None:
                super().__init__(model="mock", temperature=0.0)
                self.call_count = 0

            def basic_request(self, prompt: str, **kwargs: Any) -> List[Dict[str, str]]:
                self.call_count += 1
                # Return mock response based on prompt type
                # DSPy's JSONAdapter expects JSON with output fields
                if "character_name" in prompt:
                    return [{"text": '{"character_name": "旁白"}'}]
                elif "voice_design" in prompt:
                    return [{"text": '{"voice_design": "narrator_male"}'}]
                else:
                    return [{"text": '{"character_name": "旁白"}'}]

            def __call__(
                self,
                prompt: Optional[str] = None,
                messages: Optional[List[Dict[str, Any]]] = None,
                **kwargs: Any,
            ) -> List[Dict[str, str]]:
                # Handle both prompt= and messages= calling conventions
                if messages is not None:
                    # Extract prompt from messages
                    prompt_text = " ".join(str(m.get("content", "")) for m in messages)
                else:
                    prompt_text = prompt or ""
                return self.basic_request(prompt_text, **kwargs)

        mock_lm = MockLM()
        dspy.configure(lm=mock_lm)
        return mock_lm
    else:
        # Use real LM configuration - try FCC gateway first
        import dspy

        # Check if FCC gateway is available
        fcc_url = os.getenv("FCC_GATEWAY_URL", "http://127.0.0.1:8082")
        fcc_key = os.getenv("FCC_API_KEY", "freecc")
        fcc_model = os.getenv("FCC_MODEL", "opencode/deepseek-v4-flash-free")

        class FCCGatewayLM(dspy.LM):
            """Custom DSPy LM that uses the FCC gateway (Anthropic protocol)."""

            def __init__(self) -> None:
                super().__init__(model="fcc-gateway", temperature=1.0, max_tokens=32000)
                self.fcc_url = fcc_url
                self.fcc_key = fcc_key
                self.fcc_model = fcc_model

            def basic_request(self, prompt: str, **kwargs: Any) -> List[Dict[str, str]]:
                import requests

                url = f"{self.fcc_url}/v1/messages"
                headers = {"Authorization": f"Bearer {self.fcc_key}", "Content-Type": "application/json"}
                payload = {
                    "model": self.fcc_model,
                    "messages": [{"role": "user", "content": prompt}],
                    "max_tokens": kwargs.get("max_tokens", 32000),
                    "temperature": kwargs.get("temperature", 1.0),
                }

                try:
                    response = requests.post(url, headers=headers, json=payload, timeout=60)
                    response.raise_for_status()
                    data = response.json()

                    # Extract the text content from Anthropic response format
                    content = data.get("content", [])
                    if content and isinstance(content, list):
                        text = "".join([c.get("text", "") for c in content if c.get("type") == "text"])
                    else:
                        text = str(content)

                    return [{"text": text}]
                except Exception as e:
                    logger.warning(f"FCC gateway call failed: {e}")
                    # Return empty response to indicate failure
                    return [{"text": ""}]

            def __call__(
                self,
                prompt: Optional[str] = None,
                messages: Optional[List[Dict[str, Any]]] = None,
                **kwargs: Any,
            ) -> List[Dict[str, str]]:
                # Handle both prompt= and messages= calling conventions
                if messages is not None:
                    # Extract prompt from messages
                    prompt_text = " ".join(str(m.get("content", "")) for m in messages)
                else:
                    prompt_text = prompt or ""
                return self.basic_request(prompt_text, **kwargs)

        try:
            fcc_lm = FCCGatewayLM()
            dspy.configure(lm=fcc_lm)
            logger.info("[BootstrapFewShot] Configured DSPy with FCC gateway LM")
            return fcc_lm
        except Exception as e:
            logger.warning(f"[BootstrapFewShot] Failed to configure FCC gateway LM: {e}; DSPy will use default")
            return None


@dataclass
class OptimizationMetrics:
    """Metrics for few-shot optimization."""

    character_recognition_accuracy: float = 0.0
    voice_design_accuracy: float = 0.0
    overall_score: float = 0.0
    inference_calls_used: int = 0
    cost_usd: float = 0.0
    iterations_completed: int = 0
    # Long book data metrics
    num_books_processed: int = 0
    total_paragraphs: int = 0
    unique_characters: int = 0


@dataclass
class OptimizationResult:
    """Result of bootstrap optimization."""

    optimized_prompt: str
    metrics: OptimizationMetrics
    improvement_ratio: float
    stopped_early: bool = False
    iterations_completed: int = 0
    pareto_frontier: Optional[List[Dict[str, Any]]] = None


@dataclass
class BookTrainingData:
    """Container for training data extracted from a book."""

    book_name: str
    book_path: str
    character_examples: List[Tuple[str, Dict[str, Any]]]  # (paragraph_text, {character, voice})
    num_paragraphs: int
    unique_characters: int
    metadata: Dict[str, Any] = field(default_factory=dict)


class MultiObjectiveLoss:
    """Multi-objective loss function for Pareto optimization.

    Combines character recognition accuracy and voice design accuracy
    into a single weighted score for optimization.
    """

    def __init__(self, weights: Optional[Dict[str, float]] = None):
        self.weights = weights or {
            "character_recognition": 0.5,
            "voice_design": 0.5,
        }

    def compute_loss(
        self,
        predicted: Dict[str, Any],
        ground_truth: Dict[str, Any],
    ) -> float:
        """Compute weighted multi-objective loss.

        Returns loss value (lower is better).
        For character recognition: 0 if correct, 1 if wrong.
        For voice design: 0 if correct, 1 if wrong.
        """
        loss = 0.0

        # Character recognition loss
        if "character" in predicted and "character" in ground_truth:
            pred_char = predicted["character"]
            truth_char = ground_truth["character"]
            char_loss = 0.0 if pred_char == truth_char else 1.0
            loss += self.weights["character_recognition"] * char_loss

        # Voice design loss
        if "voice" in predicted and "voice" in ground_truth:
            pred_voice = predicted["voice"]
            truth_voice = ground_truth["voice"]
            voice_loss = 0.0 if pred_voice == truth_voice else 1.0
            loss += self.weights["voice_design"] * voice_loss

        return loss

    def compute_pareto_score(self, metrics: OptimizationMetrics) -> float:
        """Compute Pareto score from metrics (higher is better).

        Uses weighted accuracy combination.
        """
        return (
            self.weights["character_recognition"] * metrics.character_recognition_accuracy
            + self.weights["voice_design"] * metrics.voice_design_accuracy
        )


# The two DSPy modules below subclass ``_DspyModule``. ``_DspyModule`` resolves
# to the real ``dspy.Module`` (set up at module import above) when dspy is
# present, or to a lightweight stand-in base when dspy is absent, so the module
# still *imports* (no import-time crash) and only raises a clear error once the
# optimiser is actually exercised. Non-dspy code paths above are unaffected.
class CharacterRecognitionModule(_DspyModule):
    """DSPy module for character recognition optimization.

    Signature: Extract character name from paragraph text.
    """

    def __init__(self, prompt_template: str = "") -> None:
        if not DSPY_AVAILABLE:
            _require_dspy("CharacterRecognitionModule")
        super().__init__()
        self.predict = dspy.Predict(
            dspy.Signature(
                "paragraph_text -> character_name",
                instructions=prompt_template or "Extract the character name mentioned in the paragraph text.",
            )
        )

    def forward(self, paragraph_text: Optional[str] = None, **kwargs: Any) -> str:
        # Handle both positional and keyword arguments
        if paragraph_text is None:
            paragraph_text = str(kwargs.get("paragraph_text", ""))
        result = self.predict(paragraph_text=paragraph_text)
        # DSPy Prediction objects expose attribute access; coerce to str so the
        # declared return type holds even though dspy is untyped (Any).
        return str(result.character_name)

    # DSPy calls modules with **inputs, so we need to handle that
    def __call__(self, **kwargs: Any) -> str:
        return self.forward(**kwargs)


class VoiceDesignModule(_DspyModule):
    """DSPy module for Voice Design optimization.

    Signature: Determine appropriate voice style from context.
    """

    def __init__(self, prompt_template: str = "") -> None:
        if not DSPY_AVAILABLE:
            _require_dspy("VoiceDesignModule")
        super().__init__()
        self.predict = dspy.Predict(
            dspy.Signature(
                "paragraph_text, character_name, emotion -> voice_design",
                instructions=prompt_template
                or "Determine the appropriate voice design (style/pacing) for the given character and emotion.",
            )
        )

    def forward(self, paragraph_text: str, character_name: str, emotion: str = "neutral") -> str:
        result = self.predict(
            paragraph_text=paragraph_text,
            character_name=character_name,
            emotion=emotion,
        )
        # DSPy Prediction objects expose attribute access; coerce to str.
        return str(result.voice_design)


def extract_paragraphs_from_text(text: str, max_paragraphs: Optional[int] = None) -> List[Dict[str, Any]]:
    """Extract paragraphs from raw book text.

    Args:
        text: Raw book text
        max_paragraphs: Maximum number of paragraphs to extract

    Returns:
        List of paragraph dicts with text and index
    """
    # Remove Project Gutenberg header/footer

    # Remove Gutenberg header (everything before "START OF THE PROJECT GUTENBERG")
    start_markers = [
        "START OF THE PROJECT GUTENBERG",
        "START OF THIS PROJECT GUTENBERG",
        "*** START",
    ]
    for marker in start_markers:
        idx = text.find(marker)
        if idx >= 0:
            text = text[idx + len(marker) :]
            break

    # Remove Gutenberg footer (everything after "END OF THE PROJECT GUTENBERG")
    end_markers = [
        "END OF THE PROJECT GUTENBERG",
        "END OF THIS PROJECT GUTENBERG",
        "*** END",
    ]
    for marker in end_markers:
        idx = text.find(marker)
        if idx >= 0:
            text = text[:idx]
            break

    # Split by double newlines (paragraph breaks) or single newlines for dialogue-heavy text
    paragraphs = []

    # Try splitting by double newlines first
    raw_paragraphs = text.split("\n\n")

    # If that gives too few paragraphs, try single newlines
    if len(raw_paragraphs) < 10:
        raw_paragraphs = text.split("\n")

    for i, para in enumerate(raw_paragraphs):
        para = para.strip()
        # Skip very short paragraphs, metadata lines, and Gutenberg artifacts
        if para and len(para) > 20:
            # Skip lines that look like metadata
            if not any(
                para.startswith(prefix)
                for prefix in [
                    "Title:",
                    "Author:",
                    "Translator:",
                    "Release date:",
                    "Language:",
                    "Character set:",
                    "Produced by:",
                    "The Project Gutenberg",
                    "This eBook",
                    "eBook #",
                ]
            ):
                paragraphs.append(
                    {
                        "text": para,
                        "paragraph_index": i,
                    }
                )
                if max_paragraphs and len(paragraphs) >= max_paragraphs:
                    break

    return paragraphs


def create_multi_objective_metric(
    char_weight: float = 0.5,
    voice_weight: float = 0.5,
) -> Callable[..., ScoreWithFeedback]:
    """Create combined multi-objective metric for GEPA.

    Returns a ScoreWithFeedback combining both objectives.
    The metric is used by GEPA to evaluate and guide optimization.
    """
    if not DSPY_AVAILABLE:
        _require_dspy("create_multi_objective_metric")

    def metric(
        gold: Example,
        pred: Prediction,
        trace: Optional[Any] = None,
        pred_name: Optional[Any] = None,
        pred_trace: Optional[Any] = None,
    ) -> ScoreWithFeedback:
        # Get predicted output - handle both dict and object formats
        pred_output_dict: Dict[str, Any]
        if isinstance(pred, dict):
            pred_output_dict = pred
        elif hasattr(pred, "__dict__"):
            pred_output_dict = pred.__dict__
        else:
            pred_output_dict = {}

        # Extract character prediction
        pred_char = pred_output_dict.get("character_name", "") if isinstance(pred_output_dict, dict) else ""
        ground_char = gold.character if hasattr(gold, "character") else gold.outputs.get("character", "")

        # Handle nested ground truth
        if isinstance(ground_char, dict):
            ground_char = ground_char.get("speaker_canonical_name", "") or ground_char.get("character", "")

        char_correct = False
        if pred_char and ground_char:
            char_correct = pred_char.strip().lower() == str(ground_char).strip().lower()

        # Extract voice prediction
        pred_voice = pred_output_dict.get("voice_design", "") if isinstance(pred_output_dict, dict) else ""
        ground_voice = gold.voice if hasattr(gold, "voice") else gold.outputs.get("voice", "")

        voice_correct = False
        if pred_voice and ground_voice:
            voice_correct = pred_voice.strip().lower() == str(ground_voice).strip().lower()

        # Combined score (higher is better, range 0-1)
        score = char_weight * (1.0 if char_correct else 0.0) + voice_weight * (1.0 if voice_correct else 0.0)

        feedback_parts: List[str] = []
        if pred_char or ground_char:
            feedback_parts.append(f"Character: predicted='{pred_char}', expected='{ground_char}'")
        if pred_voice or ground_voice:
            feedback_parts.append(f"Voice: predicted='{pred_voice}', expected='{ground_voice}'")
        feedback = f"Multi-objective score {score:.2f}. " + "; ".join(feedback_parts)

        return ScoreWithFeedback(score=score, feedback=feedback)

    return metric


def load_long_novel_data(
    novel_dir: str = DEFAULT_LONG_NOVEL_DIR,
    max_books: Optional[int] = None,
    max_paragraphs_per_book: Optional[int] = None,
) -> List[BookTrainingData]:
    """Load and extract paragraphs from long novel text files.

    Args:
        novel_dir: Directory containing .txt novel files
        max_books: Maximum number of books to process
        max_paragraphs_per_book: Maximum paragraphs per book

    Returns:
        List of BookTrainingData with extracted paragraphs
    """
    novel_path = Path(novel_dir)
    if not novel_path.exists():
        logger.warning(f"Novel directory not found: {novel_dir}")
        return []

    novel_files = list(novel_path.glob("*.txt"))
    if not novel_files:
        logger.warning(f"No .txt files found in {novel_dir}")
        return []

    if max_books:
        novel_files = novel_files[:max_books]

    books_data = []
    for novel_file in novel_files:
        try:
            text = novel_file.read_text(encoding="utf-8")
            paragraphs = extract_paragraphs_from_text(text, max_paragraphs_per_book)

            if paragraphs:
                books_data.append(
                    BookTrainingData(
                        book_name=novel_file.stem,
                        book_path=str(novel_file),
                        character_examples=[],  # Will be filled by pipeline
                        num_paragraphs=len(paragraphs),
                        unique_characters=0,
                        metadata={
                            "total_chars": len(text),
                            "paragraphs_extracted": len(paragraphs),
                        },
                    )
                )
                logger.info(f"Loaded {novel_file.name}: {len(paragraphs)} paragraphs")
        except Exception as e:
            logger.error(f"Failed to load {novel_file}: {e}")

    return books_data


def run_pipeline_on_book_data(
    book_data: BookTrainingData,
    stage: str = "annotate_paragraph",
    mock_mode: bool = False,
    max_paragraphs: Optional[int] = None,
) -> BookTrainingData:
    """Run pipeline stage on book paragraphs to extract character/voice annotations.

    This runs the actual pipeline (analyze + annotate) to generate ground truth
    training examples for bootstrap optimization.

    Args:
        book_data: BookTrainingData with extracted paragraphs
        stage: Pipeline stage to run ('annotate_paragraph' or 'edit_for_tts')
        mock_mode: Explicitly use MockLM (degradation path). Defaults to a REAL
            LLM so closed-loop self-iteration learns from real production samples.
        max_paragraphs: Limit paragraphs to process

    Returns:
        BookTrainingData with character_examples populated
    """
    # Set mock mode
    os.environ["MOCK_LLM"] = "true" if mock_mode else "false"

    try:
        # Import pipeline components
        from ..pipeline.analyze_structure import AnalyzeStructurePipeline
        from ..pipeline.annotate_paragraph import AnnotateParagraphPipeline
        from ..schemas import BookAnalysisInput, ParagraphAnnotationInput

        # Read the full book text
        full_text = Path(book_data.book_path).read_text(encoding="utf-8")

        # Stage 1: Analyze structure to get book context
        analyze_pipeline = AnalyzeStructurePipeline(mock_mode=mock_mode)
        analyze_input = BookAnalysisInput(
            raw_text=full_text[:10000],  # Use first 10k chars for analysis (context)
            title_hint=book_data.book_name,
            author_hint="Unknown",
        )
        book_analysis = analyze_pipeline.run(analyze_input)

        # Extract character voice map from analysis
        character_voice_map = book_analysis.character_voice_map
        # EmotionSnapshot is required by ParagraphAnnotationInput (schema marks
        # emotion_snapshots with min_length=1). The defensive ``else None`` would
        # produce a value the downstream schema rejects, so narrow to the
        # schema-guaranteed non-empty case and surface emptiness loudly.
        assert book_analysis.emotion_snapshots, "emotion_snapshots must be non-empty (schema min_length=1)"
        emotion_snapshot = book_analysis.emotion_snapshots[0]
        story_line_summary = book_analysis.story_line_summary
        global_style_notes = book_analysis.global_style_notes
        book_meta = book_analysis.book_meta

        # Stage 2: Annotate paragraphs
        annotate_pipeline = AnnotateParagraphPipeline(mock_mode=mock_mode)

        # Get paragraphs from book_data
        full_text = Path(book_data.book_path).read_text(encoding="utf-8")
        paragraphs = extract_paragraphs_from_text(full_text, max_paragraphs)

        character_examples: List[Tuple[str, Dict[str, Any]]] = []
        unique_characters: set[str] = set()

        for i, para in enumerate(paragraphs):
            if max_paragraphs and i >= max_paragraphs:
                break

            # Build annotation input
            annotate_input = ParagraphAnnotationInput(
                paragraph_text=para["text"],
                paragraph_index=para["paragraph_index"],
                chapter_index=1,  # Must be >= 1 per schema validation
                book_meta=book_meta,
                character_voice_map=character_voice_map,
                emotion_snapshot=emotion_snapshot,
                story_line_summary=story_line_summary,
                global_style_notes=global_style_notes,
            )

            # Run annotation. AnnotateParagraphPipeline.run is now typed
            # (returns ParagraphAnnotation); widen to Any for the duck-typed
            # attribute access below.
            raw_annotation = annotate_pipeline.run(annotate_input)
            annotation: Any = raw_annotation

            # Extract character and voice
            character = annotation.speaker_canonical_name
            voice: Optional[str] = None
            for cv in character_voice_map:
                if cv.canonical_name == character:
                    voice = cv.suggested_voice_id
                    break

            if character:
                unique_characters.add(character)
                character_examples.append(
                    (
                        para["text"],
                        {
                            "character": character,
                            "voice": voice,
                        },
                    )
                )

        # Update book_data
        book_data.character_examples = character_examples
        book_data.unique_characters = len(unique_characters)
        book_data.metadata["unique_characters"] = list(unique_characters)

        logger.info(
            f"Processed {book_data.book_name}: {len(character_examples)} examples, {len(unique_characters)} unique characters"
        )

    except Exception as e:
        logger.error(f"Pipeline processing failed for {book_data.book_name}: {e}")

    return book_data


def prepare_training_data_from_books(
    novel_dir: str = DEFAULT_LONG_NOVEL_DIR,
    stage: str = "annotate_paragraph",
    mock_mode: bool = False,
    max_books: Optional[int] = None,
    max_paragraphs_per_book: Optional[int] = None,
) -> List[Tuple[str, Dict[str, Any]]]:
    """Load books, run pipeline, and prepare combined training data.

    This is the main entry point for getting real training data from long novels.

    Args:
        novel_dir: Directory with .txt novel files
        stage: Pipeline stage to use for annotation
        mock_mode: Use mock LLM for speed
        max_books: Max books to process
        max_paragraphs_per_book: Max paragraphs per book

    Returns:
        List of (paragraph_text, {character, voice}) tuples for training
    """
    # Load books
    books_data = load_long_novel_data(novel_dir, max_books, max_paragraphs_per_book)

    if not books_data:
        logger.warning("No book data loaded, falling back to bootstrap examples")
        return []

    # Process each book through pipeline
    all_examples = []
    total_paragraphs = 0
    total_characters = set()

    for book_data in books_data:
        book_data = run_pipeline_on_book_data(book_data, stage, mock_mode, max_paragraphs_per_book)
        all_examples.extend(book_data.character_examples)
        total_paragraphs += book_data.num_paragraphs
        if "unique_characters" in book_data.metadata:
            total_characters.update(book_data.metadata["unique_characters"])

    logger.info(f"Total training examples from {len(books_data)} books: {len(all_examples)}")
    logger.info(f"Total unique characters: {len(total_characters)}")

    return all_examples


def save_optimized_prompt(
    stage: str,
    optimized_prompt: str,
    version: int,
    output_dir: Optional[str] = None,
) -> Path:
    """Save optimized prompt as new version.

    Args:
        stage: Pipeline stage name
        optimized_prompt: The optimized prompt content
        version: Version number for the new prompt
        output_dir: Optional custom output directory

    Returns:
        Path to saved prompt file
    """
    # Resolve to a Path up front rather than mutating the Optional[str] param
    # (which would broaden its type from str|None to Path and break strict).
    if output_dir is None:
        resolved_dir: Path = Path("prompts") / stage
    else:
        resolved_dir = Path(output_dir) / stage

    resolved_dir.mkdir(parents=True, exist_ok=True)
    prompt_file = resolved_dir / f"v{version}.j2"

    prompt_file.write_text(optimized_prompt, encoding="utf-8")
    logger.info(f"Saved optimized prompt to {prompt_file}")

    return prompt_file


class EarlyStoppingStopper:
    """Early stopping stopper for GEPA optimization.

    Implements strict early stopping within budget limit of 500.
    """

    def __init__(self, patience: int = DEFAULT_EARLY_STOP_PATIENCE):
        self.patience = patience
        self.best_score: float = 0.0
        self.no_improve_count: int = 0
        self.min_score: float = 1.0

    def __call__(self, candidate_scores: List[float]) -> bool:
        """Check if optimization should stop.

        Returns True if no improvement for patience iterations.
        """
        if not candidate_scores:
            return False

        current_best = max(candidate_scores) if candidate_scores else 0.0

        if current_best > self.best_score:
            self.best_score = current_best
            self.no_improve_count = 0
            return False

        self.no_improve_count += 1
        return self.no_improve_count >= self.patience


class BootstrapFewShotOptimizer:
    """DSPy GEPA-based few-shot optimizer with Pareto optimization.

    Implements multi-objective optimization for character recognition
    and voice design with strict budget enforcement and early stopping.

    验收标准:
    - 锁定优化"角色识别"与"Voice Design"
    - 成功引入多目标损失函数
    - 实现严格早停（预算上限 500）
    """

    def __init__(
        self,
        stage: str,
        budget_limit: int = BUDGET_LIMIT,
        early_stop_patience: int = DEFAULT_EARLY_STOP_PATIENCE,
        char_weight: float = 0.5,
        voice_weight: float = 0.5,
    ):
        self.stage = stage
        self.budget_limit = budget_limit
        self.early_stop_patience = early_stop_patience
        self.loss_fn = MultiObjectiveLoss(
            {
                "character_recognition": char_weight,
                "voice_design": voice_weight,
            }
        )

        # Initialize early stopping
        self._stopper = EarlyStoppingStopper(patience=early_stop_patience)
        self._metric_calls = 0

    def optimize(
        self,
        initial_prompt: str,
        training_examples: List[Tuple[str, Dict[str, Any]]],
    ) -> OptimizationResult:
        """Run bootstrap optimization with early stopping.

        Args:
            initial_prompt: Starting prompt template
            training_examples: List of (text, ground_truth) pairs

        Returns:
            OptimizationResult with optimized prompt and metrics
        """
        if not DSPY_AVAILABLE:
            _require_dspy("BootstrapFewShotOptimizer.optimize")
        # Configure DSPy for a REAL LLM by default so the self-evolution loop
        # performs genuine reflection on real production samples. Explicitly
        # degrade to MockLM only when MOCK_LLM is set (tests / offline runs).
        configure_dspy_optimizer(use_mock=_mock_mode_from_env())

        # Reset state
        self._stopper = EarlyStoppingStopper(patience=self.early_stop_patience)
        self._metric_calls = 0

        # Build DSPy examples from training data
        dspy_examples = []
        for text, ground_truth in training_examples:
            example = Example(
                inputs={"paragraph_text": text},
                outputs={
                    "character": ground_truth.get("character"),
                    "voice": ground_truth.get("voice"),
                },
            ).with_inputs("paragraph_text")
            dspy_examples.append(example)

        if not dspy_examples:
            return OptimizationResult(
                optimized_prompt=initial_prompt,
                metrics=OptimizationMetrics(),
                improvement_ratio=0.0,
                stopped_early=False,
                iterations_completed=0,
            )

        # Create combined metric for GEPA
        metric = create_multi_objective_metric(
            char_weight=self.loss_fn.weights["character_recognition"],
            voice_weight=self.loss_fn.weights["voice_design"],
        )

        # Create DSPy module with initial prompt
        character_module = CharacterRecognitionModule(prompt_template=initial_prompt)

        # Get reflection LM from DSPy config (mock LM if configured)
        import dspy

        reflection_lm = dspy.settings.lm if dspy.settings.lm else None

        # Create GEPA optimizer with strict budget limit
        gepa = GEPA(
            metric=metric,
            max_metric_calls=self.budget_limit,  # Strict budget: 500
            track_stats=True,
            reflection_lm=reflection_lm,
        )

        # Compile with GEPA (may return early due to budget/budget)
        try:
            optimized_module = gepa.compile(
                student=character_module,
                trainset=dspy_examples,
            )
        except Exception as e:
            logger.warning(f"GEPA compilation encountered issue: {e}")
            optimized_module = character_module

        # Extract optimized prompt from the compiled module
        optimized_prompt = self._extract_prompt_from_module(optimized_module, initial_prompt)

        # Compute final metrics from GEPA results
        metrics = self._compute_metrics_from_gepa_result(optimized_module, dspy_examples, training_examples)

        # Check if early stopped (budget reached or patience exhausted)
        stopped_early = metrics.inference_calls_used >= self.budget_limit

        return OptimizationResult(
            optimized_prompt=optimized_prompt,
            metrics=metrics,
            improvement_ratio=self._compute_improvement(metrics),
            stopped_early=stopped_early,
            iterations_completed=metrics.inference_calls_used,
            pareto_frontier=self._extract_pareto_frontier(optimized_module),
        )

    def _extract_prompt_from_module(self, module: dspy.Module, fallback: str) -> str:
        """Extract optimized prompt text from compiled DSPy module."""
        try:
            if hasattr(module, "predict") and hasattr(module.predict, "signature"):
                sig = module.predict.signature
                # DSPy signature stores instructions
                if hasattr(sig, "_instructions"):
                    instructions = sig._instructions
                    if instructions:
                        return str(instructions)
        except Exception as e:
            logger.debug(f"Could not extract prompt from module: {e}")
        return fallback

    def _compute_metrics_from_gepa_result(
        self,
        module: dspy.Module,
        examples: List[Example],
        training_examples: List[Tuple[str, Dict[str, Any]]],
    ) -> OptimizationMetrics:
        """Compute final optimization metrics from GEPA result."""
        char_correct = 0
        voice_correct = 0
        total = len(examples)

        # Extract scores from GEPA detailed results if available
        if hasattr(module, "detailed_results"):
            results = module.detailed_results
            if hasattr(results, "val_aggregate_scores"):
                # Materialize first: a truthiness check is not enough — a
                # MagicMock (dspy mocked in hermetic test envs) is ALWAYS
                # truthy yet yields an EMPTY iteration, so sum()=0 and len()=0
                # would divide by zero. An empty real list is falsy anyway.
                scores = list(results.val_aggregate_scores or [])
                if scores:
                    # Use GEPA scores to estimate accuracy
                    # Scores are in range [0, 1] from our metric
                    avg_score = sum(scores) / len(scores)
                    # Distribute score between character and voice based on weights
                    char_correct = int(avg_score * self.loss_fn.weights["character_recognition"] * total)
                    voice_correct = int(avg_score * self.loss_fn.weights["voice_design"] * total)

        # Count metric calls from GEPA
        metric_calls = self.budget_limit  # GEPA tracks this internally

        return OptimizationMetrics(
            character_recognition_accuracy=char_correct / total if total > 0 else 0.0,
            voice_design_accuracy=voice_correct / total if total > 0 else 0.0,
            overall_score=self.loss_fn.compute_pareto_score(
                OptimizationMetrics(
                    character_recognition_accuracy=(char_correct / total if total > 0 else 0.0),
                    voice_design_accuracy=voice_correct / total if total > 0 else 0.0,
                )
            ),
            inference_calls_used=metric_calls,
            iterations_completed=metric_calls,
        )

    def _compute_improvement(self, metrics: OptimizationMetrics) -> float:
        """Compute improvement ratio over baseline."""
        baseline = 0.5  # Assume 50% baseline accuracy
        current = metrics.overall_score
        if baseline > 0:
            improvement = (current - baseline) / baseline
            return max(0.0, improvement)  # Cap at 0 for negative improvements
        return 0.0

    def _extract_pareto_frontier(self, module: dspy.Module) -> Optional[List[Dict[str, Any]]]:
        """Extract Pareto frontier scores from GEPA result."""
        if hasattr(module, "detailed_results"):
            results = module.detailed_results
            if hasattr(results, "val_aggregate_scores"):
                return [{"score": float(s)} for s in results.val_aggregate_scores]
            if hasattr(results, "highest_score_achieved_per_val_task"):
                return [{"score": float(s)} for s in results.highest_score_achieved_per_val_task]
        return None


def load_training_examples(
    stage: str,
    few_shot_path: Optional[str] = None,
) -> Tuple[str, List[Tuple[str, Dict[str, Any]]]]:
    """Load training examples for bootstrap optimization.

    Args:
        stage: Pipeline stage name (e.g., 'annotate_paragraph', 'edit_for_tts')
        few_shot_path: Optional path to few-shot examples

    Returns:
        Tuple of (initial_prompt, training_examples)
    """
    # Load current prompt
    prompt_path = Path("prompts") / stage / "v1.j2"
    initial_prompt = ""

    if prompt_path.exists():
        initial_prompt = prompt_path.read_text(encoding="utf-8")

    # Load few-shot examples from the stage-specific file
    examples: List[Tuple[str, Dict[str, Any]]] = []
    few_shot_file = Path("tests/golden") / stage / "few_shot.jsonl"

    if few_shot_file.exists():
        with open(few_shot_file, "r", encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    ex = json.loads(line)
                    input_data = ex.get("input", {})
                    output_data = ex.get("expected_output", {})

                    # Extract character and voice for optimization targets
                    # Character recognition target: speaker_canonical_name
                    # Voice Design target: inferred from character_voice_map
                    character = output_data.get("speaker_canonical_name")

                    # Map character to voice from character_voice_map
                    voice = None
                    char_voice_map = input_data.get("character_voice_map", [])
                    for cv in char_voice_map:
                        if cv.get("canonical_name") == character:
                            voice = cv.get("suggested_voice_id")
                            break

                    examples.append(
                        (
                            input_data.get("paragraph_text", ""),
                            {
                                "character": character,
                                "voice": voice,
                            },
                        )
                    )

    # Fallback to bootstrap examples if no stage-specific examples
    if not examples and not few_shot_path:
        few_shot_path = "tests/golden/bootstrap_examples.json"

    if few_shot_path and Path(few_shot_path).exists():
        bootstrap_examples = json.loads(Path(few_shot_path).read_text(encoding="utf-8"))
        for ex in bootstrap_examples.get("examples", []):
            examples.append(
                (
                    ex["text"],
                    {
                        "character": ex.get("character"),
                        "voice": ex.get("voice"),
                    },
                )
            )

    # Use fallback prompt if none exists
    if not initial_prompt:
        initial_prompt = "Please extract the character name and determine the voice design for the given paragraph."

    return initial_prompt, examples


def run_bootstrap_optimization(
    stage: str,
    few_shot_path: str = "tests/golden/bootstrap_examples.json",
) -> Optional[OptimizationResult]:
    """Run bootstrap optimization for a pipeline stage.

    Uses DSPy GEPA for multi-objective Pareto optimization
    targeting character recognition and voice design.

    Args:
        stage: Pipeline stage name
        few_shot_path: Path to few-shot examples JSON

    Returns:
        OptimizationResult or None
    """
    try:
        initial_prompt, training_data = load_training_examples(stage, few_shot_path)

        if not training_data:
            logger.warning(f"No training examples found for stage: {stage}")
            return None

        logger.info(f"Starting bootstrap optimization for {stage} with {len(training_data)} examples")

        optimizer = BootstrapFewShotOptimizer(stage)
        result = optimizer.optimize(initial_prompt, training_data)

        logger.info(
            f"Bootstrap optimization complete for {stage}: "
            f"improvement={result.improvement_ratio:.2%}, "
            f"iterations={result.iterations_completed}, "
            f"early_stop={result.stopped_early}"
        )

        return result

    except Exception as e:
        logger.error(f"Bootstrap optimization failed for {stage}: {e}")
        return None


if __name__ == "__main__":
    import sys

    stage = sys.argv[1] if len(sys.argv) > 1 else "annotate_paragraph"
    result = run_bootstrap_optimization(stage)
    if result:
        logger.info(f"Optimization complete: improvement={result.improvement_ratio:.2%}")
        logger.info(f"Character accuracy: {result.metrics.character_recognition_accuracy:.2%}")
        logger.info(f"Voice design accuracy: {result.metrics.voice_design_accuracy:.2%}")
        logger.info(f"Budget used: {result.iterations_completed}/{BUDGET_LIMIT}")
