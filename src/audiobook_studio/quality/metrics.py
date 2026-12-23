"""
Quality Metrics — 硬质检三件套 (DNSMOS + ASR WER + Speaker Sim)

实现真实可用的音频质量检测，为 Issue 1.4 提供核心支持。

三件套：
1. DNSMOS — 语音质量评分 (无需参考音频，MOS 预测)
2. ASR WER — 语音识别字错误率 (转录准确性指标)
3. Speaker Similarity — 跨章节声纹相似度 (声纹一致性指标)

所有实现基于免费/开源模型，支持离线运行 (potato/cloud_hybrid 模式)。
"""

import logging
import os
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

logger = logging.getLogger(__name__)

# Optional imports for speaker embedding
_torch_available = False
_torchaudio_available = False
_transformers_available = False
_speechbrain_available = False
try:
    import torch

    _torch_available = True
    # 版本桥接 (P2.13 路甲): speechbrain>=1.1 调用 torch.amp.custom_fwd(fwd, device_type=, cast_inputs=),
    # 该签名在 torch 2.3 才存在 (从 torch.cuda.amp 提升到顶层 torch.amp 并加 device_type 形参).
    # macos x86_64 + py3.12 pip wheel 上限即 2.2.2, 无 2.3+, 故桥接此 API gap.
    # torch 2.2 的 torch.cuda.amp.custom_fwd 只收 (fwd, cast_inputs), 忽略 device_type (CPU 无 autocast 需求).
    try:
        torch.amp.custom_fwd  # type: ignore[attr-defined]
    except AttributeError:

        def _amp_custom_fwd(fwd=None, *, cast_inputs=None, device_type=None):  # noqa: ARG001
            # device_type 在 CPU 推理路径无意义 (无 autocast), 仅 CUDA 才用;
            # torch 2.2 cuda custom_fwd 不接受 device_type, 故吞掉后转发.
            return torch.cuda.amp.custom_fwd(fwd, cast_inputs=cast_inputs)  # type: ignore[attr-defined]

        torch.amp.custom_fwd = _amp_custom_fwd  # type: ignore[attr-defined]
except ImportError:
    pass
try:
    import torchaudio

    _torchaudio_available = True
except ImportError:
    pass
try:
    import transformers

    _transformers_available = True
except ImportError:
    pass
try:
    import speechbrain
    from speechbrain.inference import EncoderClassifier

    _speechbrain_available = True
except ImportError:
    pass


def _tensor_to_float32_l2norm(t: Any) -> np.ndarray:
    """将 torch tensor 转 float32 ndarray 并 L2 归一化 (余弦相似度所需).

    版本桥接 (P2.13 路甲): torch 2.2.2 针对 numpy 1.x ABI 编译, 当环境装 numpy 2.x
    时 torch tensor 的 .numpy() 触发 `RuntimeError: Numpy is not available`. 免费资源
    上限约束下 macos x86_64+py3.12 同时保留 numpy-2 (Kokoro/pandas/scipy 硬依赖
    numpy>=2) 与 torch-2.2 互操作, 故此处优先走 .numpy() (兼容 path), 失败回退
    .tolist()->np.array (纯 torch C 实现, 不经 numpy C ABI, numpy-2 下仍可跑).
    保留 L2 归一化 (cosine similarity 范围 -1..1).
    """
    cpu = t.squeeze().cpu()
    try:
        emb = cpu.numpy().astype(np.float32)
    except (RuntimeError, AttributeError):
        emb = np.array(cpu.tolist(), dtype=np.float32)
    norm = float(np.linalg.norm(emb)) if emb.size else 0.0
    if norm > 0:
        emb = emb / norm
    return emb


# ════════════════════════════════════════════════════════════════════════════
# 数据模型
# ════════════════════════════════════════════════════════════════════════════


@dataclass
class DNSMOSResult:
    """DNSMOS 质量评分结果."""

    mos_overall: float  # 整体 MOS (1-5)
    mos_sig: float  # 信号质量 MOS (1-5)
    mos_bak: float  # 背景质量 MOS (1-5)
    mos_ovr: float  # 综合 MOS (1-5)
    success: bool
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "mos_overall": self.mos_overall,
            "mos_sig": self.mos_sig,
            "mos_bak": self.mos_bak,
            "mos_ovr": self.mos_ovr,
            "success": self.success,
            "error": self.error,
        }


@dataclass
class UTMOSResult:
    """UTMOS 语音质量评分结果.

    UTMOS (UTokyo-SaruLab System for VoiceMOS Challenge 2022)
    输出单一 MOS 分数 (1-5)，无需参考音频。
    """

    mos: float  # UTMOS MOS 综合评分 (1-5)
    success: bool
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "mos": self.mos,
            "success": self.success,
            "error": self.error,
        }


@dataclass
class ASRResult:
    """ASR 识别结果."""

    text: str
    words: List[Dict[str, Any]]  # 单词级时间戳
    language: str
    confidence: float
    duration_ms: float
    success: bool
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "text": self.text,
            "words": self.words,
            "language": self.language,
            "confidence": self.confidence,
            "duration_ms": self.duration_ms,
            "success": self.success,
            "error": self.error,
        }


@dataclass
class WERResult:
    """WER (Word Error Rate) 计算结果."""

    wer: float  # 字错误率 0-1
    cer: float  # 字符错误率 0-1
    insertions: int
    deletions: int
    substitutions: int
    reference_words: int
    hypothesis_words: int
    success: bool
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "wer": self.wer,
            "cer": self.cer,
            "insertions": self.insertions,
            "deletions": self.deletions,
            "substitutions": self.substitutions,
            "reference_words": self.reference_words,
            "hypothesis_words": self.hypothesis_words,
            "success": self.success,
            "error": self.error,
        }


@dataclass
class SpeakerEmbedding:
    """说话人嵌入向量."""

    embedding: np.ndarray  # 维度: d (通常 192/256/512)
    model_name: str  # 模型名称: ecapa_tdnn, wavlm_large 等
    sample_rate: int  # 采样率要求

    def to_dict(self) -> Dict[str, Any]:
        return {
            "embedding": self.embedding.tolist(),
            "model_name": self.model_name,
            "sample_rate": self.sample_rate,
            "dim": self.embedding.shape[0],
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "SpeakerEmbedding":
        return cls(
            embedding=np.array(data["embedding"], dtype=np.float32),
            model_name=data["model_name"],
            sample_rate=data["sample_rate"],
        )


@dataclass
class SpeakerSimilarityResult:
    """说话人相似度结果."""

    similarity: float  # 余弦相似度 0-1
    threshold: float  # 判定阈值
    is_same_speaker: bool  # 是否判定为同一说话人
    reference_id: str  # 参考音频 ID
    target_id: str  # 目标音频 ID
    success: bool
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "similarity": self.similarity,
            "threshold": self.threshold,
            "is_same_speaker": self.is_same_speaker,
            "reference_id": self.reference_id,
            "target_id": self.target_id,
            "success": self.success,
            "error": self.error,
        }


@dataclass
class QualityCheckResult:
    """质量检查结果 - 四件套综合结果."""

    passed: bool = True
    dnsmos: Optional[DNSMOSResult] = None
    utmos: Optional[UTMOSResult] = None
    wer: Optional[WERResult] = None
    speaker_sim: Optional[SpeakerSimilarityResult] = None
    overall_message: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "passed": self.passed,
            "dnsmos": self.dnsmos.to_dict() if self.dnsmos else None,
            "utmos": self.utmos.to_dict() if self.utmos else None,
            "wer": self.wer.to_dict() if self.wer else None,
            "speaker_sim": self.speaker_sim.to_dict() if self.speaker_sim else None,
            "overall_message": self.overall_message,
        }


# ═══════════════════════════════════════════════════════════════════════════
# 抽象基类
# ═══════════════════════════════════════════════════════════════════════════


class QualityMetric(ABC):
    """质量指标基类."""

    @abstractmethod
    def compute(self, *args: Any, **kwargs: Any) -> Any:
        """计算质量指标."""
        pass

    @abstractmethod
    def get_name(self) -> str:
        """获取指标名称."""
        pass


# ═══════════════════════════════════════════════════════════════════════════
# 1. DNSMOS 实现
# ═══════════════════════════════════════════════════════════════════════════


