"""Doubao SeedRealtime（Doubao-Seed-Realtime-1.0）WebSocket 客户端 + 离线 mock。

协议依据：火山引擎豆包语音《端到端实时音视频通话（Seed-Realtime）》
（https://docs.volcengine.com/docs/doubao-voice/seedrealtime?lang=zh，2026-11-23 本地完整副本
/tmp/volc-seedrealtime-official-doc-20261123.txt）+《接入必读》。要点（均已按官方文档核准）：

- 纯 JSON 文本帧：一条 WS Text Message 承载一个完整事件，顶层 `type` 路由。
- 鉴权：请求头只带 `X-Api-Key: <API Key>`（单个必选头；API Key 来自控制台 > API Key 管理）。
- 接入地址：默认 `wss://openspeech.bytedance.com/api/v3/realtime`（可用 `SEED_REALTIME_WS_URL` 覆盖）。
- 模型号：`session.model` 固定值 `1.3.0.0`（产品名 Doubao-Seed-Realtime-1.0，仅作展示，不进协议）。
- 输入音频：PCM / 单声道 / 16000Hz / int16 / 小端，20ms 一包（640 字节），Base64 进 `audio`，
  事件 `input_audio_buffer.append`。
- 输出音频：本实现请求 `pcm_s16le` @24000Hz（浏览器可免解码直接建 AudioBuffer 播放），
  Base64 进 `delta`；`voice` 必选（默认 `zh_female_vv_jupiter_bigtts`，可 `SEED_REALTIME_VOICE` 覆盖）。
- 视频（仅 Doubao-Seed-Realtime-1.0）：`session.create` 的 `extension.video` 声明
  `frame_format=JPEG` / `frame_rate=2`；上行事件 `input_image_buffer.append`，Base64 进 `image`，
  帧率 ≤2 FPS（网关限流丢弃超频帧）。
- 客户端状态机（LISTENING/SPEAKING）完全由服务端下行驱动，不据 ASR 本地推断：
  `response.created`→SPEAKING；`response.canceled`/`response.done`→LISTENING；
  收到 `response.canceled` 必须清空播放器缓冲。
- ASR 下行：`conversation.item.input_audio_transcription.{started,delta,completed,failed}`。
- FC：下行 `response.function_call_arguments.done`（items 带 call_id/name/arguments）；
  回传 `conversation.item.create`，`items: [{call_id, role: "tool",
  content: [{type: "input_text", text}]}]`。
- 打断：客户端主动打断发 `response.cancel`；强制判停发 `input_audio_buffer.commit`；
  关麦保活 `input_audio_mute.commit` / 恢复 `input_audio_unmute.commit`；结束 `session.close`。

凭据只从进程环境变量读，**不落盘、不打印**：
  SEED_REALTIME_API_KEY（真链必选）/ SEED_REALTIME_WS_URL（可选，默认官方路径）/
  SEED_REALTIME_MODEL（可选）/ SEED_REALTIME_VOICE（可选）。
  缺凭据时回落离线 mock（明确标 mode=mock，不冒充真链）；`SEED_REALTIME_MOCK=1` 显式强制 mock。
  本模块不读 ~/.zshrc、不读 DSH 私有 key。
"""
from __future__ import annotations

import base64
import json
import os
import re
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.dont_write_bytecode = True

# 环境变量名（只读名字，值不打印）。真实端点 URL 官方文档已固定，默认写死官方路径，
# 仍允许 SEED_REALTIME_WS_URL 覆盖；不再要求外部注入地址。
SEED_ENV = {
    "api_key": "SEED_REALTIME_API_KEY",
    "ws_url": "SEED_REALTIME_WS_URL",
    "model": "SEED_REALTIME_MODEL",
    "voice": "SEED_REALTIME_VOICE",
    "mock": "SEED_REALTIME_MOCK",
}

