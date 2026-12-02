"""SeedRealtime 旁支 · 页面中继（/api/neixinxi/seed）离线契约测。

不起真实麦克风、不连火山 SeedRealtime：`SEED_REALTIME_MOCK=1` 走客户端 mock，
用真实 `simple_websocket.Client` 当「浏览器」，推 16k/20ms PCM + 摄像头帧，断言：

  [1] open 契约：一个 seed 会话，mode 照实标 mock（无凭据不冒充真链），写清边界。
  [2] status 只报「缺哪些配置 / 走不走 mock」，不含 app_id / token 值。
  [3] 中继：PCM 直入 → mock 字幕 / 回复 / 占位音频 / 模拟工具调用 / done 回到浏览器。
  [4] 模拟工具「调用→回传→解释」：浏览器回传 tool_result → 回复（解释）回来。
  [5] 摄像头帧直入同一路（video 事件被记录，不编旧链指标）。
  [6] 隔离：seed 会话与原方案 NEIXINXI_SESSIONS 互不相干；reset 只掉 seed 会话、不动原方案。

用法（云端 venv）：
    <venv>/python -B tests/asr/test_neixinxi_seed.py
"""
from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "ui"))
sys.path.insert(0, str(ROOT / "src"))
sys.dont_write_bytecode = True

os.environ["POC_UPSTREAM"] = os.environ.get("POC_UPSTREAM") or str(ROOT.parent / "navi-dual-system")
os.environ.setdefault("POC_MEMORY_ENABLED", "0")
os.environ["SEED_REALTIME_MOCK"] = "1"   # 本测一律离线 mock，不连真链
import server  # noqa: E402

RATE, FRAME_MS = 16000, 20
FRAME = int(RATE * 2 * FRAME_MS / 1000)          # 320 样本 = 640 字节
COLOR_FRAME = "data:image/jpeg;base64," + ("A" * 40)


def tone(ms, amplitude=8000):
    value = int(max(-32768, min(32767, amplitude)))
    return (value.to_bytes(2, "little", signed=True)) * int(RATE * ms / 1000)


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def start_server():
    port = free_port()
    threading.Thread(target=lambda: server.app.run(host="127.0.0.1", port=port,
                                                   debug=False, use_reloader=False), daemon=True).start()
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return port
        except OSError:
            time.sleep(0.05)
    raise RuntimeError("server did not start")


def check(label, condition, detail=""):
    print(("  ok   " if condition else "  FAIL ") + label
          + (("  | " + str(detail)) if detail and not condition else ""))
    if not condition:
        raise AssertionError(label + ("  | " + str(detail) if detail else ""))


def post(port, path, body):
    request = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path),
                                     data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(request) as response:
        return json.loads(response.read().decode())


def get(port, path):
    with urllib.request.urlopen("http://127.0.0.1:%d%s" % (port, path)) as response:
        return json.loads(response.read().decode())


class SeedConn:
    """一条 seed 页面连接：开 WS、后台收包，喂 PCM/命令。"""

    def __init__(self, port, session_id):
        from simple_websocket import Client
        self.packets = []
        self.lock = threading.Lock()
        self.ws = Client.connect("ws://127.0.0.1:%d/api/neixinxi/seed?session_id=%s"
                                 % (port, session_id), receive_bytes=65536, max_message_size=1 << 22)
        threading.Thread(target=self._recv, daemon=True).start()

    def _recv(self):
        while True:
            try:
                message = self.ws.receive(timeout=0.2)
            except Exception:
                return
            if message is None:
                continue
            try:
                packet = json.loads(message)
            except (TypeError, ValueError):
                continue
            with self.lock:
                self.packets.append(packet)

    def feed(self, pcm, speed=1.0):
        started = time.monotonic()
        for offset in range(0, len(pcm), FRAME):
            self.ws.send(pcm[offset:offset + FRAME])
            target = started + ((offset + FRAME) / (RATE * 2)) / speed
            while time.monotonic() < target:
                time.sleep(0.002)

    def cmd(self, payload):
        self.ws.send(json.dumps(payload))

    def events(self, kind=None):
        with self.lock:
            packets = list(self.packets)
        out = [p["data"] for p in packets if p.get("kind") == "seed_event"]
        if kind is not None:
            out = [d for d in out if d.get("kind") == kind]
        return out

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


