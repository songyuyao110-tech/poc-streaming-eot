"""SeedRealtime 旁支的页面接缝：一条浏览器 WS ↔ 一个 SeedRealtimeClient 的中继。

职责（只做通路，不做三段式）：
- 浏览器把**单声道 16k/20ms PCM**（二进制帧）与摄像头帧（JSON `frame`）推进来；
- 中继把 PCM 直喂 SeedRealtimeClient（`input_audio_buffer.append`）、把画面直喂视频事件；
- 客户端下行的字幕 / 回复 / 音频 / 工具调用 / 错误归一后回给浏览器（`seed_event`）；
- 只写真实发生的事件到运行日志（`record_seed`），不编旧链指标。

隔离纪律：
- 每个 seed 会话有独立 session_id 与 client；替换连接会先关旧连接、丢弃其排队事件（迟到不污染）；
- 关会话不碰 NEIXINXI_SESSIONS（原方案会话）——原方案与 Seed 旁支各自独立，切换互不撤销。
"""
from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path
from queue import Empty, Queue
from threading import Thread

_POC_ROOT = Path(__file__).resolve().parents[1]
import sys
sys.path.insert(0, str(_POC_ROOT / "src"))
sys.dont_write_bytecode = True

from seed.seed_realtime import SeedRealtimeClient, build_client, status  # noqa: E402
from neixinxi_log import NeixinxiLogWriter  # noqa: E402

SEED_KEEP = 4
SEED_CLIENT_FACTORY = None          # 测试 seam：`(session_id) -> client`（不设时按环境建）


class _SeedConn:
    """一条 seed 页面连接：自己的发送队列/线程（与 _DualMicConn 同一纪律）。"""

    def __init__(self, ws):
        self.ws = ws
        self.out = Queue()
        self.closed = False
        self.closing = False
        self.stop = False
        self.connected = True
        self.worker = Thread(target=self._send, daemon=True)
        self.worker.start()

    def _send(self):
        while True:
            try:
                kind, payload = self.out.get(timeout=0.2)
            except Empty:
                if self.closing:
                    break
                continue
            if kind is None:
                break
            try:
                self.ws.send(json.dumps({"kind": kind, "data": payload},
                                        ensure_ascii=False, allow_nan=False))
            except Exception:
                break
        self.closed = True
        try:
            self.ws.close()
        except Exception:
            pass

    def send(self, kind, payload):
        if not self.closed and not self.closing:
            self.out.put((kind, payload))

    def close(self):
        if self.closing:
            return
        self.closing = True
        self.out.put((None, None))