class DNSMOSMetric(QualityMetric):
    """DNSMOS 语音质量评分.

    使用微软开源的 DNSMOS 模型 (microsoft/DNSMOS 基于 ONNX Runtime)。
    预测三个维度的 MOS 分数：SIG (信号质量)、BAK (背景质量)、OVR (综合质量)。

    参考: https://github.com/microsoft/DNS-Challenge/tree/master/DNSMOS
    模型: https://github.com/microsoft/DNS-Challenge/raw/main/DNSMOS/DNSMOS.onnx

    官方模型要求：
    - 输入采样率: 16kHz
    - 输入格式: 单声道 float32 PCM
    - 帧长: 9.01秒 (或使用分帧处理)
    - 输出: SIG, BAK, OVR 三个分数 (1-5 范围)
    """

    # 官方 DNSMOS P.835 组合模型 (Microsoft DNS Challenge)。
    # 输出 3 个维度分 SIG/BAK/OVR，形状 (N,3)，与本类 _compute_dnsmos 读取方式一致。
    # 原路径 .../raw/main/DNSMOS/DNSMOS.onnx 已 404（仓库重构后该文件移至 DNSMOS/DNSMOS/
    # 目录并更名 sig_bak_ovr.onnx）。免费 CPU 可跑，模型约 1.1MB。
    MODEL_URL = "https://github.com/microsoft/DNS-Challenge/raw/master/DNSMOS/DNSMOS/sig_bak_ovr.onnx"
    MODEL_FILENAME = "dnsmos.onnx"
    DEFAULT_SAMPLE_RATE = 16000
    # DNSMOS 官方模型输入长度: 9.01 秒 = 144160 个采样点
    # 但实际 ONNX 模型接受任意长度输入并内部分帧
    INPUT_LENGTH_SECONDS = 9.01
    INPUT_LENGTH_SAMPLES = int(DEFAULT_SAMPLE_RATE * INPUT_LENGTH_SECONDS)

    def __init__(
        self,
        model_path: Optional[Path] = None,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        use_ort: bool = True,
        mock_mode: bool = False,
        cache_dir: Optional[Path] = None,
    ):
        """
        Args:
            model_path: ONNX 模型路径，None 则自动下载到缓存目录
            sample_rate: 输入音频采样率 (必须 16kHz)
            use_ort: 是否使用 ONNX Runtime (True) 还是 torch (False)
            mock_mode: 测试模式，返回固定分数不加载模型
            cache_dir: 自定义模型缓存目录，默认 ~/.cache/audiobook_studio/models
        """
        self.sample_rate = sample_rate
        self.use_ort = use_ort
        self.mock_mode = mock_mode

        # 确定缓存目录
        if cache_dir is None:
            cache_dir = Path.home() / ".cache" / "audiobook_studio" / "models"
        self.cache_dir = Path(cache_dir)
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
        except (FileNotFoundError, PermissionError):
            # Fallback to temp directory
            import tempfile

            self.cache_dir = Path(tempfile.gettempdir()) / "audiobook_studio" / "models"
            self.cache_dir.mkdir(parents=True, exist_ok=True)

        # 确定模型路径
        if model_path is None:
            self.model_path = self.cache_dir / self.MODEL_FILENAME
        else:
            self.model_path = Path(model_path)

        self._session: Any = None
        self._initialized = False

        # Mock mode 固定返回值 (用于测试和 CI)
        self._mock_scores: Dict[str, float] = {
            "mos_overall": 4.2,
            "mos_sig": 4.1,
            "mos_bak": 4.3,
            "mos_ovr": 4.2,
        }

    def _get_model_url(self) -> str:
        """获取模型下载 URL，支持环境变量覆盖."""
        return os.environ.get("DNSMOS_MODEL_URL", self.MODEL_URL)

    def _ensure_model(self) -> bool:
        """确保模型已下载到缓存目录."""
        if self.model_path.exists():
            logger.debug(f"DNSMOS model already cached at {self.model_path}")
            return True

        model_url = self._get_model_url()
        logger.info(f"Downloading DNSMOS model from {model_url} to {self.model_path}...")
        try:
            import urllib.error
            import urllib.request

            # 设置超时和重试
            req = urllib.request.Request(model_url, headers={"User-Agent": "audiobook-studio/1.0"})
            with urllib.request.urlopen(req, timeout=60) as response:
                with open(self.model_path, "wb") as f:
                    f.write(response.read())

            # 验证文件大小 (官方模型约 2.5MB)
            file_size = self.model_path.stat().st_size
            if file_size < 1_000_000:  # 小于 1MB 可能是下载失败
                logger.error(f"Downloaded model file too small ({file_size} bytes), removing")
                self.model_path.unlink(missing_ok=True)
                return False

            logger.info(f"DNSMOS model downloaded successfully ({file_size:,} bytes)")
            return True
        except urllib.error.HTTPError as e:
            logger.error(f"HTTP error downloading DNSMOS model: {e.code} {e.reason}")
        except urllib.error.URLError as e:
            logger.error(f"URL error downloading DNSMOS model: {e.reason}")
        except Exception as e:
            logger.error(f"Failed to download DNSMOS model: {e}")

        return False

    def _initialize(self) -> None:
        """延迟初始化 ONNX Runtime 会话."""
        if self._initialized:
            return

        if self.mock_mode:
            logger.info("DNSMOS running in mock_mode (no model loaded)")
            self._initialized = True
            return

        if not self._ensure_model():
            raise RuntimeError(
                "DNSMOS model not available. " "Set mock_mode=True for testing, or check network connectivity."
            )

        try:
            import onnxruntime as ort

            # 优化 ONNX Runtime 会话选项
            sess_options = ort.SessionOptions()
            sess_options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            sess_options.intra_op_num_threads = 1
            sess_options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL

            self._session = ort.InferenceSession(
                str(self.model_path),
                sess_options=sess_options,
                providers=["CPUExecutionProvider"],
            )
            self._initialized = True
            logger.info(f"DNSMOS model initialized from {self.model_path}")

            # 验证模型输入输出
            assert self._session is not None  # set by InferenceSession above
            inputs = self._session.get_inputs()
            outputs = self._session.get_outputs()
            logger.debug(f"DNSMOS model inputs: {[i.name for i in inputs]}")
            logger.debug(f"DNSMOS model outputs: {[o.name for o in outputs]}")

        except ImportError:
            raise RuntimeError("onnxruntime not installed. Install with: pip install onnxruntime")
        except Exception as e:
            logger.error(f"Failed to initialize DNSMOS model: {e}")
            raise

    def _preprocess_audio(self, audio_path: Path) -> np.ndarray:
        """预处理音频为 DNSMOS 所需格式 (16kHz 单声道 float32).

        优先用 soundfile 直接读取（已是 16kHz mono float 则无需 ffmpeg）；
        仅当格式不符且 ffmpeg 可用时才回退到 ffmpeg 重采样。这让免费 CPU
        potato 模式在仅装 pip 依赖（soundfile）而系统无 ffmpeg 的机器上也能跑通（红线 #1 主路径真实）。
        """
        # 路径 1：soundfile 直读（无需 ffmpeg）。需要的话做简单的降混+重采样。
        try:
            import soundfile as sf

            audio, sr = sf.read(str(audio_path), dtype="float32", always_2d=False)
            if audio.ndim > 1:
                audio = audio.mean(axis=1)  # 多声道 → 单声道
            if sr != self.sample_rate:
                # 若 numpy 线性重采样够用则用之，避免拉起 ffmpeg；否则落到 ffmpeg 分支
                try:
                    from math import gcd

                    from scipy.signal import resample_poly

                    g = gcd(int(sr), self.sample_rate)
                    audio = resample_poly(audio, self.sample_rate // g, int(sr) // g).astype(np.float32)
                except ImportError:
                    audio = self._resample_via_ffmpeg(audio_path)  # 落到 ffmpeg
            return np.asarray(audio, dtype=np.float32)
        except Exception as e:
            logger.debug(f"soundfile read failed for {audio_path} ({e}); trying ffmpeg")
            return self._resample_via_ffmpeg(audio_path)

    def _resample_via_ffmpeg(self, audio_path: Path) -> np.ndarray:
        """ffmpeg 重采样到 16kHz mono float32 的回退路径。"""
        import asyncio

        from ..utils.async_utils import run_async_safe

        async def _resample() -> np.ndarray:
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-i",
                str(audio_path),
                "-ar",
                str(self.sample_rate),
                "-ac",
                "1",
                "-f",
                "f32le",
                "-acodec",
                "pcm_f32le",
                "-",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await proc.communicate()
            if proc.returncode != 0:
                raise RuntimeError(f"ffmpeg resample failed: {stderr.decode()}")
            return np.frombuffer(stdout, dtype=np.float32)

        return run_async_safe(_resample())

    def _prepare_input_frames(self, audio: np.ndarray) -> np.ndarray:
        """准备 DNSMOS 模型输入帧.

        官方 DNSMOS P.835 组合模型 (sig_bak_ovr.onnx) 接受形状 (N, 144160) 的 rank-2 输入；
        若加载的模型实际期望别的 rank，按其输入声明的维度数自适应填充，避免硬编码 (1,1,T)。
        输入至少 9.01 秒以获得稳定预测；不足则零填充，超长则取中间段。
        """
        target_len = self.INPUT_LENGTH_SAMPLES

        if len(audio) >= target_len:
            # 足够长，取中间段以避免开头/结尾静音影响
            start = (len(audio) - target_len) // 2
            audio = audio[start : start + target_len]
        else:
            # 太短，零填充
            audio = np.pad(audio, (0, target_len - len(audio)), mode="constant")

        audio = audio.astype(np.float32)

        # 按模型实际声明的输入 rank 适配：P.835 组合模型期望 (N, 144160)。
        try:
            expected_rank = len(self._session.get_inputs()[0].shape)
        except (IndexError, AttributeError):
            expected_rank = None

        if expected_rank == 2:
            return audio.reshape(1, -1)  # (1, 144160)
        # 回退：其它 DNSMOS 变体可能期望 (1, 1, T) 或 (1, T, F)
        return audio.reshape(1, 1, -1)

    def _compute_dnsmos(self, audio: np.ndarray) -> Tuple[float, float, float, float]:
        """计算 DNSMOS 分数.

        Returns:
            (mos_overall, mos_sig, mos_bak, mos_ovr)
        """
        if self.mock_mode:
            return (
                self._mock_scores["mos_overall"],
                self._mock_scores["mos_sig"],
                self._mock_scores["mos_bak"],
                self._mock_scores["mos_ovr"],
            )

        # 准备输入
        input_tensor = self._prepare_input_frames(audio)
        input_name = self._session.get_inputs()[0].name

        # ONNX Runtime 推理
        outputs = self._session.run(None, {input_name: input_tensor})
        # 输出形状: (1, 3) -> [SIG, BAK, OVR]
        scores = outputs[0].squeeze()

        # DNSMOS 输出顺序: SIG, BAK, OVR
        mos_sig = float(np.clip(scores[0], 1.0, 5.0))
        mos_bak = float(np.clip(scores[1], 1.0, 5.0))
        mos_ovr = float(np.clip(scores[2], 1.0, 5.0))

        # 整体 MOS 使用三个维度的平均 (参考 DNSMOS 论文)
        mos_overall = (mos_sig + mos_bak + mos_ovr) / 3.0

        return mos_overall, mos_sig, mos_bak, mos_ovr

    def compute(self, audio_path: Path) -> float:
        """计算音频文件的 DNSMOS MOS 分数.

        Args:
            audio_path: 音频文件路径

        Returns:
            MOS 综合评分 (1.0 - 5.0)，失败返回 0.0
        """
        try:
            self._initialize()

            # 预处理音频
            audio = self._preprocess_audio(audio_path)

            # 计算分数
            mos_overall, mos_sig, mos_bak, mos_ovr = self._compute_dnsmos(audio)

            logger.debug(f"DNSMOS: overall={mos_overall:.3f} sig={mos_sig:.3f} bak={mos_bak:.3f} ovr={mos_ovr:.3f}")

            return mos_overall

        except Exception as e:
            logger.error(f"DNSMOS computation failed for {audio_path}: {e}")
            return 0.0

    def compute_detailed(self, audio_path: Path) -> DNSMOSResult:
        """计算详细的 DNSMOS 结果 (包含三个维度).

        Args:
            audio_path: 音频文件路径

        Returns:
            DNSMOSResult 包含四个 MOS 分数
        """
        try:
            self._initialize()

            audio = self._preprocess_audio(audio_path)
            mos_overall, mos_sig, mos_bak, mos_ovr = self._compute_dnsmos(audio)

            return DNSMOSResult(
                mos_overall=mos_overall,
                mos_sig=mos_sig,
                mos_bak=mos_bak,
                mos_ovr=mos_ovr,
                success=True,
            )
        except Exception as e:
            logger.error(f"DNSMOS computation failed for {audio_path}: {e}")
            return DNSMOSResult(
                mos_overall=0.0,
                mos_sig=0.0,
                mos_bak=0.0,
                mos_ovr=0.0,
                success=False,
                error=str(e),
            )

    def get_name(self) -> str:
        return "dnsmos"


# ═══════════════════════════════════════════════════════════════════════════
# 1.5. UTMOS 实现 (真实听感评分)
# ═══════════════════════════════════════════════════════════════════════════
# UTMOS (UTokyo-SaruLab System for VoiceMOS Challenge 2022)
# 免费、无需参考音频、CPU 推理友好、ONNX Runtime 兼容
# 模型来源: https://github.com/tarepan/SpeechMOS
# 论文: "UTMOS: UTokyo-SaruLab System for VoiceMOS Challenge 2022"
# ═══════════════════════════════════════════════════════════════════════════


class UTMOSMetric(QualityMetric):
    """UTMOS 语音质量评分.

    使用 UTokyo-SaruLab 开源的 UTMOS 模型 (VoiceMOS Challenge 2022 冠军)。
    输出单一 MOS 分数 (1-5)，无需参考音频，反映真实听感质量。

    参考: https://github.com/tarepan/SpeechMOS
    论文: "UTMOS: UTokyo-SaruLab System for VoiceMOS Challenge 2022"

    官方模型要求：
    - 输入采样率: 16kHz (模型内部重采样)
    - 输入格式: 单声道 float32 PCM
    - 输出: 单一 MOS 分数 (1-5 范围)
    """

    DEFAULT_SAMPLE_RATE = 16000
    TORCH_HUB_REPO = "tarepan/SpeechMOS:v1.2.0"
    TORCH_HUB_MODEL = "utmos22_strong"

    def __init__(
        self,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        mock_mode: bool = False,
        cache_dir: Optional[Path] = None,
    ):
        """
        Args:
            sample_rate: 输入音频采样率 (内部会重采样到 16kHz)
            mock_mode: 测试模式，返回固定分数不加载模型
            cache_dir: 自定义模型缓存目录，默认 ~/.cache/audiobook_studio/models
        """
        self.sample_rate = sample_rate
        self.mock_mode = mock_mode

        # 确定缓存目录
        if cache_dir is None:
            cache_dir = Path.home() / ".cache" / "audiobook_studio" / "models"
        self.cache_dir = Path(cache_dir)
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
        except (FileNotFoundError, PermissionError):
            import tempfile

            self.cache_dir = Path(tempfile.gettempdir()) / "audiobook_studio" / "models"
            self.cache_dir.mkdir(parents=True, exist_ok=True)

        # torch.hub 缓存目录
        os.environ.setdefault("TORCH_HOME", str(self.cache_dir.parent))

        self._model: Any = None
        self._initialized = False

        # Mock mode 固定返回值 (用于测试和 CI)
        self._mock_score: float = 4.0

    def _initialize(self) -> None:
        """初始化 UTMOS 模型 via torch.hub."""
        if self._initialized:
            return

        if self.mock_mode:
            self._initialized = True
            return

        try:
            import torch

            logger.info(f"Loading UTMOS model via torch.hub from {self.TORCH_HUB_REPO}...")
            self._model = torch.hub.load(
                self.TORCH_HUB_REPO,
                self.TORCH_HUB_MODEL,
                trust_repo=True,
            )
            self._model.eval()
            self._initialized = True
            logger.info("UTMOS model initialized successfully")

        except ImportError:
            raise RuntimeError("torch/torchaudio not installed. Install with: pip install torch torchaudio")
        except Exception as e:
            logger.error(f"Failed to initialize UTMOS model: {e}")
            raise

    def _preprocess_audio(self, audio_path: Path) -> "torch.Tensor":
        """预处理音频为 UTMOS 所需格式 (16kHz 单声道 float32 tensor).

        使用 torchaudio 读取并重采样。
        """
        try:
            import torchaudio

            audio, sr = torchaudio.load(str(audio_path))
            # audio shape: (channels, samples)
            if audio.shape[0] > 1:
                audio = audio.mean(dim=0, keepdim=True)  # 多声道 -> 单声道
            if sr != self.sample_rate:
                resampler = torchaudio.transforms.Resample(sr, self.sample_rate)
                audio = resampler(audio)
            return audio.squeeze(0)  # (samples,)
        except Exception as e:
            logger.debug(f"torchaudio read failed for {audio_path} ({e}); trying ffmpeg fallback")
            return self._resample_via_ffmpeg(audio_path)

    def _resample_via_ffmpeg(self, audio_path: Path) -> "torch.Tensor":
        """ffmpeg 重采样到 16kHz mono float32 的回退路径."""
        import asyncio

        from ..utils.async_utils import run_async_safe  # noqa: E303

        async def _resample() -> np.ndarray:
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-i",
                str(audio_path),
                "-ar",
                str(self.sample_rate),
                "-ac",
                "1",
                "-f",
                "f32le",
                "-acodec",
                "pcm_f32le",
                "-",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await proc.communicate()
            if proc.returncode != 0:
                raise RuntimeError(f"ffmpeg resample failed: {stderr.decode()}")
            return np.frombuffer(stdout, dtype=np.float32)

        return run_async_safe(_resample())

    def _compute_utmos(self, audio: "torch.Tensor") -> float:
        """计算 UTMOS MOS 分数.

        Args:
            audio: 预处理后的音频 tensor (samples,)

        Returns:
            MOS 分数 (1.0 - 5.0)
        """
        if self.mock_mode:
            return self._mock_score

        # UTMOS 推荐至少 1 秒音频以获得稳定预测
        min_samples = self.sample_rate  # 1 second
        if audio.shape[0] < min_samples:
            audio = torch.nn.functional.pad(audio, (0, min_samples - audio.shape[0]), mode="constant")

        # 添加 batch 维度: (1, samples)
        audio = audio.unsqueeze(0)

        with torch.no_grad():
            score = self._model(audio, sr=self.sample_rate)

        # score 是 tensor([mos_value]) 或 tensor([[mos_value]])
        mos = float(score.squeeze().item())
        return float(np.clip(mos, 1.0, 5.0))

    def compute(self, audio_path: Path) -> float:
        """计算音频文件的 UTMOS MOS 分数.

        Args:
            audio_path: 音频文件路径

        Returns:
            MOS 综合评分 (1.0 - 5.0)，失败返回 0.0
        """
        try:
            self._initialize()
            audio = self._preprocess_audio(audio_path)
            score = self._compute_utmos(audio)
            logger.debug(f"UTMOS: {score:.3f}")
            return score
        except Exception as e:
            logger.error(f"UTMOS computation failed for {audio_path}: {e}")
            return 0.0

    def compute_detailed(self, audio_path: Path) -> UTMOSResult:
        """计算详细的 UTMOS 结果.

        Args:
            audio_path: 音频文件路径

        Returns:
            UTMOSResult 包含 MOS 分数
        """
        try:
            self._initialize()
            audio = self._preprocess_audio(audio_path)
            score = self._compute_utmos(audio)
            return UTMOSResult(mos=score, success=True)
        except Exception as e:
            logger.error(f"UTMOS computation failed for {audio_path}: {e}")
            return UTMOSResult(mos=0.0, success=False, error=str(e))

    def get_name(self) -> str:
        return "utmos"


# ════════════════════════════════════════════════════════════════════════════
# 2. ASR WER 实现
# ═══════════════════════════════════════════════════════════════════════════


class ASRBackend(ABC):
    """ASR 后端抽象基类."""

    @abstractmethod
    def transcribe(self, audio_path: Path) -> ASRResult:
        """转录音频."""
        pass

    @abstractmethod
    def get_name(self) -> str:
        """获取后端名称."""
        pass


# 隔离的 FunASR 转写子进程入口。必须以纯文件路径运行（`python -m` 会连带
# 执行包 __init__ 全图——正是导致本机段错误的组合）。见 FunASRBackend docstring。
ASR_PROC_PATH = Path(__file__).resolve().parent / "_asr_proc.py"


class FunASRBackend(ASRBackend):
    """FunASR 后端 (支持 SenseVoice 和 Paraformer).

    支持模型:
    - iic/sensevoice_small / iic/sensevoice_large (多语言: 中/英/日/韩)
    - iic/speech_paraformer-large_asr_nat-zh-cn-16k-common-vocab8404-pytorch (Paraformer-ZH 中文专用)
    - iic/speech_paraformer-large_asr_nat-zh-cn-16k-common-vocab8404-onnx (ONNX 版本)

    Paraformer-ZH 特点:
    - 纯中文识别，准确率高
    - 非自回归，推理快
    - 支持热词、标点预测、时间戳

    裁判选择: SenseVoice-Small 是推荐的中文裁判（真实语料 CER 7.81% vs
    Paraformer-large 的 10.18%，见 FunASR 讨论 #2947；本项目全章复判 13.0%
    vs 21.9%）。Paraformer 保留给显式 model_name 与热词场景。

    进程隔离 (torch 2.2.2 / macOS x86_64): funasr generate 与完整 app 导入图
    （≈5500 模块: torch+onnxruntime+pymupdf+litellm+scipy+pandas+...）共存时必
    SIGSEGV；funasr 单独进程稳定（探针: scratch/roadmap_p0/probe/）。真实转写因此
    全部委托给独立子进程 _asr_proc.py（分块 240s/16k、不走 merge_vad），本进程只
    装配结果；mock 路径不变。
    """

    # 预定义模型映射
    MODEL_ALIASES = {
        "paraformer-zh": "iic/speech_paraformer-large_asr_nat-zh-cn-16k-common-vocab8404-pytorch",
        "paraformer-zh-onnx": "iic/speech_paraformer-large_asr_nat-zh-cn-16k-common-vocab8404-onnx",
        "sensevoice_small": "iic/SenseVoiceSmall",
        "sensevoice_large": "iic/sensevoice_large",
    }

    def __init__(
        self,
        model_name: str = "sensevoice_small",
        device: str = "cpu",
        cache_dir: Optional[Path] = None,
        mock_mode: bool = False,
    ):
        """
        Args:
            model_name: 模型名称或别名 (paraformer-zh, sensevoice_small, 等)
            device: 计算设备 (cpu | cuda)
            cache_dir: 自定义模型缓存目录
            mock_mode: 测试模式，不加载真实模型
        """
        # 解析模型别名
        self.model_name = self.MODEL_ALIASES.get(model_name, model_name)
        self.original_model_name = model_name
        self.device = device
        self.cache_dir = cache_dir
        self.mock_mode = mock_mode
        self._model: Any = None
        self._initialized = False

    def _get_cache_dir(self) -> Path:
        """获取模型缓存目录."""
        if self.cache_dir:
            return Path(self.cache_dir)
        # 默认使用 funasr 默认缓存或自定义目录
        return Path.home() / ".cache" / "audiobook_studio" / "models" / "funasr"

    def _ensure_model_cached(self) -> bool:
        """确保模型已缓存/下载.

        FunASR 的 AutoModel 会自动处理模型下载和缓存，
        但我们可以预先检查和设置缓存目录环境变量。
        """
        cache_dir = self._get_cache_dir()
        cache_dir.mkdir(parents=True, exist_ok=True)

        # 设置 FUNASR_CACHE 环境变量指导 funasr 使用我们的缓存目录
        os.environ.setdefault("FUNASR_CACHE", str(cache_dir))

        # 对于某些模型，可能需要预下载
        # 这里只设置环境，实际下载由 AutoModel 处理
        logger.debug(f"FunASR cache directory: {cache_dir}")
        return True

    def _resample_to_16k(self, audio_path: Path) -> Path:
        """Resample *audio_path* to 16 kHz mono WAV for FunASR/SenseVoice/VAD.

        FunASR's VAD + SenseVoice expect 16 kHz input; feeding 24 kHz audio
        (as in the golden reference set) makes VAD detect no speech and yields
        an empty hypothesis. We resample via ffmpeg to a temp file and return
        that path. On any failure we return the original path (degraded but
        still functional) so scoring degrades gracefully instead of crashing.
        """
        try:
            import soundfile as _sf

            if audio_path.suffix.lower() == ".wav":
                try:
                    if _sf.info(str(audio_path)).samplerate == 16000:
                        return audio_path
                except Exception:
                    pass
            import subprocess
            import tempfile

            cache_dir = self._get_cache_dir()
            fd, tmp_name = tempfile.mkstemp(suffix=".wav", dir=str(cache_dir))
            os.close(fd)
            proc = subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-v",
                    "error",
                    "-i",
                    str(audio_path),
                    "-ar",
                    "16000",
                    "-ac",
                    "1",
                    tmp_name,
                ],
                capture_output=True,
                text=True,
                timeout=120,
            )
            if proc.returncode == 0 and os.path.exists(tmp_name) and os.path.getsize(tmp_name) > 0:
                return Path(tmp_name)
            if os.path.exists(tmp_name):
                os.remove(tmp_name)
        except Exception as e:  # pragma: no cover - defensive
            logger.warning(f"16k resample failed ({e}); using original audio (ASR may degrade)")
        return audio_path

    # 真实转写的分块/词时间戳逻辑已移入隔离子进程 _asr_proc.py（见类 docstring）。
    # 全章 35 min（9×240s 块）在本机约 7–8 min；1800s 超时留足余量。
    ASR_PROC_TIMEOUT_S = 1800

    def _initialize(self) -> None:
        if self._initialized:
            return
        if self.mock_mode:
            logger.info(f"FunASR ({self.original_model_name} -> {self.model_name}) running in mock_mode")
            self._initialized = True
            return
        import importlib.util

        self._ensure_model_cached()
        # importlib.util.find_spec raises ValueError when an entry already sits
        # in sys.modules WITHOUT a __spec__ (e.g. a test-injected fake module
        # via monkeypatch.setitem(sys.modules, "funasr", types.ModuleType(...))).
        # Treat an existing sys.modules entry as "installed" and let the actual
        # import surface any genuine problem instead.
        import sys

        if "funasr" not in sys.modules and importlib.util.find_spec("funasr") is None:
            raise RuntimeError("FunASR not installed. Install with: pip install funasr")
        if not ASR_PROC_PATH.exists():
            raise RuntimeError(f"ASR worker script missing: {ASR_PROC_PATH}")
        self._model = None
        self._initialized = True
        logger.info(f"FunASR ({self.model_name}) initialized via isolated worker process")

    def transcribe(self, audio_path: Path) -> ASRResult:
        if self.mock_mode:
            # Mock 返回固定结果用于测试
            return ASRResult(
                text="这是一段模拟的中文语音识别结果",
                words=[
                    {"word": "这是", "start_ms": 0, "end_ms": 500, "confidence": 0.99},
                    {
                        "word": "一段",
                        "start_ms": 500,
                        "end_ms": 1000,
                        "confidence": 0.98,
                    },
                    {
                        "word": "模拟",
                        "start_ms": 1000,
                        "end_ms": 1500,
                        "confidence": 0.97,
                    },
                    {
                        "word": "的",
                        "start_ms": 1500,
                        "end_ms": 1700,
                        "confidence": 0.99,
                    },
                    {
                        "word": "中文",
                        "start_ms": 1700,
                        "end_ms": 2200,
                        "confidence": 0.96,
                    },
                    {
                        "word": "语音",
                        "start_ms": 2200,
                        "end_ms": 2700,
                        "confidence": 0.95,
                    },
                    {
                        "word": "识别",
                        "start_ms": 2700,
                        "end_ms": 3200,
                        "confidence": 0.94,
                    },
                    {
                        "word": "结果",
                        "start_ms": 3200,
                        "end_ms": 3700,
                        "confidence": 0.93,
                    },
                ],
                language="zh",
                confidence=0.95,
                duration_ms=3700,
                success=True,
            )
        # 真实转写在隔离子进程中执行（见类 docstring 与 _asr_proc.py）。
        self._initialize()
        import json
        import subprocess
        import sys

        def _fail(error: str) -> ASRResult:
            logger.error(f"FunASR transcription failed: {error}")
            return ASRResult(
                text="",
                words=[],
                language="unknown",
                confidence=0.0,
                duration_ms=0,
                success=False,
                error=error,
            )

        try:
            proc = subprocess.run(
                [
                    sys.executable,
                    str(ASR_PROC_PATH),
                    str(audio_path),
                    self.model_name,
                    self.device,
                ],
                capture_output=True,
                text=True,
                timeout=self.ASR_PROC_TIMEOUT_S,
                env={**os.environ, "KMP_DUPLICATE_LIB_OK": "TRUE"},
            )
        except subprocess.TimeoutExpired:
            return _fail(f"ASR worker timeout after {self.ASR_PROC_TIMEOUT_S}s")
        if proc.returncode != 0:
            # rc=139 = SIGSEGV 等硬死：worker 已进程隔离，不再连坐本进程。
            stderr_tail = (proc.stderr or "").strip()[-300:]
            return _fail(f"ASR worker exited rc={proc.returncode}" + (f": {stderr_tail}" if stderr_tail else ""))
        stdout = (proc.stdout or "").strip()
        last_line = stdout.splitlines()[-1] if stdout else ""
        try:
            data = json.loads(last_line)
        except Exception:
            return _fail(f"bad worker output: {last_line[:200]!r}")
        if not data.get("success"):
            return _fail(str(data.get("error", "unknown worker error"))[:500])
        return ASRResult(
            text=data.get("text", ""),
            words=data.get("words", []),
            language=data.get("language", "zh"),
            confidence=float(data.get("confidence", 1.0)),
            duration_ms=int(data.get("duration_ms", 0)),
            success=True,
        )

    def get_name(self) -> str:
        return f"funasr_{self.original_model_name}"


