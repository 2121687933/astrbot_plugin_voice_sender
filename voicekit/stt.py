"""语音转文字：收到语音后转写，供 AI 理解。

从原「语音转文字」插件迁移而来，去掉 AstrBot 事件耦合，方便语音发送插件
复用同一套配置、日志和缓存。优先本地 faster-whisper，模型不可用时在
Windows 上退回系统 SAPI 中文识别。
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

DEFAULT_MODEL_DIR_NAME = "faster-whisper-tiny"
DEFAULT_MAX_AUDIO_MB = 15.0


class VoiceTranscriber:
    """把音频文件转成文字；不依赖 AstrBot，方便离线自检。"""

    def __init__(
        self,
        data_dir: str | Path,
        *,
        legacy_data_dir: str | Path | None = None,
        whisper_model_dir: str = "",
        ffmpeg_path: str = "/usr/bin/ffmpeg",
        max_audio_mb: float = DEFAULT_MAX_AUDIO_MB,
        logger=None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.legacy_data_dir = Path(legacy_data_dir) if legacy_data_dir else None
        self.whisper_model_dir = str(whisper_model_dir or "").strip()
        self.ffmpeg_path = str(ffmpeg_path or "/usr/bin/ffmpeg").strip() or "/usr/bin/ffmpeg"
        try:
            self.max_audio_mb = float(max_audio_mb)
        except (TypeError, ValueError):
            self.max_audio_mb = DEFAULT_MAX_AUDIO_MB
        self.log = logger
        self.plugin_dir = Path(__file__).resolve().parent.parent
        self._cache: dict[str, str] = {}
        self._sem = asyncio.Semaphore(1)

    # ------------------------------------------------------------------ 基础

    def _log(self, level: str, message: str) -> None:
        if self.log is None:
            return
        fn = getattr(self.log, level, None) or getattr(self.log, "info", None)
        if callable(fn):
            fn(message)

    @staticmethod
    def normalize_text(text) -> str:
        text = re.sub(r"\s+", " ", str(text or "")).strip()
        text = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", text)
        return text[:500]

    @property
    def model_dir(self) -> Path:
        if self.whisper_model_dir:
            path = Path(self.whisper_model_dir).expanduser()
            if not path.is_absolute():
                path = self.data_dir / path
            return path
        legacy_model = (
            self.legacy_data_dir / DEFAULT_MODEL_DIR_NAME
            if self.legacy_data_dir is not None
            else None
        )
        if legacy_model is not None and legacy_model.exists():
            return legacy_model
        return self.data_dir / DEFAULT_MODEL_DIR_NAME

    def model_ready(self) -> bool:
        """模型文件存在且大小足够时才尝试本地 Whisper。"""
        try:
            model_bin = self.model_dir / "model.bin"
            return model_bin.exists() and model_bin.stat().st_size >= 75_000_000
        except OSError:
            return False

    @staticmethod
    def _creationflags() -> dict:
        if os.name == "nt":
            return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
        return {}

    # ------------------------------------------------------------ 识别实现

    def _sapi_transcribe(self, wav_path: str | Path) -> str:
        """Windows 系统自带的中文听写，Whisper 模型不可用时兜底。"""
        if os.name != "nt":
            return ""
        script = self.plugin_dir / "sapi_stt.ps1"
        if not script.exists():
            return ""
        ps = shutil.which("powershell") or r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
        try:
            template = script.read_text(encoding="utf-8")
            code = template.replace("__WAV_PATH__", str(wav_path).replace("'", "''"))
            run_script = Path(tempfile.gettempdir()) / f"sapi_qqvoice_{int(time.time() * 1000)}.ps1"
            run_script.write_text(code, encoding="utf-8-sig")
            try:
                proc = subprocess.run(
                    [
                        ps,
                        "-NoProfile",
                        "-NonInteractive",
                        "-ExecutionPolicy",
                        "Bypass",
                        "-File",
                        str(run_script),
                    ],
                    capture_output=True,
                    timeout=45,
                    **self._creationflags(),
                )
            finally:
                try:
                    run_script.unlink(missing_ok=True)
                except OSError:
                    pass
            out = proc.stdout.decode("utf-8", "replace").strip().lstrip("\ufeff")
            if not out and proc.stderr:
                self._log("info", f"[语音转文字] SAPI 无结果: {proc.stderr.decode('utf-8', 'replace')[:160]}")
            return re.sub(r"\s+", "", out)
        except Exception as exc:  # noqa: BLE001 - 识别失败不能影响聊天
            self._log("warning", f"[语音转文字] SAPI 识别失败: {exc}")
            return ""

    def _whisper_transcribe(self, wav_path: str | Path) -> str:
        script = self.plugin_dir / "whisper_stt.py"
        if not script.exists():
            return ""
        try:
            env = dict(os.environ)
            env["PYTHONIOENCODING"] = "utf-8"
            proc = subprocess.run(
                [sys.executable, str(script), str(wav_path), str(self.model_dir)],
                capture_output=True,
                timeout=90,
                env=env,
                **self._creationflags(),
            )
            out = proc.stdout.decode("utf-8", "replace").strip()
            if not out and proc.stderr:
                self._log(
                    "info",
                    f"[语音转文字] Whisper 无结果: {proc.stderr.decode('utf-8', 'replace')[:200]}",
                )
            return re.sub(r"\s+", "", out)
        except Exception as exc:  # noqa: BLE001
            self._log("warning", f"[语音转文字] Whisper 识别失败: {exc}")
            return ""

    def _transcribe_sync(self, path: str | Path) -> str:
        try:
            size = Path(path).stat().st_size
            if self.max_audio_mb > 0 and size > self.max_audio_mb * 1024 * 1024:
                self._log("info", "[语音转文字] 音频过大，跳过")
                return ""
        except OSError:
            pass

        ffmpeg = self.ffmpeg_path
        if not Path(ffmpeg).exists():
            ffmpeg = shutil.which("ffmpeg") or ffmpeg
        wav_path = Path(tempfile.gettempdir()) / f"qqvoice_{int(time.time() * 1000)}.wav"
        try:
            subprocess.run(
                [
                    ffmpeg,
                    "-y",
                    "-i",
                    str(path),
                    "-ar",
                    "16000",
                    "-ac",
                    "1",
                    "-f",
                    "wav",
                    str(wav_path),
                ],
                capture_output=True,
                timeout=30,
                **self._creationflags(),
            )
            if not wav_path.exists() or wav_path.stat().st_size < 1000:
                return ""
            text = self._whisper_transcribe(wav_path) if self.model_ready() else ""
            if text:
                return self.normalize_text(text)
            return self.normalize_text(self._sapi_transcribe(wav_path))
        except Exception as exc:  # noqa: BLE001
            self._log("warning", f"[语音转文字] 识别失败: {exc}")
            return ""
        finally:
            try:
                wav_path.unlink(missing_ok=True)
            except OSError:
                pass

    async def transcribe(self, path: str | Path) -> str:
        """异步转写一条语音，带基于文件内容的小缓存和并发限制。"""
        try:
            key = hashlib.md5(Path(path).read_bytes()).hexdigest()
        except OSError:
            key = ""
        if key and key in self._cache:
            return self._cache[key]
        async with self._sem:
            if key and key in self._cache:
                return self._cache[key]
            text = await asyncio.to_thread(self._transcribe_sync, path)
        if key and text:
            self._cache[key] = text
            if len(self._cache) > 50:
                self._cache.pop(next(iter(self._cache)))
        return text
