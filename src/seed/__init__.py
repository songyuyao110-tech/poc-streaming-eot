"""SeedRealtime 旁支：单声道音频 + 摄像头帧直入 Doubao-Seed-Realtime-1.0。

这是「原方案 / SeedRealtime」切换里的**独立旁支**，不走三段式（ASR → 中枢 → Agent/TTS）：
模型自己听、看、判断接话并出声。本包只放协议与离线 mock，页面接缝在 `ui/server.py`。
"""