# -*- coding: utf-8 -*-
"""内心戏页 · 8 类主动召回卡片验收（12 条例句 + 7 条对车反例）。

跑法（需要 8765 在跑，且 8009 判停可达）：

    python3 -B tests/app/test_neixinxi_card_accept.py
    POC_PORT=8766 python3 -B tests/app/test_neixinxi_card_accept.py   # 指别的端口

走的是页面同一条文字通道：`POST /api/neixinxi/open` 开会话 → WS
`/api/neixinxi/text?session_id=…&seat=D|P` 发整句（发送即收住）→ 观察
`recall_card`（出卡）与 `recall_gate_skip`（对车说，不出卡）。

判据：
  · 8 类各自命中对应 kind（地点/电话/温度/日程/音乐/座椅/通风/提醒）；
  · 7 条对车指令与 4 条本就不出的说法，在窗口内一条卡都不出；
  · ② 「今晚星巴克见」要另起会话才能看见（同一会话里会被①同店去重）。

退出码：全过 0，有不过 1。
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.request

from simple_websocket import Client

PORT = os.environ.get("POC_PORT", "8765")
BASE = "http://127.0.0.1:%s" % PORT
WS = "ws://127.0.0.1:%s/api/neixinxi/text?session_id={sid}&seat={seat}" % PORT

# (标号, 例句, 席, 期望 kind 或 None)
CASES = [
    ("①", "我们晚上去星巴克吃饭吧", "D", "poi"),
    ("③", "今晚去肯德基吧", "D", "poi"),
    ("④", "晚上吃点什么吧", "D", None),
    ("⑤a", "先回家", "D", None),
    ("⑤b", "去公司", "D", None),
    ("⑤c", "去妈妈家", "D", None),
    ("⑤d", "我听到你说话了", "D", None),
    ("⑥", "好的我记一下电话号码是18618232392", "D", "phone"),
    ("⑥′", "打给18618232392", "D", None),
    ("⑦", "你是不是有点热？", "D", "temp"),
    ("⑦′", "把温度调到 24 度", "D", None),
    ("⑧", "那明天下午三点在公司门口见", "D", "calendar"),
    ("⑨", "好想听《晴天》", "P", "music"),
    ("⑨′", "放首晴天", "D", None),
    ("⑩", "我腰有点酸", "P", "seat"),
    ("⑩′", "打开座椅按摩", "D", None),
    ("⑪", "有点闷啊", "D", "air"),
    ("⑪′", "打开通风", "D", None),
    ("⑫", "到了学校门口跟我说一声", "D", "note"),
]

NO_CARD_WAIT_S = 10.0     # 「不出卡」的观察窗：出卡路径实测 2.5–4.6s，留一倍余量
CARD_WAIT_S = 16.0        # 「要出卡」的等待上限（读心 ≤8s + 判断 1–2s）


def open_session():
    req = urllib.request.Request(
        BASE + "/api/neixinxi/open", data=json.dumps({"eot": "real"}).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    return json.loads(urllib.request.urlopen(req, timeout=15).read())["session_id"]


def drain(ws):
    """丢掉已到达但还没读的事件：卡片带 shared=true，两个席都会收到同一张。"""
    while True:
        try:
            if ws.receive(timeout=0.05) is None:
                return
        except Exception:
            return


def wait_card(ws, timeout):
    """(卡片 or None, 用时, 说明)。"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            raw = ws.receive(timeout=0.5)
        except Exception:
            break
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except ValueError:
            continue
        if msg.get("kind") != "event":
            continue
        data = msg["data"]
        event = data.get("event")
        if event == "recall_card":
            return data["card"], time.time() - t0, "recall_card"
        if event == "recall_gate_skip":
            return None, time.time() - t0, "gate_skip:" + str(data.get("reason"))
    return None, time.time() - t0, "超时（无事件）"


def main():
    session_id = open_session()
    print("session =", session_id, flush=True)
    sockets = {seat: Client.connect(WS.format(sid=session_id, seat=seat)) for seat in ("D", "P")}
    passed, rows = 0, []
    try:
        for tag, text, seat, expect in CASES:
            drain(sockets["D"])
            drain(sockets["P"])
            sockets[seat].send(json.dumps({"cmd": "text", "text": text}, ensure_ascii=False))
            card, cost, why = wait_card(
                sockets["D"], CARD_WAIT_S if expect else NO_CARD_WAIT_S)
            kind = (card or {}).get("kind")
            ok = kind == expect
            passed += 1 if ok else 0
            detail = ("%s · %s" % (card.get("title"), card.get("button") or "")) if card else ""
            print("[%s] %-3s %-26s 期望 %-8s 实得 %-8s %5.1fs  %s  (%s)" % (
                "PASS" if ok else "FAIL", tag, text, expect, kind, cost, detail, why), flush=True)
            rows.append((tag, text, expect, kind, ok, why))
    finally:
        for seat in sockets:
            try:
                sockets[seat].close()
            except Exception:
                pass

    # ②：同一会话里会被①同店去重，必须另起一个会话
    session_id2 = open_session()
    ws2 = Client.connect(WS.format(sid=session_id2, seat="D"))
    try:
        ws2.send(json.dumps({"cmd": "text", "text": "今晚星巴克见"}, ensure_ascii=False))
        card, cost, why = wait_card(ws2, CARD_WAIT_S)
    finally:
        try:
            ws2.close()
        except Exception:
            pass
    kind = (card or {}).get("kind")
    ok = kind == "poi"
    passed += 1 if ok else 0
    print("[%s] ②   今晚星巴克见（独立会话）      期望 poi      实得 %-8s %5.1fs  %s" % (
        "PASS" if ok else "FAIL", kind, cost, (card or {}).get("title") or ""), flush=True)

    total = len(CASES) + 1
    print("\n==== %d/%d ====" % (passed, total), flush=True)
    for tag, text, expect, kind, ok, why in rows:
        if not ok:
            print("  FAIL %s %s 期望 %s 实得 %s (%s)" % (tag, text, expect, kind, why), flush=True)
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())