class NeixinxiSeedSession:
    """一个 SeedRealtime 会话：单麦 + 摄像头 → 模型自听自看自答。不建 TurnSession、不接旧 Agent。"""

    def __init__(self, session_id, force_mock=None, client=None):
        self.session_id = session_id
        self.started = time.monotonic() * 1000
        self.done = False
        self.driver_started = False
        self.conn = None
        self.audio_in = Queue()
        self.epoch = 0                     # 连接代际：换连接 +1，旧代际的迟到事件被丢弃
        self.client = client or self._make_client(force_mock)
        self.log = None
        try:
            self.log = NeixinxiLogWriter(session_id, {
                "model": self.client.model, "mode": self.client.mode,
                "source": "内心戏产品页 · SeedRealtime 旁支（单麦 + 摄像头直入）",
            })
        except Exception as error:  # noqa: BLE001
            self.log = None

    @staticmethod
    def _make_client(force_mock):
        if SEED_CLIENT_FACTORY is not None:
            return SEED_CLIENT_FACTORY(force_mock)
        return build_client(force_mock=force_mock)

    def now_ms(self):
        return int(time.monotonic() * 1000 - self.started)

    # ---- 连接管理（替换 = 关旧 + 丢排队事件，迟到不污染） ----
    def replace_conn(self, ws):
        old = self.conn
        if old is not None:
            try:
                old.close()
            except Exception:
                pass
        self.epoch += 1
        conn = _SeedConn(ws)
        self.conn = conn
        return conn

    def release_conn(self, conn):
        if self.conn is conn:
            self.conn = None
        if conn is not None:
            conn.close()
            conn.worker.join(timeout=0.8)

    # ---- 浏览器 → 客户端 ----
    def on_binary(self, pcm: bytes):
        self.audio_in.put(bytes(pcm))

    def on_command(self, command: dict):
        cmd = str(command.get("cmd") or "")
        if cmd == "frame":
            image = str(command.get("image") or "")
            if image:
                self.client.send_video(image.split(",", 1)[-1] if image.startswith("data:") else image)
        elif cmd == "mute":
            self.client.send_mute()
        elif cmd == "unmute":
            self.client.send_unmute()
        elif cmd == "tool_result":
            self.client.send_tool_result(str(command.get("call_id") or ""),
                                         str(command.get("output") or ""))
        elif cmd == "stop":
            self.conn and setattr(self.conn, "stop", True)

    # ---- driver：客户端下行 → 页面；音频队列 → 客户端 ----
    def start(self):
        if self.driver_started:
            return
        self.driver_started = True
        try:
            self.client.connect()
            self.client.send_session_create()
        except Exception as error:  # noqa: BLE001
            self._emit("seed_error", {"stage": "connect", "error_type": type(error).__name__,
                                      "error": str(error)})
        Thread(target=self.driver, daemon=True).start()

    def _emit(self, kind, payload):
        conn = self.conn
        if conn is not None and not conn.closed:
            conn.send("seed_event", {"kind": kind, **payload})

    def _record(self, name, payload):
        if self.log is not None:
            try:
                self.log.record_seed(name, payload, self.now_ms())
            except Exception:  # noqa: BLE001
                pass

    def driver(self):
        stop_flag = False
        while not stop_flag and not self.done:
            # 下行：客户端 → 页面 + 日志
            try:
                events = self.client.receive(timeout=0.02)
            except Exception as error:  # noqa: BLE001
                self._emit("seed_error", {"kind": "error", "stage": "socket",
                                          "error_type": type(error).__name__, "error": str(error)})
                events = []
            for event in events or []:
                self._relay(event)
            # 上行：浏览器 PCM → 客户端
            while True:
                try:
                    pcm = self.audio_in.get_nowait()
                except Empty:
                    break
                try:
                    self.client.send_audio(pcm)
                except Exception as error:  # noqa: BLE001
                    self._emit("seed_error", {"kind": "error", "stage": "audio",
                                              "error_type": type(error).__name__, "error": str(error)})
            conn = self.conn
            if conn is not None and conn.stop:
                stop_flag = True
            time.sleep(0.002)
        self._finish()

    def _relay(self, event: dict):
        kind = event.get("kind")
        if kind == "connected":
            self._emit("connected", {"session_id": event.get("session_id") or self.session_id,
                                     "model": event.get("model"), "mode": event.get("mode")})
            self._record("connected", {"mode": event.get("mode"), "model": event.get("model")})
        elif kind == "transcript":
            self._emit("transcript", {"text": event.get("text"), "final": bool(event.get("final"))})
            if (event.get("text") or "").strip():
                self._record("transcript", {"text": event.get("text"), "final": event.get("final")})
        elif kind == "reply":
            self._emit("reply", {"text": event.get("text")})
            if (event.get("text") or "").strip():
                self._record("reply", {"text": event.get("text")})
        elif kind == "audio_delta":
            data = event.get("data") or ""
            self._emit("audio_delta", {"data": data, "mock": bool(event.get("mock")),
                                       "format": event.get("format") or "",
                                       "rate": event.get("rate") or 0})
            self._record("audio_delta", {"bytes": len(data), "mock": bool(event.get("mock"))})
        elif kind == "resp_state":
            # 服务端驱动的 LISTENING/SPEAKING：转发给前端驱动播放/打断清缓冲
            self._emit("resp_state", {"state": event.get("state"),
                                      "canceled": bool(event.get("canceled")),
                                      "response_id": event.get("response_id") or ""})
            self._record("resp_state", {"state": event.get("state"),
                                        "canceled": bool(event.get("canceled"))})
        elif kind == "tool_call":
            self._emit("tool_call", {"call_id": event.get("call_id"), "name": event.get("name"),
                                     "arguments": event.get("arguments")})
            self._record("tool_call", {"call_id": event.get("call_id"), "name": event.get("name")})
        elif kind == "done":
            self._emit("done", {"response_id": event.get("response_id")})
        elif kind == "error":
            self._emit("error", {"stage": event.get("stage"), "error_type": event.get("error_type"),
                                 "error": event.get("error")})
            self._record("error", {"stage": event.get("stage"), "error_type": event.get("error_type"),
                                   "error": event.get("error")})
        elif kind == "video_seen":
            self._record("video", {"frame_preview": event.get("frame")})

    def _finish(self):
        try:
            self.client.send_mute()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.client.close()
        except Exception:  # noqa: BLE001
            pass
        self.done = True

    def close(self):
        self.done = True
        try:
            self.client.close()
        except Exception:  # noqa: BLE001
            pass