class WhisperBackend(ASRBackend):
    """Whisper (OpenAI) 后端.

    使用 faster-whisper (CTranslate2) 或 openai-whisper。
    支持多语言，CPU/GPU 均可运行。

    模型大小: tiny, base, small, medium, large, large-v2, large-v3
    """

    def __init__(
        self,
        model_size: str = "small",
        device: str = "cpu",
        compute_type: str = "int8",
        use_faster: bool = True,
        cache_dir: Optional[Path] = None,
        mock_mode: bool = False,
    ):
        """
        Args:
            model_size: 模型大小 (tiny, base, small, medium, large, large-v3)
            device: 计算设备 (cpu | cuda)
            compute_type: 计算精度 (int8, int8_float16, float16, float32)
            use_faster: 是否使用 faster-whisper (推荐，更快更省内存)
            cache_dir: 自定义模型缓存目录
            mock_mode: 测试模式，不加载真实模型
        """
        self.model_size = model_size
        self.device = device
        self.compute_type = compute_type
        self.use_faster = use_faster
        self.cache_dir = cache_dir
        self.mock_mode = mock_mode
        self._model: Any = None
        self._initialized = False

    def _get_cache_dir(self) -> Path:
        """获取模型缓存目录."""
        if self.cache_dir:
            return Path(self.cache_dir)
        return Path.home() / ".cache" / "audiobook_studio" / "models" / "whisper"

    def _ensure_model_cached(self) -> bool:
        """确保模型已缓存/下载."""
        cache_dir = self._get_cache_dir()
        cache_dir.mkdir(parents=True, exist_ok=True)
        logger.debug(f"Whisper cache directory: {cache_dir}")
        return True

    def _initialize(self) -> None:
        if self._initialized:
            return
        if self.mock_mode:
            logger.info(f"Whisper ({self.model_size}) running in mock_mode")
            self._initialized = True
            return
        try:
            cache_dir = self._get_cache_dir()
            self._ensure_model_cached()

            if self.use_faster:
                from faster_whisper import WhisperModel

                self._model = WhisperModel(
                    self.model_size,
                    device=self.device,
                    compute_type=self.compute_type,
                    download_root=str(cache_dir),
                )
            else:
                import whisper

                self._model = whisper.load_model(self.model_size, device=self.device, download_root=str(cache_dir))
            self._initialized = True
            logger.info(f"Whisper ({self.model_size}) initialized on {self.device}")
        except ImportError:
            if self.use_faster:
                raise RuntimeError("faster-whisper not installed. pip install faster-whisper")
            else:
                raise RuntimeError("openai-whisper not installed. pip install openai-whisper")
        except Exception as e:
            logger.error(f"Failed to initialize Whisper: {e}")
            raise

    def transcribe(self, audio_path: Path) -> ASRResult:
        if self.mock_mode:
            # Mock 返回固定结果用于测试
            return ASRResult(
                text="This is a mock English transcription result",
                words=[
                    {"word": "This", "start_ms": 0, "end_ms": 300, "confidence": 0.99},
                    {"word": "is", "start_ms": 300, "end_ms": 500, "confidence": 0.98},
                    {"word": "a", "start_ms": 500, "end_ms": 600, "confidence": 0.97},
                    {
                        "word": "mock",
                        "start_ms": 600,
                        "end_ms": 900,
                        "confidence": 0.96,
                    },
                    {
                        "word": "English",
                        "start_ms": 900,
                        "end_ms": 1300,
                        "confidence": 0.95,
                    },
                    {
                        "word": "transcription",
                        "start_ms": 1300,
                        "end_ms": 1800,
                        "confidence": 0.94,
                    },
                    {
                        "word": "result",
                        "start_ms": 1800,
                        "end_ms": 2200,
                        "confidence": 0.93,
                    },
                ],
                language="en",
                confidence=0.95,
                duration_ms=2200,
                success=True,
            )
        self._initialize()
        try:
            if self.use_faster:
                segments, info = self._model.transcribe(
                    str(audio_path),
                    beam_size=5,
                    vad_filter=True,
                )
                text_parts = []
                words = []
                for seg in segments:
                    text_parts.append(seg.text)
                    if hasattr(seg, "words") and seg.words:
                        for w in seg.words:
                            words.append(
                                {
                                    "word": w.word,
                                    "start_ms": int(w.start * 1000),
                                    "end_ms": int(w.end * 1000),
                                    "confidence": w.probability,
                                }
                            )
                text = " ".join(text_parts).strip()
                language = info.language
                duration_ms = info.duration * 1000
            else:

                result = self._model.transcribe(str(audio_path))
                text = result["text"].strip()
                words = []
                language = result.get("language", "unknown")
                duration_ms = 0

            return ASRResult(
                text=text,
                words=words,
                language=language,
                confidence=1.0,
                duration_ms=duration_ms,
                success=True,
            )
        except Exception as e:
            logger.error(f"Whisper transcription failed: {e}")
            return ASRResult(
                text="",
                words=[],
                language="unknown",
                confidence=0.0,
                duration_ms=0,
                success=False,
                error=str(e),
            )

    def get_name(self) -> str:
        return f"whisper_{self.model_size}"