# 协议固定值（来自官方 Seed-Realtime 文档）。
DEFAULT_MODEL = "1.3.0.0"                            # session.model 固定值
MODEL_NAME = "Doubao-Seed-Realtime-1.0"             # 产品名，仅供展示
DEFAULT_WS_URL = "wss://openspeech.bytedance.com/api/v3/realtime"
DEFAULT_VOICE = "zh_female_vv_jupiter_bigtts"       # 官方示例音色，可 SEED_REALTIME_VOICE 覆盖
DEFAULT_INPUT_RATE = 16000                           # 16k 单声道 int16
DEFAULT_OUTPUT_RATE = 24000                          # 输出采样率固定 24000
OUTPUT_FORMAT = "pcm_s16le"                          # 16-bit 小端 PCM：浏览器可直接建 AudioBuffer 播放
FRAME_BYTES = 640                                    # 20ms @16k/int16（2 字节 * 320 样本）
VIDEO_EVENT_TYPE = "input_image_buffer.append"       # 官方事件名（视频帧/图片上行）
VIDEO_FRAME_FORMAT = "JPEG"
VIDEO_FRAME_RATE = 2

# 模拟工具：**无副作用**（只回传固定文本/解释），只为跑通「调用 → 回传 → 解释」这条通路。
# 不接旧 Agent、不接真实工具、不碰记忆/任务。真链联调时声明与回传同一套 JSON Schema 语义。
MOCK_TOOLS = [
    {
        "type": "function",
        "name": "demo_echo",
        "description": "无副作用的演示工具：把收到的文本原样回传，用于验证 Function Calling 通路。",
        "parameters": {"type": "object", "properties": {"text": {"type": "string"}},
                       "required": ["text"]},
    },
    {
        "type": "function",
        "name": "demo_describe_scene",
        "description": "无副作用的演示工具：返回一句对当前画面的占位描述（不读取真实画面）。",
        "parameters": {"type": "object", "properties": {"note": {"type": "string"}},
                       "required": []},
    },
]


def credentials() -> dict:
    """从进程环境读 SeedRealtime 配置；返回给内部建连用（含 api_key 值，**绝不打印**）。"""
    return {key: (os.environ.get(name) or "").strip()
            for key, name in SEED_ENV.items() if key != "mock"}


def credentials_ready(values: dict | None = None) -> bool:
    """真链唯一必需项：SEED_REALTIME_API_KEY（地址/模型/音色都有默认值）。"""
    values = values if values is not None else credentials()
    return bool(values.get("api_key"))


def mock_requested() -> bool:
    return os.environ.get(SEED_ENV["mock"]) == "1"


def status() -> dict:
    """给页面/脚本看的模式状态：只含「有没有凭据 / 走不走 mock / 用的模型与音色」，不含任何密钥。"""
    values = credentials()
    ready = credentials_ready(values)
    mock = mock_requested()
    return {
        "mode": "mock" if (mock or not ready) else "real",
        "ready": ready,
        "mock": mock,
        "model": values.get("model") or DEFAULT_MODEL,
        "model_name": MODEL_NAME,
        "ws_url_configured": bool(values.get("ws_url")),
        "voice": values.get("voice") or DEFAULT_VOICE,
        "missing": [name for key, name in SEED_ENV.items()
                    if key in ("api_key",) and not values.get(key)],
    }


def _redact(text: str, limit: int = 160) -> str:
    """错误文案去敏：去掉像凭据/密钥的键值与长串，只留人能读懂的原因。"""
    text = " ".join(str(text or "").split())
    text = re.sub(r"(?i)(authorization|access[_-]?(key|token)|api[_-]?key|app[_-]?key|token|secret|cookie)\s*[=:]\s*\S+",
                  r"\1=<redacted>", text)
    text = re.sub(r"[A-Za-z0-9+/=_\-]{32,}", "<redacted>", text)
    return text[:limit]


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


