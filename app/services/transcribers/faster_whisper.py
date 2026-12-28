"""基于 faster-whisper 的本地语音转写后端。

把 UE 上传的 WAV（默认 16kHz / 单声道 / 16bit）转成文本，再送入解析层。
faster-whisper 用 ctranslate2 加速 Whisper，模型默认 ``small``。
延迟取决于设备与录音长度，必须实测；首次使用按需下载，也可指定本地模型目录。

模型实例做进程级懒加载缓存（``_load_model``），避免每次请求重新读权重。
faster-whisper 为延迟导入，核心服务（mock 后端）不依赖 ML 栈。
"""

import io
import logging
from functools import lru_cache

from app.config import get_settings
from app.services.transcribers.base import ASRBackend, TranscriptionError, validate_pcm_wav

logger = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def _load_model():
    """省懒加载 faster-whisper 模型并缓存（进程级单例）。

    返回 ``faster_whisper.WhisperModel``。加载失败抛出的异常由
    调用方包装成 ``TranscriptionError``（对上层呈现 502）。
    """
    from faster_whisper import WhisperModel  # 延迟导入：无需 ML 栈也能跑服务

    settings = get_settings()
    return WhisperModel(
        settings.asr_model,
        device=settings.asr_device,
        compute_type=settings.asr_compute_type,
    )


@lru_cache(maxsize=1)
def _simplifier():
    from opencc import OpenCC

    return OpenCC("t2s")


def preload_model():
    """Load the offline decoder and voice activity detector before accepting turns."""
    from faster_whisper.vad import get_vad_model

    _load_model()
    get_vad_model()


class FasterWhisperTranscriber(ASRBackend):
    """把音频 bytes 转写为文本。空音频直接返回空串，不触发模型加载。"""

    def __init__(self) -> None:
        self.language = get_settings().asr_language

    def transcribe(self, audio: bytes) -> str:
        if not audio:
            return ""

        settings = get_settings()
        validate_pcm_wav(audio, max_bytes=settings.asr_max_audio_bytes,
                         max_seconds=settings.asr_max_audio_seconds)

        try:
            segments, _info = _load_model().transcribe(
                io.BytesIO(audio),
                language=self.language,
                beam_size=1,  # 贪心解码：短指令下比 beam=5 快得多，准确率损失可忽略
                vad_filter=True,  # 过滤静音/尾音，降低误识别
            )
            text = "".join(seg.text for seg in segments).strip()
            if text and self.language == "zh":
                try:
                    return _simplifier().convert(text)
                except ImportError:
                    logger.warning("OpenCC unavailable, returning original Whisper text")
            return text
        except TranscriptionError:
            raise
        except Exception as exc:
            # 透传给上层：模型下载失败、推理异常、解码失败等都归为转写错误 → 502
            logger.warning("faster-whisper transcription failed (%s)", type(exc).__name__)
            raise TranscriptionError("Local ASR is unavailable or could not decode the recording.") from None