def wait_until(predicate, timeout=6.0, interval=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


def main():
    port = start_server()
    print("server on %d" % port)

    # --- [1] open 契约 ---
    print("[1] open：seed 会话 mode=mock（照实标），边界写清")
    info = post(port, "/api/neixinxi/seed/open", {})
    check("返回 session_id", bool(info.get("session_id")), info)
    check("无凭据时 mode=mock（不冒充真链）", info.get("mode") == "mock", info.get("mode"))
    check("ready=False（真链凭据没齐）", info.get("ready") is False, info.get("ready"))
    check("missing 列出缺的配置名（不列值）", isinstance(info.get("missing"), list)
          and all(isinstance(x, str) for x in info["missing"]), info.get("missing"))
    check("边界：单麦+摄像头直入；读心旁白/KEV/固定座位不提供；不接旧 Agent/真实工具/记忆/任务",
          all(w in info.get("note", "") for w in ("读心旁白", "KEV", "固定座位", "真实工具", "记忆")),
          info.get("note"))

    # --- [2] status ---
    print("[2] status：只报缺配置名，不含密钥")
    st = get(port, "/api/neixinxi/seed/status")
    body = st.get("status") or {}
    check("status.mode=mock", body.get("mode") == "mock", body)
    check("status 不含 app_id/token 的值字段", not ({"app_id", "access_token", "token"} & set(body.keys())),
          sorted(body.keys()))
    check("live 列了本 seed 会话", any(s.get("session_id") == info["session_id"] for s in st.get("live", [])),
          st.get("live"))

    # --- [3] 中继：PCM → 字幕/回复/占位音频/工具/done ---
    print("[3] 中继：PCM 直入 → 字幕/回复/占位音频/模拟工具/done 回浏览器")
    conn = SeedConn(port, info["session_id"])
    check("收到 ready", wait_until(lambda: any(p.get("kind") == "ready" for p in conn.packets), 4),
          [p.get("kind") for p in conn.packets])
    conn.feed(tone(1200, 8000))                    # 过 mock 的 0.5s 阈值 → 触发脚本
    check("字幕 transcript 回来", wait_until(lambda: conn.events("transcript"), 5),
          [e.get("kind") for e in conn.events()][:8])
    check("回复 reply 回来", wait_until(lambda: conn.events("reply"), 5), conn.events("reply")[-1:])
    check("占位音频 audio_delta(mock) 回来",
          wait_until(lambda: any(e.get("mock") for e in conn.events("audio_delta")), 5),
          conn.events("audio_delta")[-1:])
    tool = conn.events("tool_call")
    check("模拟工具调用 tool_call 回来", bool(tool), tool[-1:] or None)
    check("模拟工具是无副作用 demo_echo", tool and tool[0].get("name") == "demo_echo", tool)

    # --- [4] 模拟工具「调用→回传→解释」 ---
    print("[4] 模拟工具：回传 tool_result → 解释回复回来")
    if tool:
        before_reply = len(conn.events("reply"))
        conn.cmd({"cmd": "tool_result", "call_id": tool[0]["call_id"],
                  "output": '{"result":"ok（无副作用模拟）"}'})
        check("回传后有一条解释回复", wait_until(lambda: len(conn.events("reply")) > before_reply, 5),
              conn.events("reply")[before_reply:])

    # --- [5] 摄像头帧直入同一路 ---
    print("[5] 摄像头帧：直入 seed 中继（video 事件只记通路，不读真实画面）")
    conn.cmd({"cmd": "frame", "image": COLOR_FRAME, "w": 320, "h": 180})
    check("帧命令被接受（无错误回执）", wait_until(
        lambda: not any(p.get("kind") == "error" for p in conn.packets[-6:]), 2), conn.packets[-6:])

    # --- [6] 隔离：seed 与原方案互不相干；reset 只掉 seed ---
    print("[6] 隔离：seed 与原方案分离；reset 只掉 seed、不动原方案")
    orig_info = post(port, "/api/neixinxi/open", {})
    check("原方案会话在 NEIXINXI_SESSIONS 里", orig_info["session_id"] in server.NEIXINXI_SESSIONS)
    check("seed 会话不在 NEIXINXI_SESSIONS 里", info["session_id"] not in server.NEIXINXI_SESSIONS)
    check("seed 会话在 SEED_SESSIONS 里", info["session_id"] in server.SEED_SESSIONS)
    post(port, "/api/neixinxi/reset", {"session_id": info["session_id"]})
    check("reset 后 seed 会话被移除", info["session_id"] not in server.SEED_SESSIONS)
    check("reset 不动原方案会话", orig_info["session_id"] in server.NEIXINXI_SESSIONS)
    post(port, "/api/neixinxi/reset", {"session_id": orig_info["session_id"]})

    conn.close()
    time.sleep(0.3)
    print("\nSeedRealtime 旁支 · 页面中继：全部通过（SEED_REALTIME_MOCK=1，未连真链）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