class SeedRealtimeClient:
    """SeedRealtime 协议客户端：把「推音频/推视频/收事件」归一成小集合；mock 与真链同一张脸。

    消费者（ui/seed_session.py）只认 `receive()` 吐出的归一事件：
      {"kind": "connected", "session_id", "model", "mode"}
      {"kind": "transcript", "text", "final"}
      {"kind": "reply", "text"}
      {"kind": "audio_delta", "data"(b64), "mock", "format", "rate"}
      {"kind": "resp_state", "state"(speaking|listening), "canceled", "response_id"}
      {"kind": "tool_call", "call_id", "name", "arguments"}
      {"kind": "done", "response_id"}
      {"kind": "error", "stage", "error_type", "error"}
    """

    def __init__(self, *, mock: bool = False, url: str | None = None,
                 api_key: str | None = None, model: str | None = None,
                 voice: str | None = None, video_frame_format: str | None = None,
                 tools: list | None = None,
                 instructions: str | None = None, connect_timeout_s: float = 8.0):
        self.mock = bool(mock)
        values = credentials()
        self.url = url or values.get("ws_url") or DEFAULT_WS_URL
        self.api_key = api_key or values.get("api_key") or ""
        self.model = model or values.get("model") or DEFAULT_MODEL
        self.voice = voice or values.get("voice") or DEFAULT_VOICE
        self.video_frame_format = (video_frame_format or VIDEO_FRAME_FORMAT).upper()
        self.tools = tools if tools is not None else MOCK_TOOLS
        self.instructions = instructions or (
            "你是车载实时音视频助手：自己听、自己看、自己判断什么时候接话并出声。"
            "字幕与回复走既有展示区；你提供的读心旁白、KEV 分数、固定座位在本模式不提供。"
        )
        self.connect_timeout_s = connect_timeout_s
        self._ws = None
        self._session_id = ""
        self._events: list[dict] = []
        self._closed = False
        self._connected = False
        self._frame_seq = 0
        # mock 状态
        self._mock_audio = 0
        self._mock_scripted: list[dict] = []
        self._mock_turn_done = False

    # ---------- 模式 / 状态（不泄漏密钥） ----------
    @property
    def mode(self) -> str:
        return "mock" if self.mock else "real"

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def connected(self) -> bool:
        return self._connected

    # ---------- 连接 ----------
    def connect(self):
        if self._connected:
            return
        if self.mock:
            self._connected = True
            self._session_id = "seed-mock-" + uuid.uuid4().hex[:8]
            self._events.append({"kind": "connected", "session_id": self._session_id,
                                 "model": self.model, "mode": "mock"})
            return
        if not self.api_key:
            raise RuntimeError(
                "SeedRealtime 真链凭据缺失：需要 SEED_REALTIME_API_KEY"
                "（接入地址默认官方 wss://openspeech.bytedance.com/api/v3/realtime，"
                "可用 SEED_REALTIME_WS_URL 覆盖）")
        from simple_websocket import Client
        headers = {"X-Api-Key": self.api_key}
        self._ws = Client.connect(self.url, headers=headers, receive_bytes=65536,
                                  max_message_size=1 << 24)
        self._connected = True
        self._events.append({"kind": "connected", "session_id": "",
                             "model": self.model, "mode": "real"})

    def send_session_create(self):
        payload = {"type": "session.create",
                   "session": {
                       "model": self.model,
                       "instructions": self.instructions,
                       "audio": {
                           "input": {"format": {"type": "pcm", "rate": DEFAULT_INPUT_RATE}},
                           "output": {"format": {"type": OUTPUT_FORMAT, "rate": DEFAULT_OUTPUT_RATE},
                                      "voice": self.voice, "speed": 0, "loudness": 0},
                       },
                       "tools": self.tools,
                   },
                   "extension": {"video": {"frame_format": self.video_frame_format,
                                            "frame_rate": VIDEO_FRAME_RATE}}}
        self._send(payload)

    def send_session_update(self):
        payload = {"type": "session.update",
                   "session": {"model": self.model, "tools": self.tools,
                               "instructions": self.instructions}}
        self._send(payload)

    # ---------- 上行 ----------
    def send_audio(self, pcm: bytes):
        if not pcm or self._closed:
            return
        if self.mock:
            self._mock_audio += len(pcm)
            self._mock_maybe_respond()
            return
        self._send({"type": "input_audio_buffer.append", "audio": b64(pcm)})

    def send_video(self, jpeg_b64: str, frame_id: str | None = None):
        if self._closed or not jpeg_b64:
            return
        if self.mock:
            # mock 记一条「收到画面」事件（只证明通路，不读真实画面）
            self._events.append({"kind": "video_seen", "frame": jpeg_b64[:24] + "…"})
            return
        self._frame_seq += 1
        payload = {"type": VIDEO_EVENT_TYPE, "image": jpeg_b64,
                   "frame_id": frame_id or ("frame_%d" % self._frame_seq)}
        self._send(payload)

    def send_mute(self):
        if not self._closed and not self.mock:
            self._send({"type": "input_audio_mute.commit"})
        elif not self._closed and self.mock:
            self._mock_finish_turn()

    def send_unmute(self):
        if not self._closed and not self.mock:
            self._send({"type": "input_audio_unmute.commit"})

    def send_force_stop(self):
        """强制判停：确认音频 query 发送完毕后，发 input_audio_buffer.commit。"""
        if not self._closed and not self.mock:
            self._send({"type": "input_audio_buffer.commit"})

    def send_tool_result(self, call_id: str, output: str):
        if self.mock:
            # mock：工具回传后追加一条「已解释」回复
            self._events.append({"kind": "reply",
                                 "text": "（模拟工具）已回传结果：" + (output or "")[:60]})
            self._events.append({"kind": "done", "response_id": "mock-done-" + (call_id or "x")})
            return
        item = {"call_id": call_id, "role": "tool",
                "content": [{"type": "input_text", "text": output}]}
        self._send({"type": "conversation.item.create", "items": [item]})

    def cancel(self):
        """打断：作废在途回复。mock 清空已排队事件；真链发 response.cancel。"""
        if self._closed:
            return
        if self.mock:
            self._mock_scripted = []
            self._events.append({"kind": "done", "response_id": "mock-cancel"})
            return
        self._send({"type": "response.cancel"})

    # ---------- 下行 ----------
    def receive(self, timeout: float = 0.0) -> list[dict]:
        """取这一批归一事件；mock 从本地队列吐，真链从 WS 读并解析。"""
        if self._events:
            batch, self._events = self._events, []
            return batch
        if self.mock or self._closed or self._ws is None:
            return []
        from simple_websocket.errors import ConnectionClosed
        deadline = time.monotonic() + max(0.0, timeout)
        out = []
        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            try:
                message = self._ws.receive(timeout=remaining if remaining > 0 else 0.001)
            except TimeoutError:
                break
            except ConnectionClosed:
                self._closed = True
                out.append({"kind": "error", "stage": "socket", "error_type": "ConnectionClosed",
                            "error": "SeedRealtime 连接被关闭"})
                break
            if message is None:
                break
            out.extend(self._parse(message))
        return out

    def _parse(self, message) -> list[dict]:
        try:
            event = json.loads(message if isinstance(message, str) else message.decode("utf-8"))
        except (TypeError, ValueError):
            return []
        if not isinstance(event, dict):
            return []
        etype = str(event.get("type") or "")

        if etype == "session.created":
            sid = (((event.get("session") or {}).get("id"))
                   or event.get("dialog_id")
                   or (event.get("session") or {}).get("dialog_id") or "")
            if sid:
                self._session_id = str(sid)
            return [{"kind": "connected", "session_id": self._session_id,
                     "model": self.model, "mode": "real"}]

        if etype == "session.closed":
            self._closed = True
            return [{"kind": "error", "stage": "session", "error_type": "session_closed",
                     "error": "SeedRealtime 会话已结束"}]

        # ---- 客户端状态机：LISTENING/SPEAKING 由服务端 Response 状态驱动 ----
        if etype == "response.created":
            return [{"kind": "resp_state", "state": "speaking", "canceled": False,
                     "response_id": str(event.get("response_id") or "")}]
        if etype == "response.canceled":
            return [{"kind": "resp_state", "state": "listening", "canceled": True,
                     "response_id": str(event.get("response_id") or "")}]
        if etype == "response.done":
            resp = event.get("response") or {}
            usage = resp.get("usage") if isinstance(resp, dict) else None
            return [{"kind": "resp_state", "state": "listening", "canceled": False,
                     "response_id": str(event.get("response_id") or ""), "usage": usage},
                    {"kind": "done", "response_id": str(event.get("response_id") or "")}]

        # ---- ASR（1.3.0.0 用 conversation.item.input_audio_transcription.*） ----
        if etype == "conversation.item.input_audio_transcription.started":
            return [{"kind": "transcript", "text": "", "final": False}]
        if etype == "conversation.item.input_audio_transcription.delta":
            return [{"kind": "transcript",
                     "text": str(event.get("delta") or ""), "final": False}]
        if etype == "conversation.item.input_audio_transcription.completed":
            return [{"kind": "transcript",
                     "text": str(event.get("transcript") or event.get("text")
                                 or event.get("delta") or ""), "final": True}]
        if etype == "conversation.item.input_audio_transcription.failed":
            err = event.get("error") or {}
            return [{"kind": "error", "stage": "asr",
                     "error_type": str(err.get("type") or err.get("code") or "transcription_error"),
                     "error": _redact(str(err.get("message") or err.get("code")
                                        or "ASR 识别失败"))}]

        # ---- TTS / 回复文本 ----
        if etype == "response.output_audio.delta":
            return [{"kind": "audio_delta", "data": str(event.get("delta") or ""),
                     "mock": False, "format": OUTPUT_FORMAT, "rate": DEFAULT_OUTPUT_RATE}]
        if etype == "response.output_audio.done":
            return []   # 一轮音频合成结束；状态切换由 response.done 驱动
        if etype == "response.output_audio.started":
            return []
        if etype == "response.output_text.delta":
            return [{"kind": "reply", "text": str(event.get("delta") or "")}]
        if etype == "response.output_text.done":
            return [{"kind": "reply", "text": str(event.get("text") or event.get("delta") or "")}]

        # ---- Function Calling ----
        if etype == "response.function_call_arguments.done":
            items = event.get("items") or event.get("tool_calls") or []
            out = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or item.get("function") and
                           (item.get("function") or {}).get("name") or "")
                arguments = item.get("arguments") or (item.get("function") or {}).get("arguments") or "{}"
                if isinstance(arguments, str):
                    try:
                        arguments = json.loads(arguments)
                    except (TypeError, ValueError):
                        arguments = {"raw": arguments}
                out.append({"kind": "tool_call", "call_id": str(item.get("call_id") or ""),
                            "name": name, "arguments": arguments})
            return out

        if etype == "error":
            err = event.get("error") or {}
            return [{"kind": "error", "stage": "seed",
                     "error_type": str(err.get("type") or err.get("code") or "error"),
                     "error": _redact(str(err.get("message") or err.get("code")
                                        or "SeedRealtime 错误"))}]
        return []

    def _send(self, payload: dict):
        if self._closed or self._ws is None:
            return
        self._ws.send(json.dumps(payload, ensure_ascii=False))

    def close(self):
        if self._closed:
            return
        if self._ws is not None:
            try:
                self._send({"type": "session.close"})   # 优雅关闭：先发 session.close 再断 WS
            except Exception:
                pass
        self._closed = True
        if self._ws is not None:
            try:
                self._ws.close()
            except Exception:
                pass
            self._ws = None
        self._connected = False

    # ---------- mock：确定性脚本（只证明通路，不冒充真链） ----------
    def _mock_maybe_respond(self):
        # 收到约 0.5 秒音频后，脚本吐一版字幕 + 一个模拟工具调用 + 回复 + 一段占位音频 + done。
        if self._mock_turn_done or self._mock_audio < DEFAULT_INPUT_RATE * 2 * 0.5:
            return
        self._mock_turn_done = True
        self._events.append({"kind": "transcript",
                             "text": "（mock 字幕）听见你说了一句", "final": False})
        self._events.append({"kind": "tool_call", "call_id": "mock-call-1",
                             "name": "demo_echo", "arguments": {"text": "听见你说了一句"}})
        self._events.append({"kind": "reply",
                             "text": "（mock）我已听到，并会用无副作用模拟工具回传一次，再解释给你。"})
        self._events.append({"kind": "audio_delta", "data": "", "mock": True})
        self._events.append({"kind": "done", "response_id": "mock-done"})

    def _mock_finish_turn(self):
        # 静音/收尾：若还没触发脚本，就补一个「收到声音、本轮结束」的收尾，模拟静默观察后的首次应答。
        if not self._mock_turn_done:
            self._mock_maybe_respond()
        if self._mock_turn_done and not self._mock_scripted:
            self._mock_scripted.append({"kind": "done", "response_id": "mock-done"})

    # 测试 seam：往 mock 队列里塞一条归一事件（离线契约测用）。
    def mock_inject(self, event: dict):
        self._events.append(event)


def build_client(*, force_mock: bool | None = None, **kwargs) -> SeedRealtimeClient:
    """按环境建客户端：缺凭据 / 显式 mock 都回落 mock，并照实标 mode=mock。"""
    ready = credentials_ready()
    mock = force_mock if force_mock is not None else (mock_requested() or not ready)
    return SeedRealtimeClient(mock=mock, **kwargs)