class ASRWerMetric(QualityMetric):
    """ASR WER (Word Error Rate) 质量指标.

    通过 ASR 识别音频，与标准文本对比计算 WER/CER。
    支持多种 ASR 后端: FunASR (Paraformer-ZH, SenseVoice), Whisper (faster-whisper/openai-whisper)。

    使用示例:
        # 简单用法 (返回 float WER)
        metric = ASRWerMetric(backend="funasr", model_name="paraformer-zh")
        wer = metric.compute_wer(audio_path, reference_text)

        # 详细结果
        result = metric.compute(audio_path, reference_text)
        logger.info("WER=%s CER=%s ins=%s del=%s sub=%s",
                     result.wer, result.cer, result.insertions, result.deletions, result.substitutions)

        # 测试模式
        metric = ASRWerMetric(mock_mode=True)
        wer = metric.compute_wer(audio_path, reference_text)  # 返回固定 mock 值
    """

    def __init__(
        self,
        backend: str = "funasr",
        model_name: str = "paraformer-zh",
        device: str = "cpu",
        reference_text: str = "",
        mock_mode: bool = False,
        cache_dir: Optional[Path] = None,
        # Whisper 特定参数
        compute_type: str = "int8",
        use_faster_whisper: bool = True,
    ):
        """
        Args:
            backend: asr 后端类型 (funasr | whisper)
            model_name: 模型名称
                - FunASR: paraformer-zh, paraformer-zh-onnx, sensevoice_small, sensevoice_large
                - Whisper: tiny, base, small, medium, large, large-v2, large-v3
            device: 计算设备 (cpu | cuda)
            reference_text: 参考文本 (用于计算 WER)
            mock_mode: 测试模式，不加载真实模型，返回固定值
            cache_dir: 自定义模型缓存目录
            compute_type: Whisper 计算精度 (int8, int8_float16, float16, float32)
            use_faster_whisper: 是否使用 faster-whisper (推荐)
        """
        self.reference_text = reference_text
        self.mock_mode = mock_mode
        self.cache_dir = cache_dir
        self._device = device
        self._auto_backends: Dict[str, ASRBackend] = {}
        # model_name == "auto" defers backend creation until compute(); every
        # language resolves to SenseVoice-Small, the more accurate zh judge
        # (real-world CER 7.81% vs Paraformer-large 10.18%, FunASR #2947;
        # chapter rejudge 13.0% vs 21.9%). An explicit model name builds the
        # backend eagerly.
        if model_name == "auto":
            self._backend: Optional[ASRBackend] = None
        else:
            self._backend = self._create_backend(backend, model_name, device, compute_type, use_faster_whisper)

    def _create_backend(
        self,
        backend: str,
        model_name: str,
        device: str,
        compute_type: str,
        use_faster: bool,
    ) -> ASRBackend:
        if backend == "funasr":
            return FunASRBackend(
                model_name=model_name,
                device=device,
                cache_dir=self.cache_dir,
                mock_mode=self.mock_mode,
            )
        elif backend == "whisper":
            return WhisperBackend(
                model_size=model_name,
                device=device,
                compute_type=compute_type,
                use_faster=use_faster,
                cache_dir=self.cache_dir,
                mock_mode=self.mock_mode,
            )
        else:
            raise ValueError(f"Unknown ASR backend: {backend}")

    def _resolve_backend(self, language: Optional[str] = None) -> ASRBackend:
        """Return the ASR backend to use for ``language``.

        In ``auto`` mode every language resolves to SenseVoice-Small: on
        real-world zh it is the more accurate judge (CER 7.81% vs
        Paraformer-large's 10.18%, FunASR discussion #2947) and it won our
        own full-chapter rejudge 13.0% vs 21.9%. An explicit ``model_name``
        returns that backend unchanged.
        """
        if self._backend is not None:
            return self._backend
        model = "sensevoice_small"
        if model not in self._auto_backends:
            self._auto_backends[model] = FunASRBackend(
                model_name=model,
                device=self._device,
                cache_dir=self.cache_dir,
                mock_mode=self.mock_mode,
            )
        return self._auto_backends[model]

    def _compute_wer_cer(self, reference: str, hypothesis: str) -> Tuple[float, float, int, int, int, int, int]:
        """计算 WER 和 CER.

        Returns:
            (wer, cer, insertions, deletions, substitutions, ref_words, hyp_words)
        """

        # 中文按字符分词，英文按单词分词
        def tokenize(text: str) -> List[str]:
            # 简单判断：如果包含中文字符则按字符分
            import re

            has_chinese = bool(re.search(r"[一-鿿]", text))
            if has_chinese:
                return list(text.replace(" ", ""))
            else:
                return text.split()

        ref_tokens = tokenize(reference)
        hyp_tokens = tokenize(hypothesis)

        # Levenshtein distance with operation tracking
        n, m = len(ref_tokens), len(hyp_tokens)
        dp = [[0] * (m + 1) for _ in range(n + 1)]
        ops: List[List[Optional[str]]] = [[None] * (m + 1) for _ in range(n + 1)]

        for i in range(n + 1):
            dp[i][0] = i
            ops[i][0] = "del" if i > 0 else None
        for j in range(m + 1):
            dp[0][j] = j
            ops[0][j] = "ins" if j > 0 else None

        for i in range(1, n + 1):
            for j in range(1, m + 1):
                if ref_tokens[i - 1] == hyp_tokens[j - 1]:
                    dp[i][j] = dp[i - 1][j - 1]
                    ops[i][j] = "match"
                else:
                    # substitution
                    sub_cost = dp[i - 1][j - 1] + 1
                    # insertion
                    ins_cost = dp[i][j - 1] + 1
                    # deletion
                    del_cost = dp[i - 1][j] + 1

                    min_cost = min(sub_cost, ins_cost, del_cost)
                    dp[i][j] = min_cost

                    if min_cost == sub_cost:
                        ops[i][j] = "sub"
                    elif min_cost == ins_cost:
                        ops[i][j] = "ins"
                    else:
                        ops[i][j] = "del"

        # Backtrack to count operations
        i, j = n, m
        insertions = deletions = substitutions = 0
        while i > 0 or j > 0:
            op = ops[i][j]
            if op == "match":
                i -= 1
                j -= 1
            elif op == "sub":
                substitutions += 1
                i -= 1
                j -= 1
            elif op == "ins":
                insertions += 1
                j -= 1
            elif op == "del":
                deletions += 1
                i -= 1

        total_ref = n
        total_hyp = m
        wer = (insertions + deletions + substitutions) / max(total_ref, 1)
        cer = dp[n][m] / max(n, 1)

        return wer, cer, insertions, deletions, substitutions, total_ref, total_hyp

    def compute(
        self, audio_path: Path, reference_text: Optional[str] = None, language: Optional[str] = None
    ) -> WERResult:
        """计算音频的 WER (详细结果).

        Args:
            audio_path: 音频文件路径
            reference_text: 参考文本 (覆盖构造时的 reference_text)

        Returns:
            WERResult 包含 wer, cer, insertions, deletions, substitutions 等详细信息
        """
        ref_text = reference_text or self.reference_text
        if not ref_text:
            return WERResult(
                wer=1.0,
                cer=1.0,
                insertions=0,
                deletions=0,
                substitutions=0,
                reference_words=0,
                hypothesis_words=0,
                success=False,
                error="No reference text provided",
            )

        try:
            asr_result = self._resolve_backend(language).transcribe(audio_path)
            if not asr_result.success:
                return WERResult(
                    wer=1.0,
                    cer=1.0,
                    insertions=0,
                    deletions=0,
                    substitutions=0,
                    reference_words=0,
                    hypothesis_words=0,
                    success=False,
                    error=asr_result.error,
                )

            # An empty transcript cannot yield a meaningful WER; report it as a
            # failure (so the scorer records WER as unavailable) rather than
            # fabricating wer=1.0.
            if not asr_result.text or not asr_result.text.strip():
                return WERResult(
                    wer=1.0,
                    cer=1.0,
                    insertions=0,
                    deletions=0,
                    substitutions=0,
                    reference_words=0,
                    hypothesis_words=0,
                    success=False,
                    error="empty hypothesis (ASR produced no transcript)",
                )

            wer, cer, ins, dels, subs, ref_w, hyp_w = self._compute_wer_cer(ref_text, asr_result.text)

            return WERResult(
                wer=wer,
                cer=cer,
                insertions=ins,
                deletions=dels,
                substitutions=subs,
                reference_words=ref_w,
                hypothesis_words=hyp_w,
                success=True,
            )
        except Exception as e:
            logger.error(f"WER computation failed: {e}")
            return WERResult(
                wer=1.0,
                cer=1.0,
                insertions=0,
                deletions=0,
                substitutions=0,
                reference_words=0,
                hypothesis_words=0,
                success=False,
                error=str(e),
            )

    def compute_wer(
        self, audio_path: Path, reference_text: Optional[str] = None, language: Optional[str] = None
    ) -> float:
        """计算音频的 WER (简化版，仅返回 float).

        Args:
            audio_path: 音频文件路径
            reference_text: 参考文本 (覆盖构造时的 reference_text)

        Returns:
            WER 值 (0.0 - 1.0)，失败返回 1.0
        """
        result = self.compute(audio_path, reference_text, language=language)
        return result.wer if result.success else 1.0

    def get_name(self) -> str:
        return f"asr_wer_{self._backend.get_name()}"


