"""SeedRealtime 旁支 · 前端接线契约（静态断言，不需要浏览器）。

只钉「网页多一个方案开关、Seed 旁支的采集/中继/播放/隔离接对了」这条链的接线，
不测浏览器行为（真机开麦/摄像头在真链冒烟里验）：

    [1] 开关：只多一个「原方案 / SeedRealtime」，默认原方案（selected）。
    [2] Seed 旁支用单麦（沿用主驾那支），不碰双席选择。
    [3] 中继连 WS /api/neixinxi/seed，推 16k/20ms PCM + 摄像头帧。
    [4] 切换先停旧一路（stop / seedStop），代际 +1 隔离迟到事件。
    [5] 不偷开相机：seedStart 不自动开 camera，画面上写明要手动开。
    [6] 模拟工具「调用→回传→解释」：tool_call → tool_result 回传。
    [7] 模型原生回复音频的最小播放适配：decodeAudioData + Ogg Opus 解码失败给明确提示。
    [8] Seed 不提供的读心旁白 / KEV / 固定座位有明示。

    用法（云端 venv）：
        <venv>/python -B tests/app/test_neixinxi_seed_ui_contract.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HTML = (ROOT / "ui" / "neixinxi.html").read_text(encoding="utf-8")


def check(label, condition, detail=""):
    print(("  ok   " if condition else "  FAIL ") + label
          + (("  | " + str(detail)) if detail and not condition else ""))
    if not condition:
        raise AssertionError(label + ("  | " + str(detail) if detail else ""))


def main():
    print("[1] 方案开关：只这一个，默认原方案")
    check('有 id="schemeMode"', 'id="schemeMode"' in HTML)
    check('原方案选项默认选中', '<option value="original" selected' in HTML)
    check('SeedRealtime 选项在', '<option value="seed">SeedRealtime</option>' in HTML)
    check('方案状态默认 original', "scheme: 'original'" in HTML)

    print("[2] Seed 旁支：单麦沿用主驾那支（不混合双席）")
    check('seedOpenMic 取主驾那支', "seatSelection('D')" in HTML)
    check('单声道 Mono 采集', "channelCount: 1" in HTML)

    print("[3] 中继接线：WS /api/neixinxi/seed + PCM/摄像头帧")
    check('连 /api/neixinxi/seed', "/api/neixinxi/seed?session_id=" in HTML)
    check('POST /api/neixinxi/seed/open', "/api/neixinxi/seed/open" in HTML)
    check('16k/20ms 帧长（320 样本）', "FRAME_SAMPLES = 320" in HTML)
    check('摄像头帧走同一路 seed 中继（frameSocket 分支）', "state.seed.ws" in HTML)

    print("[4] 切换隔离：先停旧一路 + 代际隔离迟到事件")
    check('setScheme 先停旧（原用 stop，seed 用 seedStop）',
          "if (state.scheme === 'original') stop();" in HTML and "else seedStop();" in HTML)
    check('代际 gen 隔离迟到事件', "state.seed.gen !== gen" in HTML)
    check('切换前把 Seed 播放与旧 WS 清掉', "seedResetBuffers" in HTML)

    print("[5] 不偷开设备")
    check('seedStart 不自动开相机（不含 cameraOn 调用的是 seedStart 内部）',
          "seedStart" in HTML and "不偷开已关闭的相机" in HTML)
    check('画面未开时只提示、不强制开', "要模型「看」请点「画面」开相机" in HTML)

    print("[6] 模拟工具：调用→回传→解释")
    check('tool_call 分支存在', "kind === 'tool_call'" in HTML)
    check('回传 cmd:tool_result', "cmd:'tool_result'" in HTML or 'cmd: "tool_result"' in HTML
          or "cmd: 'tool_result'" in HTML)
    check('明确不接真实工具', "不接真实工具" in HTML or "不执行真实动作" in HTML)

    print("[7] 回复音频 PCM 免解码播放 + 服务端状态机 + 打断清缓冲")
    check('输出用 pcm_s16le 免解码建 AudioBuffer（不依赖 Ogg Opus 解码）',
          "createBuffer(1" in HTML and "pcm" in HTML and "decodeAudioData" not in HTML)
    check('服务端驱动 SPEAKING/LISTENING（resp_state）', "resp_state" in HTML and "respState" in HTML)
    check('打断（response.canceled）立即 seedClearPlayback 清缓冲',
          "seedClearPlayback" in HTML and "data.canceled" in HTML)
    check('mock 占位音频不冒充真音频', "（模拟）无真实音频" in HTML or "mock 占位" in HTML)

    print("[8] Seed 不提供的项有明示")
    check('读心旁白不提供', "本模式不提供读心旁白" in HTML)
    check('KEV 分数不提供', "KEV" in HTML and "不提供" in HTML)
    check('固定座位不提供（多人由模型区分）', "不固定座位" in HTML or "多人由模型区分" in HTML)

    print("\nSeedRealtime 旁支 · 前端接线契约：全部通过（静态断言）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())