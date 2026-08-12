# -*- coding: utf-8 -*-
"""
AinaLife IndexTTS 语音合成插件 (KiraAI)

基于 IndexTTS-2.5 的本地语音克隆合成引擎，为 KiraAI 提供两个能力：
  1. 注册自定义 <indextts> 标签：直接用 IndexTTS 合成语音（支持语言/情感/语速属性）
  2. 接管官方 <record> 标签：通过配置 record_mode 切换
       - indextts : 只用 IndexTTS 合成
       - auto     : 优先 IndexTTS，失败自动回退官方 TTS（默认）
       - official : 直接走官方 TTS（等于不接管）

前置条件：本地已部署 index-tts 官方仓库（含 checkpoints 模型与 .venv 依赖）
"""

import asyncio
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

from core.plugin import BasePlugin, register, logger
from core.chat.message_elements import BaseMessageElement, Record, Text
from core.utils.path_utils import get_data_path

try:
    from core.utils.common_utils import text_to_speech as official_text_to_speech
except Exception:  # pragma: no cover
    official_text_to_speech = None


# ---------------------------------------------------------------------------
# 子进程引擎脚本：常驻一个 index-tts 仓库 .venv 内的 python 进程，
# 通过 stdin/stdout JSON 行协议通信，模型只加载一次
# ---------------------------------------------------------------------------
ENGINE_SCRIPT = r"""
import json, os, sys, traceback

tts = None

def reply(rid, payload):
    sys.stdout.write(json.dumps({"id": rid, **payload}, ensure_ascii=False) + "\n")
    sys.stdout.flush()

def main():
    global tts
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            continue
        rid = req.get("id")
        try:
            cmd = req.get("cmd")
            if cmd == "init":
                repo = req["repo_path"]
                if repo not in sys.path:
                    sys.path.insert(0, repo)
                os.chdir(repo)
                from indextts.infer_v2_5 import IndexTTS2
                md = req.get("model_dir", "checkpoints")
                tts = IndexTTS2(
                    cfg_path=os.path.join(repo, md, "config.yaml"),
                    model_dir=os.path.join(repo, md),
                    use_bf16=bool(req.get("use_bf16", True)),
                )
                reply(rid, {"ok": True, "msg": "ready"})
            elif cmd == "synth":
                if tts is None:
                    raise RuntimeError("IndexTTS not initialized")
                kwargs = {
                    "spk_audio_prompt": req["voice"],
                    "text": req["text"],
                    "lang": req.get("lang", "ZH"),
                    "output_path": req["output"],
                    "emo_alpha": float(req.get("emo_alpha", 0.6)),
                    "duration_factor": float(req.get("duration_factor", 1.0)),
                    "verbose": False,
                }
                if req.get("emo_audio"):
                    kwargs["emo_audio_prompt"] = req["emo_audio"]
                if req.get("emo_vector"):
                    parts = [float(x) for x in str(req["emo_vector"]).split(",")]
                    if len(parts) != 8:
                        raise ValueError("emo_vector needs 8 values")
                    kwargs["emo_vector"] = parts
                tts.infer(**kwargs)
                reply(rid, {"ok": True, "output": req["output"]})
            else:
                raise RuntimeError("unknown cmd: %s" % cmd)
        except Exception as e:
            reply(rid, {"ok": False, "error": "%s: %s" % (type(e).__name__, e),
                        "trace": traceback.format_exc()[-1500:]})

if __name__ == "__main__":
    main()
"""