# ═══════════════════════════════════════════════════════════════════════════
# 3. Speaker Similarity 实现 (ECAPA-TDNN / WavLM)
# ═══════════════════════════════════════════


class SpeakerEmbeddingBackend(ABC):
    """说话人嵌入提取后端抽象基类."""

    @abstractmethod
    def extract_embedding(self, audio_path: Path) -> SpeakerEmbedding:
        """从音频提取说话人嵌入向量."""
        pass

    @abstractmethod
    def get_name(self) -> str:
        """获取后端名称."""
        pass


class ECAPATDNNBackend(SpeakerEmbeddingBackend):
    """ECAPA-TDNN 说话人嵌入后端 (SpeechBrain).

    基于 SpeechBrain ECAPA-TDNN 模型，输出 192 维嵌入向量。
    模型: speechbrain/spkrec-ecapa-voxceleb
    参考: https://huggingface.co/speechbrain/spkrec-ecapa-voxceleb
    """

    MODEL_SOURCE = "speechbrain/spkrec-ecapa-voxceleb"
    EMBEDDING_DIM = 192
    SAMPLE_RATE = 16000

    def __init__(
        self,
        device: str = "cpu",
        mock_mode: bool = False,
        cache_dir: Optional[Path] = None,
    ):
        """
        Args:
            device: 计算设备 (cpu | cuda)
            mock_mode: 测试模式，返回随机嵌入
            cache_dir: 模型缓存目录
        """
        self.device = device
        self.mock_mode = mock_mode
        self.cache_dir = cache_dir or Path.home() / ".cache" / "audiobook_studio" / "models" / "speechbrain"
        self._model: Any = None
        self._initialized = False

        # 确保缓存目录存在
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    def _initialize(self) -> None:
        """延迟初始化 SpeechBrain ECAPA-TDNN 模型."""
        if self._initialized:
            return
        if self.mock_mode:
            logger.info("ECAPA-TDNN running in mock_mode (no model loaded)")
            self._initialized = True
            return

        try:
            from speechbrain.inference import EncoderClassifier

            # 设置缓存目录环境变量
            os.environ.setdefault("SPEECHBRAIN_CACHE", str(self.cache_dir))

            # 加载预训练 ECAPA-TDNN 模型
            self._model = EncoderClassifier.from_hparams(
                source=self.MODEL_SOURCE,
                run_opts={"device": self.device},
                savedir=str(self.cache_dir / "spkrec-ecapa-voxceleb"),
            )
            self._initialized = True
            logger.info(f"ECAPA-TDNN model loaded on {self.device} from {self.cache_dir}")
        except ImportError:
            raise RuntimeError("SpeechBrain not installed. Install with: pip install speechbrain")
        except Exception as e:
            logger.error(f"Failed to load ECAPA-TDNN model: {e}")
            raise

    def extract_embedding(self, audio_path: Path) -> SpeakerEmbedding:
        """提取 ECAPA-TDNN 嵌入向量.

        Args:
            audio_path: 音频文件路径

        Returns:
            SpeakerEmbedding 包含 192 维嵌入向量
        """
        if self.mock_mode:
            # 返回确定性的模拟嵌入向量 (基于文件名哈希，便于测试复现)
            import hashlib

            seed = int(hashlib.sha256(str(audio_path).encode(), usedforsecurity=False).hexdigest()[:8], 16)
            rng = np.random.RandomState(seed)
            return SpeakerEmbedding(
                embedding=rng.randn(self.EMBEDDING_DIM).astype(np.float32),
                model_name="ecapa_tdnn",
                sample_rate=self.SAMPLE_RATE,
            )

        self._initialize()

        try:
            # 使用 torchaudio 加载音频并重采样到 16kHz
            import torchaudio

            waveform, sample_rate = torchaudio.load(str(audio_path))

            # 转单声道
            if waveform.shape[0] > 1:
                waveform = waveform.mean(dim=0, keepdim=True)

            # 重采样到 16kHz
            if sample_rate != self.SAMPLE_RATE:
                resampler = torchaudio.transforms.Resample(sample_rate, self.SAMPLE_RATE)
                waveform = resampler(waveform)

            # SpeechBrain 需要 (batch, time) 格式
            waveform = waveform.squeeze(0).unsqueeze(0).to(self.device)

            # 提取嵌入向量
            with torch.no_grad():
                embedding = self._model.encode_batch(waveform)
                # embedding shape: (1, 1, 192) -> (192,), L2 归一化
                # P2.13: _tensor_to_float32_l2norm 兼容 numpy-2/torch-2.2.2 gap (.numpy() -> .tolist() 回退)
                embedding = _tensor_to_float32_l2norm(embedding)

            return SpeakerEmbedding(
                embedding=embedding,
                model_name="ecapa_tdnn",
                sample_rate=self.SAMPLE_RATE,
            )

        except Exception as e:
            logger.error(f"ECAPA-TDNN embedding extraction failed for {audio_path}: {e}")
            raise

    def get_name(self) -> str:
        return "ecapa_tdnn"


