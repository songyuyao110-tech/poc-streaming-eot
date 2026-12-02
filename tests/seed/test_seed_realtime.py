"""SeedRealtime 旁支 · 协议与 mock 的离线单元测（不连任何外部服务）。

只验「客户端这一层的协议形状」与「mock 确定性脚本」；真链（真实 wss + 凭据）单列未验。

用法（云端 venv）：
    <venv>/python -B tests/seed/test_seed_realtime.py
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.dont_write_bytecode = True

from seed import seed_realtime as s  # noqa: E402


def check(label, condition, detail=""):
    print(("  ok   " if condition else "  FAIL ") + label
          + (("  | " + str(detail)) if detail and not condition else ""))
    if not condition:
        raise AssertionError(label + ("  | " + str(detail) if detail else ""))


def clear_env():
    for name in s.SEED_ENV.values():
        os.environ.pop(name, None)


class FakeWs:
    def __init__(self):
        self.sent = []

    def send(self, payload):
        self.sent.append(json.loads(payload))

    def close(self):
        pass


def main():
    # --- [1] 凭据状态：只报「有没有 / 缺哪些」，不打印任何密钥 ---
    print("[1] 凭据状态：缺凭据回落 mock，状态里不含密钥")
    clear_env()
    st = s.status()
    check("缺凭据 → mode=mock", st["mode"] == "mock", st)
    check("ready=False", st["ready"] is False)
    check("missing 只列唯一必需变量名 SEED_REALTIME_API_KEY",
          set(st["missing"]) == {"SEED_REALTIME_API_KEY"}, st["missing"])
    check("状态里没有 api_key 值字段",
          not ({"api_key", "app_id", "access_token", "token", "secret"} & set(st.keys())),
          sorted(st.keys()))
    check("模型号默认 1.3.0.0、产品名 Doubao-Seed-Realtime-1.0",
          st["model"] == "1.3.0.0" and st["model_name"] == "Doubao-Seed-Realtime-1.0", st)
    os.environ["SEED_REALTIME_API_KEY"] = "sk-test-key-1234567890abcdef"
    st = s.status()
    check("凭据齐 → mode=real", st["mode"] == "real", st)
    check("ready=True", st["ready"] is True)
    check("状态里仍然不出现 api_key 的值",
          "sk-test-key-1234567890abcdef" not in json.dumps(st))

    # --- [2] build_client：缺凭据 / 显式 mock 都回落 mock 并照实标 ---
    print("[2] build_client 回落 mock 且照实标")
    clear_env()
    client = s.build_client()
    check("缺凭据 build_client → mode=mock", client.mode == "mock", client.mode)
    check("默认地址用官方 wss 路径", client.url == s.DEFAULT_WS_URL, client.url)
    client2 = s.build_client(force_mock=True)
    check("force_mock=True → mode=mock", client2.mode == "mock")
    client3 = s.build_client(force_mock=False)
    check("force_mock=False（显式要真链）→ 不静默回落 mock，构造为 real", client3.mode == "real", client3.mode)
    try:
        client3.connect()
        check("缺凭据显式连真链应失败", False, "should have raised")
    except RuntimeError as error:
        check("缺凭据显式连真链给明确错误（不伪装成真链通过）",
              "SEED_REALTIME_API_KEY" in str(error), str(error))

    # --- [3] mock 脚本：connect → 音频 → 字幕/工具/回复/占位音频/done；tool 回传 → 解释 ---
    print("[3] mock 确定性脚本")
    clear_env()
    mock = s.build_client(force_mock=True)
    mock.connect()
    ev = mock.receive()
    check("connect 吐 connected(mock)", ev and ev[0]["kind"] == "connected" and ev[0]["mode"] == "mock", ev)
    mock.send_audio(b"\x01\x00" * 8000)          # 8000 样本(2 字节/样本=16000 字节)→刚好 0.5s，触发脚本
    mock.send_audio(b"\x00\x00" * 500)
    ev = mock.receive()
    kinds = [e["kind"] for e in ev]
    check("脚本含 transcript / tool_call / reply / audio_delta / done",
          all(k in kinds for k in ("transcript", "tool_call", "reply", "audio_delta", "done")), kinds)
    tool = next(e for e in ev if e["kind"] == "tool_call")
    check("mock 工具是 demo_echo（无副作用）", tool["name"] == "demo_echo", tool)
    mock.send_tool_result(tool["call_id"], '{"result":"ok"}')
    ev2 = mock.receive()
    check("工具回传后有解释回复 + done",
          any(e["kind"] == "reply" for e in ev2) and any(e["kind"] == "done" for e in ev2),
          [e["kind"] for e in ev2])

    # --- [4] 真实协议事件归一（不连网，直接喂 _parse） ---
    print("[4] 真实下行事件归一 + 错误去敏 + 服务端状态机")
    real = s.SeedRealtimeClient(mock=False, url="wss://example.invalid/realtime", api_key="sk-x")
    parsed = real._parse(json.dumps({"type": "session.created",
                                     "session": {"id": "dialog-1"}}))
    check("session.created → connected + session_id=dialog-1",
          parsed[0]["kind"] == "connected" and real.session_id == "dialog-1", parsed)
    check("ASR delta（input_audio_transcription.delta）→ transcript(final=False)", real._parse(
        json.dumps({"type": "conversation.item.input_audio_transcription.delta", "delta": "导航"}))[0]
        == {"kind": "transcript", "text": "导航", "final": False})
    check("ASR completed → transcript(final=True)", real._parse(
        json.dumps({"type": "conversation.item.input_audio_transcription.completed",
                    "transcript": "导航回家"}))[0]
        == {"kind": "transcript", "text": "导航回家", "final": True})
    check("output_audio.delta → audio_delta（pcm_s16le/24000）", real._parse(
        json.dumps({"type": "response.output_audio.delta", "delta": "QUJD"}))[0]
        == {"kind": "audio_delta", "data": "QUJD", "mock": False,
            "format": "pcm_s16le", "rate": 24000})
    check("response.created → resp_state speaking", real._parse(
        json.dumps({"type": "response.created"}))[0]["state"] == "speaking")
    check("response.canceled → resp_state listening + canceled", real._parse(
        json.dumps({"type": "response.canceled"}))[0]
        == {"kind": "resp_state", "state": "listening", "canceled": True, "response_id": ""})
    done_ev = real._parse(json.dumps({"type": "response.done",
                                      "response": {"usage": {"total_tokens": 10}}}))
    check("response.done → resp_state listening + done", any(e["kind"] == "done" for e in done_ev)
          and any(e["kind"] == "resp_state" and e["state"] == "listening" for e in done_ev), done_ev)
    tool_ev = real._parse(json.dumps({"type": "response.function_call_arguments.done",
                                      "items": [{"call_id": "c1", "name": "demo_echo",
                                                 "arguments": '{"text":"你好"}'}]}))[0]
    check("function_call_arguments.done → tool_call + arguments 解析成对象",
          tool_ev["kind"] == "tool_call" and tool_ev["name"] == "demo_echo"
          and tool_ev["arguments"] == {"text": "你好"}, tool_ev)
    err = real._parse(json.dumps({"type": "error",
                                  "error": {"type": "invalid",
                                            "message": "app_key " + ("x" * 40) + " 校验失败"}}))[0]
    check("错误去敏：不含长串（像密钥的 40 位串被抹掉）", ("x" * 40) not in json.dumps(err), err)
    check("错误去敏：保留能读懂的原因", "校验失败" in err.get("error", ""), err)

    # --- [5] 上行事件形状（用假 WS 抓 payload） ---
    print("[5] 上行事件形状：session.create / audio append / video / mute / 强制判停 / tool 回传 / session.close")
    real2 = s.SeedRealtimeClient(mock=False, url="wss://example.invalid/realtime", api_key="sk-y")
    real2._ws = FakeWs()
    real2.send_session_create()
    sc = real2._ws.sent[-1]
    check("session.create 带 model=1.3.0.0 + audio.input/output 官方结构 + voice + tools + extension.video",
          sc["type"] == "session.create" and sc["session"]["model"] == "1.3.0.0"
          and sc["session"]["audio"]["input"]["format"] == {"type": "pcm", "rate": 16000}
          and sc["session"]["audio"]["output"]["format"] == {"type": "pcm_s16le", "rate": 24000}
          and sc["session"]["audio"]["output"]["voice"] == s.DEFAULT_VOICE
          and sc["session"]["tools"] == s.MOCK_TOOLS
          and sc["extension"]["video"] == {"frame_format": "JPEG", "frame_rate": 2}, sc)
    real2.send_audio(b"\x00\x00" * 320)
    aa = real2._ws.sent[-1]
    check("input_audio_buffer.append 带 base64 audio",
          aa["type"] == "input_audio_buffer.append" and isinstance(aa["audio"], str), aa)
    real2.send_video("/9j/4AAQfakejpeg")
    vv = real2._ws.sent[-1]
    check("视频事件名=input_image_buffer.append，字段 image + frame_id",
          vv["type"] == "input_image_buffer.append" and "image" in vv
          and isinstance(vv.get("frame_id"), str), vv)
    real2.send_mute()
    check("input_audio_mute.commit", real2._ws.sent[-1]["type"] == "input_audio_mute.commit")
    real2.send_unmute()
    check("input_audio_unmute.commit", real2._ws.sent[-1]["type"] == "input_audio_unmute.commit")
    real2.send_force_stop()
    check("强制判停 input_audio_buffer.commit", real2._ws.sent[-1]["type"] == "input_audio_buffer.commit")
    real2.send_tool_result("c1", "ok")
    tc = real2._ws.sent[-1]
    check("conversation.item.create 官方结构：items[] role=tool + call_id + content[input_text]",
          tc["type"] == "conversation.item.create" and tc["items"][0]["role"] == "tool"
          and tc["items"][0]["call_id"] == "c1"
          and tc["items"][0]["content"][0] == {"type": "input_text", "text": "ok"}, tc)
    sent_list = real2._ws.sent          # 同一 list 对象，close() 会把 _ws 置 None，先抓住引用
    real2.close()
    check("关闭前先发 session.close", any(m.get("type") == "session.close" for m in sent_list),
          [m.get("type") for m in sent_list])

    clear_env()
    print("\nSeedRealtime 客户端协议与 mock：全部通过（未连任何外部服务）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