# ---------------------------------------------------------------------------
# IndexTTS 引擎封装
# ---------------------------------------------------------------------------
class IndexTTSEngine:
    def __init__(self):
        self.cfg = {}
        self.proc = None
        self._reader_task = None
        self._out_queue = None
        self._req_id = 0
        self._lock = asyncio.Lock()
        self.temp_dir = get_data_path() / "temp"
        try:
            self.temp_dir.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass

    def update_cfg(self, cfg: dict):
        self.cfg = cfg or {}

    # -- 配置辅助 ----------------------------------------------------------
    def _python_exe(self) -> str:
        exe = str(self.cfg.get("python_exe") or "").strip()
        if exe:
            return exe
        repo = str(self.cfg.get("repo_path") or "")
        if repo:
            win = Path(repo) / ".venv" / "Scripts" / "python.exe"
            if win.is_file():
                return str(win)
            linux = Path(repo) / ".venv" / "bin" / "python"
            if linux.is_file():
                return str(linux)
        logger.warning("IndexTTS: 未在仓库 .venv 找到 python，将使用当前解释器，"
                       "请确认已安装 indextts 依赖（建议显式配置 python_exe）")
        return sys.executable

    def _resolve_voice(self):
        voice = str(self.cfg.get("voice_audio") or "").strip()
        if voice:
            return voice if Path(voice).is_file() else None
        repo = str(self.cfg.get("repo_path") or "")
        example = Path(repo) / "examples" / "voice_01.wav"
        return str(example) if example.is_file() else None

    def _env_ok(self) -> bool:
        repo = str(self.cfg.get("repo_path") or "")
        if not repo or not Path(repo).is_dir():
            logger.warning("IndexTTS: repo_path 未配置或不存在，请填写 index-tts 官方仓库目录")
            return False
        model_dir = str(self.cfg.get("model_dir") or "checkpoints")
        if not Path(repo, model_dir, "config.yaml").is_file():
            logger.warning("IndexTTS: 未在 %s 找到 config.yaml，请确认已下载 IndexTTS-2.5 模型",
                           Path(repo, model_dir))
            return False
        return True

    # -- 子进程管理 --------------------------------------------------------
    async def ensure_started(self) -> bool:
        async with self._lock:
            if self.proc is not None and self.proc.poll() is None:
                return True
            if not self._env_ok():
                return False
            repo = str(self.cfg.get("repo_path"))
            model_dir = str(self.cfg.get("model_dir") or "checkpoints")
            use_bf16 = bool(self.cfg.get("use_bf16", True))
            try:
                self.proc = subprocess.Popen(
                    [self._python_exe(), "-u", "-c", ENGINE_SCRIPT],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    bufsize=1,
                    cwd=repo,
                )
                self._out_queue = asyncio.Queue()
                self._reader_task = asyncio.get_event_loop().create_task(self._read_stdout())
                resp = await self._request({"cmd": "init", "repo_path": repo,
                                            "model_dir": model_dir, "use_bf16": use_bf16},
                                           timeout=600)
                if not resp.get("ok"):
                    raise RuntimeError(resp.get("error", "init failed"))
                logger.info("IndexTTS 引擎已就绪 (repo=%s, bf16=%s)", repo, use_bf16)
                return True
            except Exception as e:
                logger.error("IndexTTS 引擎启动失败: %s", e)
                await self._stop_locked()
                return False

    async def _read_stdout(self):
        while self.proc is not None and self.proc.poll() is None:
            try:
                line = await asyncio.to_thread(self.proc.stdout.readline)
            except Exception:
                break
            if not line:
                break
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except Exception:
                logger.warning("IndexTTS 引擎输出非 JSON: %s", line[:200])
                continue
            if self._out_queue is not None:
                await self._out_queue.put(msg)

    async def _request(self, payload: dict, timeout: int = 300) -> dict:
        if self.proc is None or self.proc.poll() is not None:
            raise RuntimeError("IndexTTS 引擎未运行")
        self._req_id += 1
        rid = self._req_id
        req = {"id": rid, **payload}
        try:
            self.proc.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
            self.proc.stdin.flush()
        except Exception as e:
            raise RuntimeError("IndexTTS 引擎通信失败: %s" % e)

        async def _wait():
            while True:
                msg = await self._out_queue.get()
                if msg.get("id") == rid:
                    return msg

        try:
            return await asyncio.wait_for(_wait(), timeout=timeout)
        except asyncio.TimeoutError:
            raise RuntimeError("IndexTTS 合成超时（%s 秒）" % timeout)

    # -- 合成 --------------------------------------------------------------
    async def synthesize(self, text: str, voice=None, lang=None, emo_audio=None,
                         emo_vector=None, emo_alpha=None, duration_factor=None) -> str:
        text = (text or "").strip()
        if not text:
            raise ValueError("空文本无法合成")
        voice = voice or self._resolve_voice()
        if not voice:
            raise RuntimeError("音色参考音频不存在，请在配置里填写 voice_audio 或确认仓库 examples 目录")

        cfg_lang = str(self.cfg.get("language") or "ZH").upper()
        lang = (lang or cfg_lang).upper()
        emo_audio = (emo_audio or str(self.cfg.get("emotion_audio") or "")).strip()
        emo_vector = (emo_vector or str(self.cfg.get("emotion_vector") or "")).strip()
        alpha = float(emo_alpha if emo_alpha is not None else self.cfg.get("emo_alpha", 0.6))
        dur = float(duration_factor if duration_factor is not None else self.cfg.get("duration_factor", 1.0))

        cache_key = f"{text}|{lang}|{voice}|{emo_audio}|{emo_vector}|{alpha}|{dur}"
        name = f"indextts_{hashlib.md5(cache_key.encode('utf-8')).hexdigest()[:12]}.wav"
        out = self.temp_dir / name
        if out.is_file():
            return str(out)

        async with self._lock:
            if out.is_file():
                return str(out)
            if not await self.ensure_started():
                raise RuntimeError("IndexTTS 环境未就绪，请检查 repo_path / 模型配置")
            resp = await self._request({
                "cmd": "synth",
                "text": text,
                "voice": voice,
                "lang": lang,
                "emo_audio": emo_audio or None,
                "emo_vector": emo_vector or None,
                "emo_alpha": alpha,
                "duration_factor": dur,
                "output": str(out),
            }, timeout=int(self.cfg.get("timeout", 300)))
            if not resp.get("ok"):
                raise RuntimeError(resp.get("error", "synthesis failed"))
        return str(out)

    # -- 停止 --------------------------------------------------------------
    async def stop(self):
        async with self._lock:
            await self._stop_locked()

    async def _stop_locked(self):
        if self._reader_task is not None:
            self._reader_task.cancel()
            try:
                await self._reader_task
            except Exception:
                pass
            self._reader_task = None
        self._out_queue = None
        if self.proc is not None:
            try:
                self.proc.terminate()
                await asyncio.to_thread(self.proc.wait, 5)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
            self.proc = None