class WavLMBackend(SpeakerEmbeddingBackend):
    """WavLM 说话人嵌入后端 (Microsoft).

    基于 Microsoft WavLM 模型，输出 256 维嵌入向量 (从最后一层提取)。
    模型: microsoft/wavlm-large (或 wavlm-base-plus)
    参考: https://huggingface.co/microsoft/wavlm-large
    """

    MODEL_ALIASES = {
        "wavlm_large": "microsoft/wavlm-large",
        "wavlm_base_plus": "microsoft/wavlm-base-plus",
        "wavlm_base": "microsoft/wavlm-base",
    }
    EMBEDDING_DIM = 256  # wavlm-large 最后一层维度
    SAMPLE_RATE = 16000

    def __init__(
        self,
        model_name: str = "wavlm_large",
        device: str = "cpu",
        mock_mode: bool = False,
        cache_dir: Optional[Path] = None,
    ):
        """
        Args:
            model_name: 模型别名 (wavlm_large, wavlm_base_plus, wavlm_base)
            device: 计算设备 (cpu | cuda)
            mock_mode: 测试模式，返回随机嵌入
            cache_dir: 模型缓存目录
        """
        self.model_name = self.MODEL_ALIASES.get(model_name, model_name)
        self.original_model_name = model_name
        self.device = device
        self.mock_mode = mock_mode
        self.cache_dir = cache_dir or Path.home() / ".cache" / "audiobook_studio" / "models" / "transformers"
        self._model: Any = None
        self._feature_extractor: Any = None
        self._initialized = False

        # 确保缓存目录存在
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    def _initialize(self) -> None:
        """延迟初始化 WavLM 模型."""
        if self._initialized:
            return
        if self.mock_mode:
            logger.info(f"WavLM ({self.original_model_name} -> {self.model_name}) running in mock_mode")
            self._initialized = True
            return

        try:
            import torch
            from transformers import Wav2Vec2FeatureExtractor, WavLMModel

            # 设置缓存目录
            os.environ.setdefault("TRANSFORMERS_CACHE", str(self.cache_dir))

            # 加载特征提取器和模型
            self._feature_extractor = Wav2Vec2FeatureExtractor.from_pretrained(
                self.model_name, cache_dir=str(self.cache_dir)
            )
            self._model = WavLMModel.from_pretrained(self.model_name, cache_dir=str(self.cache_dir)).to(self.device)
            self._model.eval()

            self._initialized = True
            logger.info(f"WavLM ({self.model_name}) loaded on {self.device} from {self.cache_dir}")
        except ImportError:
            raise RuntimeError(
                "transformers or torch not installed. Install with: pip install transformers torch torchaudio"
            )
        except Exception as e:
            logger.error(f"Failed to load WavLM model: {e}")
            raise

    def extract_embedding(self, audio_path: Path) -> SpeakerEmbedding:
        """提取 WavLM 嵌入向量 (使用最后一层隐藏状态的均值池化).

        Args:
            audio_path: 音频文件路径

        Returns:
            SpeakerEmbedding 包含 256 维嵌入向量
        """
        if self.mock_mode:
            # 返回确定性的模拟嵌入向量
            import hashlib

            seed = int(hashlib.sha256(str(audio_path).encode(), usedforsecurity=False).hexdigest()[:8], 16)
            rng = np.random.RandomState(seed)
            return SpeakerEmbedding(
                embedding=rng.randn(self.EMBEDDING_DIM).astype(np.float32),
                model_name=self.original_model_name,
                sample_rate=self.SAMPLE_RATE,
            )

        self._initialize()

        try:
            import torch
            import torchaudio

            # 加载音频
            waveform, sample_rate = torchaudio.load(str(audio_path))

            # 转单声道
            if waveform.shape[0] > 1:
                waveform = waveform.mean(dim=0, keepdim=True)

            # 重采样到 16kHz
            if sample_rate != self.SAMPLE_RATE:
                resampler = torchaudio.transforms.Resample(sample_rate, self.SAMPLE_RATE)
                waveform = resampler(waveform)

            # 使用特征提取器预处理
            inputs = self._feature_extractor(
                waveform.squeeze(0).numpy(),
                sampling_rate=self.SAMPLE_RATE,
                return_tensors="pt",
                padding=True,
            )
            input_values = inputs.input_values.to(self.device)

            # 提取嵌入向量 (最后一层隐藏状态均值池化)
            with torch.no_grad():
                outputs = self._model(input_values)
                # last_hidden_state: (batch, seq_len, hidden_dim)
                last_hidden = outputs.last_hidden_state
                # 均值池化: (batch, hidden_dim), L2 归一化
                # P2.13: _tensor_to_float32_l2norm 兼容 numpy-2/torch-2.2.2 gap
                embedding = _tensor_to_float32_l2norm(last_hidden.mean(dim=1))

            return SpeakerEmbedding(
                embedding=embedding,
                model_name=self.original_model_name,
                sample_rate=self.SAMPLE_RATE,
            )

        except Exception as e:
            logger.error(f"WavLM embedding extraction failed for {audio_path}: {e}")
            raise

    def get_name(self) -> str:
        return self.original_model_name


class SpeakerSimilarityMetric(QualityMetric):
    """说话人相似度质量指标.

    通过比较目标音频与参考音频的说话人嵌入向量，计算余弦相似度。
    用于跨章节声纹一致性监控 (Issue 1.3)。

    支持的后端:
    - ecapa_tdnn: SpeechBrain ECAPA-TDNN (192维, 推荐, 轻量级)
    - wavlm_large / wavlm_base_plus / wavlm_base: Microsoft WavLM (256维, 更强鲁棒性)

    使用示例:
        # ECAPA-TDNN (默认)
        metric = SpeakerSimilarityMetric(backend="ecapa_tdnn", threshold=0.85)
        result = metric.compute(target_audio, reference_audio=ref_audio)

        # WavLM-Large
        metric = SpeakerSimilarityMetric(backend="wavlm_large", threshold=0.80)
        result = metric.compute(target_audio, reference_id="speaker_001")  # 需先注册

        # 测试模式
        metric = SpeakerSimilarityMetric(mock_mode=True)
        result = metric.compute(target_audio, reference_audio=ref_audio)  # 返回固定值
    """

    def __init__(
        self,
        backend: str = "ecapa_tdnn",
        device: str = "cpu",
        threshold: float = 0.85,
        mock_mode: bool = False,
        cache_dir: Optional[Path] = None,
        # WavLM 特定参数
        wavlm_model: str = "wavlm_large",
    ):
        """
        Args:
            backend: 后端类型 (ecapa_tdnn | wavlm_large | wavlm_base_plus | wavlm_base)
            device: 计算设备 (cpu | cuda)
            threshold: 同一说话人判定阈值 (余弦相似度, 推荐 0.75-0.90)
            mock_mode: 测试模式，不加载真实模型，返回基于文件名哈希的确定性随机值
            cache_dir: 自定义模型缓存目录
            wavlm_model: WavLM 模型别名 (wavlm_large, wavlm_base_plus, wavlm_base)
        """
        self.threshold = threshold
        self.device = device
        self.mock_mode = mock_mode
        self.cache_dir = cache_dir
        self.wavlm_model = wavlm_model
        self._backend = self._create_backend(backend, device)
        self._reference_embeddings: Dict[str, SpeakerEmbedding] = {}

    def _create_backend(self, backend: str, device: str) -> SpeakerEmbeddingBackend:
        """创建指定的后端实例.

        红线A: 不在依赖缺失时静默退化为 mock_data 伪嵌入。当且仅当调用方
        显式传 mock_mode=True 时才走伪嵌入; 依赖缺失且未显式 mock 时, 后端
        以真模型模式构造 (不预加载模型), 首次 extract_embedding -> _initialize
        抛 RuntimeError (依赖 ImportError), 由 compute 捕获返回 success=False,
        上游 orchestrator 据此诚实跳过 (而非伪报同一说话人 success=True)。
        """
        if backend == "ecapa_tdnn":
            # 仅显式 mock_mode 才走伪嵌入; 依赖缺失不禁用诚实降级路径
            return ECAPATDNNBackend(device=device, mock_mode=self.mock_mode, cache_dir=self.cache_dir)
        elif backend in ("wavlm_large", "wavlm_base_plus", "wavlm_base", "wavlm"):
            model_name = backend if backend != "wavlm" else self.wavlm_model
            return WavLMBackend(
                model_name=model_name,
                device=device,
                mock_mode=self.mock_mode,
                cache_dir=self.cache_dir,
            )
        else:
            raise ValueError(f"Unknown speaker embedding backend: {backend}")

    def _cosine_similarity(self, vec_a: List[float], vec_b: List[float]) -> float:
        """计算两个向量的余弦相似度."""
        if not vec_a or not vec_b:
            return 0.0

        # Convert to numpy arrays
        a = np.array(vec_a, dtype=np.float32)
        b = np.array(vec_b, dtype=np.float32)

        # Compute magnitudes
        mag_a = np.sqrt(np.sum(a**2))
        mag_b = np.sqrt(np.sum(b**2))

        if mag_a == 0 or mag_b == 0:
            return 0.0

        # Cosine similarity
        dot = np.sum(a * b)
        sim = dot / (mag_a * mag_b)
        return float(sim)

    def register_reference(self, ref_id: str, audio_path: Path) -> bool:
        """注册参考音频的嵌入向量.

        Returns:
            True if successful, False otherwise.
        """
        try:
            embedding = self._backend.extract_embedding(audio_path)
            self._reference_embeddings[ref_id] = embedding
            return True
        except Exception as e:
            logger.warning(f"Failed to register reference embedding: {e}")
            return False

    def compute(
        self,
        target_audio: Path,
        reference_audio: Optional[Path] = None,
        reference_id: Optional[str] = None,
    ) -> SpeakerSimilarityResult:
        """计算说话人相似度.

        Args:
            target_audio: 目标音频文件
            reference_audio: 参考音频文件 (可选)
            reference_id: 已注册的参考音频 ID (可选)

        Returns:
            SpeakerSimilarityResult
        """
        # 确定参考嵌入
        try:
            if reference_audio is not None:
                ref_embedding = self._backend.extract_embedding(reference_audio)
                ref_id = str(reference_audio)
            elif reference_id is not None and reference_id in self._reference_embeddings:
                ref_embedding = self._reference_embeddings[reference_id]
                ref_id = reference_id
            else:
                return SpeakerSimilarityResult(
                    similarity=0.0,
                    threshold=self.threshold,
                    is_same_speaker=False,
                    reference_id="",
                    target_id=str(target_audio),
                    success=False,
                    error="No reference provided",
                )
        except Exception as e:
            return SpeakerSimilarityResult(
                similarity=0.0,
                threshold=self.threshold,
                is_same_speaker=False,
                reference_id=(str(reference_audio) if reference_audio else (reference_id or "")),
                target_id=str(target_audio),
                success=False,
                error=str(e),
            )

        # 提取目标嵌入
        try:
            target_embedding = self._backend.extract_embedding(target_audio)
        except Exception as e:
            return SpeakerSimilarityResult(
                similarity=0.0,
                threshold=self.threshold,
                is_same_speaker=False,
                reference_id=ref_id,
                target_id=str(target_audio),
                success=False,
                error=str(e),
            )

        # 计算相似度
        sim = self._cosine_similarity(
            ref_embedding.embedding.tolist(),
            target_embedding.embedding.tolist(),
        )

        return SpeakerSimilarityResult(
            similarity=sim,
            threshold=self.threshold,
            is_same_speaker=sim >= self.threshold,
            reference_id=ref_id,
            target_id=str(target_audio),
            success=True,
        )

    def get_name(self) -> str:
        return f"speaker_sim_{self._backend.get_name()}"