# 模块级单例：标签处理函数通过它访问引擎
_engine = IndexTTSEngine()


# ---------------------------------------------------------------------------
# 标签定义
# ---------------------------------------------------------------------------
RECORD_DESC = ("<record>record_text</record> # 用于发送语音，record_text为要发送的语音文本，"
               "不能和其他msg内标签混用，用户给你发语音或者用户要求你发语音时使用"
               "（收到语音消息类似这样：[Record voice_message]）")

INDEXTTS_DESC = ("<indextts lang=\"ZH\" emo_alpha=\"0.6\" duration_factor=\"1.0\">要朗读的文本</indextts> "
                 "# 使用本地 IndexTTS 语音克隆引擎合成语音并发送。可选属性："
                 "lang（ZH/EN/JA/ES/AR，默认使用配置语言）、voice（音色参考音频wav绝对路径，临时换音色）、"
                 "emo_audio（情感参考音频wav绝对路径）、emo_vector（8个情感数值逗号分隔："
                 "happy,angry,sad,afraid,disgusted,melancholic,surprised,calm）、"
                 "emo_alpha（情感强度0.0~1.0）、duration_factor（语速0.5~2.0，小于1偏快大于1偏慢）。"
                 "不能和其他msg内标签混用")


def _record_result(path: str) -> list[BaseMessageElement]:
    return [Record(record=path, name=os.path.basename(path), mime="audio/wav")]


async def _official_tts(ctx, value: str) -> list[BaseMessageElement]:
    """调用官方 TTS provider 合成"""
    try:
        tts_client = ctx.provider_mgr.get_default_tts()
        if not tts_client:
            logger.error("IndexTTS: 官方 TTS 客户端不可用，请在配置中设置默认 TTS 模型")
            return [Text(f"<record>{value}</record>")]
        record = await official_text_to_speech(tts_client, value)
        if record:
            return [record]
        return [Text(f"<record>{value}</record>")]
    except Exception as e:
        logger.error("IndexTTS: 官方 TTS 合成失败: %s", e)
        return [Text(f"<record>{value}</record>")]


class KiraIndexTTSPlugin(BasePlugin):
    """IndexTTS 本地语音克隆合成插件"""

    async def initialize(self):
        _engine.update_cfg(self.plugin_cfg)
        if bool(self.plugin_cfg.get("preload", True)):
            asyncio.get_event_loop().create_task(_engine.ensure_started())

    async def terminate(self):
        await _engine.stop()

    @register.tag(name="record", description=RECORD_DESC)
    async def handle_record(self, value: str, **kwargs) -> list[BaseMessageElement]:
        """接管官方 record 标签"""
        mode = str(self.plugin_cfg.get("record_mode", "auto"))
        if mode == "official":
            return await _official_tts(self.ctx, value)
        try:
            path = await _engine.synthesize(value)
            return _record_result(path)
        except Exception as e:
            logger.error("IndexTTS record 合成失败: %s", e)
            if mode == "auto" and official_text_to_speech is not None:
                return await _official_tts(self.ctx, value)
            return [Text(f"<record>{value}</record>")]

    @register.tag(name="indextts", description=INDEXTTS_DESC)
    async def handle_indextts(self, value: str, **kwargs) -> list[BaseMessageElement]:
        """自定义 IndexTTS 标签"""
        try:
            path = await _engine.synthesize(
                value,
                voice=kwargs.get("voice"),
                lang=kwargs.get("lang"),
                emo_audio=kwargs.get("emo_audio"),
                emo_vector=kwargs.get("emo_vector"),
                emo_alpha=kwargs.get("emo_alpha"),
                duration_factor=kwargs.get("duration_factor"),
            )
            return _record_result(path)
        except Exception as e:
            logger.error("IndexTTS 标签合成失败: %s", e)
            return [Text(f"<indextts>{value}</indextts>")]