class QualityCheckSuite:
    """质量检查套件 - 统一管理三件套检查."""

    def __init__(
        self,
        config: Optional[Dict[str, Any]] = None,
        hardware_profile: Optional[str] = None,
    ):
        """
        Args:
            config: 配置字典，包含:
                - dnsmos_enabled: bool
                - asr_enabled: bool
                - asr_model: str
                - asr_backend: str
                - speaker_similarity_enabled: bool
                - speaker_embed_model: str
                - thresholds: {dnsmos_min, asr_wer_max, speaker_sim_min}
            hardware_profile: 硬件配置 (potato/cloud_hybrid/pro_studio)
        """
        self.config = config or {}
        self.hardware_profile = hardware_profile or "cloud_hybrid"

        # 默认阈值
        self.dnsmos_min = self.config.get("thresholds", {}).get("dnsmos_min", 3.5)
        self.utmos_min = self.config.get("thresholds", {}).get("utmos_min", 3.5)
        self.asr_wer_max = self.config.get("thresholds", {}).get("asr_wer_max", 0.05)
        self.speaker_sim_min = self.config.get("thresholds", {}).get("speaker_sim_min", 0.85)

        # 初始化四件套 (延迟初始化)
        self._dnsmos: Optional[DNSMOSMetric] = None
        self._utmos: Optional[UTMOSMetric] = None
        self._wer: Optional[ASRWerMetric] = None
        self._speaker_sim: Optional[SpeakerSimilarityMetric] = None
        self._initialized = False

    def _initialize(self) -> None:
        """延迟初始化所有组件.

        Each metric is initialized independently — a missing dependency
        (e.g. onnxruntime, funasr, speechbrain) causes only that metric
        to be skipped, not the entire suite.
        """
        if self._initialized:
            return

        # 根据硬件配置决定启用项
        qc_config = self.config.get("quality_check", {})

        # DNSMOS (requires onnxruntime)
        if qc_config.get("dnsmos_enabled", True):
            try:
                self._dnsmos = DNSMOSMetric(mock_mode=qc_config.get("mock_mode", False))
            except Exception as e:
                logger.warning(f"DNSMOS metric disabled (dependency unavailable): {e}")

        # UTMOS (requires onnxruntime)
        if qc_config.get("utmos_enabled", True):
            try:
                self._utmos = UTMOSMetric(mock_mode=qc_config.get("mock_mode", False))
            except Exception as e:
                logger.warning(f"UTMOS metric disabled (dependency unavailable): {e}")

        # ASR WER (requires funasr or faster-whisper)
        if qc_config.get("asr_enabled", True):
            try:
                # Default to the lightweight faster-whisper "tiny" path so the
                # quality gate can run REAL WER on free hardware (audit rec #6).
                # Heavier FunASR/SenseVoice models remain selectable via config.
                asr_model = qc_config.get("asr_model", "tiny")
                asr_backend = qc_config.get("asr_backend", "whisper")
                self._wer = ASRWerMetric(
                    backend=asr_backend,
                    model_name=asr_model,
                    device="cpu" if self.hardware_profile != "pro_studio" else "cuda",
                    mock_mode=qc_config.get("mock_mode", False),
                    cache_dir=(Path(qc_config["cache_dir"]) if qc_config.get("cache_dir") else None),
                    compute_type=qc_config.get("whisper_compute_type", "int8"),
                    use_faster_whisper=qc_config.get("use_faster_whisper", True),
                )
            except Exception as e:
                logger.warning(f"ASR WER metric disabled (dependency unavailable): {e}")

        # Speaker Similarity (requires torch + speechbrain)
        if qc_config.get("speaker_similarity_enabled", True):
            try:
                speaker_model = qc_config.get("speaker_embed_model", "ecapa_tdnn")
                self._speaker_sim = SpeakerSimilarityMetric(
                    backend=speaker_model,
                    device="cpu" if self.hardware_profile != "pro_studio" else "cuda",
                    threshold=self.speaker_sim_min,
                    mock_mode=qc_config.get("mock_mode", False),
                    cache_dir=(Path(qc_config["cache_dir"]) if qc_config.get("cache_dir") else None),
                    wavlm_model=qc_config.get("wavlm_model", "wavlm_large"),
                )
            except Exception as e:
                logger.warning(f"Speaker Similarity metric disabled (dependency unavailable): {e}")

        self._initialized = True

    def check_all(
        self,
        audio_path: Path,
        reference_text: str = "",
        reference_speaker_id: Optional[str] = None,
        reference_speaker_audio: Optional[Path] = None,
        language: Optional[str] = None,
    ) -> QualityCheckResult:
        """执行完整的三件套质量检查.

        Args:
            audio_path: 待检查音频文件
            reference_text: 参考文本 (用于 WER)
            reference_speaker_id: 参考说话人 ID (已注册)
            reference_speaker_audio: 参考说话人音频文件

        Returns:
            QualityCheckResult
        """
        self._initialize()

        result = QualityCheckResult()
        issues = []

        # 1. DNSMOS
        if self._dnsmos and self.config.get("quality_check", {}).get("dnsmos_enabled", True):
            dnsmos_result = self._dnsmos.compute_detailed(audio_path)
            result.dnsmos = dnsmos_result

            if dnsmos_result.success and dnsmos_result.mos_ovr < self.dnsmos_min:
                issues.append(f"DNSMOS overall {dnsmos_result.mos_ovr:.2f} < {self.dnsmos_min}")
            logger.info(
                f"DNSMOS: overall={dnsmos_result.mos_ovr:.2f} sig={dnsmos_result.mos_sig:.2f} bak={dnsmos_result.mos_bak:.2f}"
            )

        # 1.5. UTMOS
        if self._utmos and self.config.get("quality_check", {}).get("utmos_enabled", True):
            utmos_result = self._utmos.compute_detailed(audio_path)
            result.utmos = utmos_result

            if utmos_result.success and utmos_result.mos < self.utmos_min:
                issues.append(f"UTMOS {utmos_result.mos:.2f} < {self.utmos_min}")
            logger.info(f"UTMOS: {utmos_result.mos:.2f}")

        # 2. ASR WER
        if self._wer and self.config.get("quality_check", {}).get("asr_enabled", True):
            wer_result = self._wer.compute(audio_path, reference_text, language=language)
            result.wer = wer_result

            if wer_result.success and wer_result.wer > self.asr_wer_max:
                issues.append(f"ASR WER {wer_result.wer:.2%} > {self.asr_wer_max:.0%}")
            logger.info(f"ASR WER: {wer_result.wer:.2%} ({wer_result.reference_words} ref words)")

        # 3. Speaker Similarity
        if self._speaker_sim and self.config.get("quality_check", {}).get("speaker_similarity_enabled", True):
            sim_result = self._speaker_sim.compute(
                audio_path,
                reference_id=reference_speaker_id,
                reference_audio=reference_speaker_audio,
            )
            result.speaker_sim = sim_result

            if sim_result.success and not sim_result.is_same_speaker:
                issues.append(f"Speaker similarity {sim_result.similarity:.3f} < {self.speaker_sim_min}")
            logger.info(
                f"Speaker Sim: {sim_result.similarity:.3f} (threshold={self.speaker_sim_min}) same={sim_result.is_same_speaker}"
            )

        # 综合判定
        result.passed = len(issues) == 0
        result.overall_message = "All checks passed" if result.passed else f"Failed: {', '.join(issues)}"

        return result

    def register_speaker(self, speaker_id: str, audio_path: Path) -> bool:
        """注册说话人参考音频 (Voice Anchor)."""
        if self._speaker_sim is None:
            return False
        try:
            return self._speaker_sim.register_reference(speaker_id, audio_path)
        except RuntimeError:
            return False


# ═══════════════════════════════════════════════════════════════════════════
# 导出
# ═══════════════════════════════════════════════════════════════════════════

__all__ = [
    # Data models
    "DNSMOSResult",
    "UTMOSResult",
    "ASRResult",
    "WERResult",
    "SpeakerEmbedding",
    "SpeakerSimilarityResult",
    "QualityCheckResult",
    # Metrics
    "DNSMOSMetric",
    "UTMOSMetric",
    "ASRWerMetric",
    "SpeakerSimilarityMetric",
    "QualityCheckSuite",
    # Backends
    "ASRBackend",
    "FunASRBackend",
    "WhisperBackend",
    "SpeakerEmbeddingBackend",
    "ECAPATDNNBackend",
    "WavLMBackend",
]


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    logger.info("Quality Metrics module ready")
    logger.info("Available checks: DNSMOS, UTMOS, ASR WER, Speaker Similarity")
