"""内心戏 · 目的地召回：听到「想去哪里」时，按店名召回高德地点卡。

只走已调通的高德开放平台 POI 搜索：
  - 有车端定位（`location` = "经度,纬度"）→ `place/around`，结果自带距离；
  - 没有定位 → `place/text`，按 `city`（默认北京）限定，避免结果落到其它城市。

边界（与 dune-os `life_service/poi_tools.py` 的 `_BLOCKED_KEYWORDS` 对齐）：
  家 / 回家 / 公司 / 妈妈家 / 爸爸家 等关系地址一律不召回；这些不是「店名」，不走店名 POI。

密钥：进程环境 `AMAP_KEY` 优先，否则只读默认 .env 里的 `AMAP_KEY`（与 memos `resolve_api_key`
同口径的「只读取值」）；任何情况下都不打印、不落盘、不写日志。
"""
from __future__ import annotations

import json
import os
import re
import urllib.parse
import urllib.request
from pathlib import Path

# 无车端定位时按北京搜（见任务口径「没有车端定位时，按北京搜索，避免结果落到其它城市」）。
DEFAULT_CITY = os.environ.get("POI_DEFAULT_CITY", "北京")
DEFAULT_KEY_FILE = os.environ.get("POI_AMAP_ENV_FILE", "/Users/YUYSONG/Work/dune-os/server/.env")
AMAP_TEXT_URL = "https://restapi.amap.com/v3/place/text"
AMAP_AROUND_URL = "https://restapi.amap.com/v3/place/around"
_TIMEOUT_S = 12.0

# 关系地址（不是店名，不走店名 POI）。
_BLOCKED = {"家", "家的地址", "公司", "公司地址", "妈妈家", "爸爸家", "回家", "去公司",
            "导航回家", "导航去公司", "姥姥家", "奶奶家", "外婆家", "我家", "你家", "咱们家"}
_BLOCKED_RE = re.compile(r"家|公司|单位|妈家|爸家|姥姥|奶奶|外婆|婆婆|丈母")

# 「去哪 + 干什么」的抽取：目的地通常紧跟在引导词后，往后到第一个动作词为止。
# 「到」加负向 lookbehind，避免「听到/看到/想到/知道/感到/收到」这类被当成目的地。
_LEAD = re.compile(
    r"(?:导航去|导航到|带我去|带我到|前往|去|(?<![听看想知感得遇收迟找来做说拿领会])到)"
    r"\s*([^，。？！,.?!、；;]{1,24})"
)
# 目的地后面的动作词（从第一个动作词切掉，剩下就是店名）。
_ACTIVITY = re.compile(
    r"吃饭|喝咖啡|喝奶茶|喝东西|喝酒|喝|吃|玩|逛|买|看|坐|聊|聚|唱|跳|"
    r"健身|运动|散步|溜达|逛街|购物|加油|充电|取|拿|办|待"
)
_PARTICLE = re.compile(r"[吧啊呀哦呢吗嘛呗哈哟啦喽了呀]+$")
_QUESTION = re.compile(r"^(?:哪儿|哪里|哪|什么|啥|何处|谁|咋|怎么|何处|几|多少钱)$")


def amap_key() -> str:
    """读高德 key（进程环境优先，否则只读默认 .env）。绝不打印/落盘。"""
    key = (os.environ.get("AMAP_KEY") or "").strip()
    if key:
        return key
    path = Path(os.path.expanduser(DEFAULT_KEY_FILE))
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "AMAP_KEY" not in stripped:
            continue
        match = re.match(r"^AMAP_KEY\s*=\s*(.*)$", stripped)
        if match:
            return match.group(1).strip().strip('"').strip("'")
    return ""


def extract_destination(text: str) -> str | None:
    """从一句原话抽出店名/目的地；抽不出、或属家/公司关系地址时返回 None。"""
    body = (text or "").strip()
    if not body:
        return None
    hit = _LEAD.search(body)
    if not hit:
        return None
    raw = hit.group(1).strip()
    if not raw:
        return None
    action = _ACTIVITY.search(raw)
    keyword = raw[:action.start()] if action else raw
    keyword = _PARTICLE.sub("", keyword).strip()
    keyword = re.split(r"[，。？！,.?!、；;]", keyword, 1)[0].strip()
    if not keyword or len(keyword) < 2 or len(keyword) > 16:
        return None
    if _QUESTION.fullmatch(keyword):
        return None
    if keyword in _BLOCKED or _BLOCKED_RE.search(keyword):
        return None
    return keyword


def _search(keyword: str, city: str, location: str) -> dict:
    """高德 POI 搜索：有定位走 around（带距离），否则 text（按 city）。返回 {status, info, results}。"""
    key = amap_key()
    if not key:
        return {"status": "0", "info": "missing_amap_key", "keyword": keyword, "results": []}
    if location and re.fullmatch(r"[-\d.]+\s*,\s*[-\d.]+", location.strip()):
        params = {"key": key, "keywords": keyword, "location": location.strip(),
                  "radius": "3000", "output": "JSON", "offset": "10",
                  "page": "1", "extensions": "all"}
        url = AMAP_AROUND_URL
    else:
        params = {"key": key, "keywords": keyword, "city": city, "citylimit": "true",
                  "output": "JSON", "offset": "10", "page": "1", "extensions": "all"}
        url = AMAP_TEXT_URL
    try:
        target = url + "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(target, headers={"User-Agent": "poc-neixinxi-poi/1.0"})
        with urllib.request.urlopen(req, timeout=_TIMEOUT_S) as resp:  # noqa: S310
            data = json.loads(resp.read().decode("utf-8") or "{}")
    except Exception as error:  # noqa: BLE001 - 只报类别，不带密钥
        return {"status": "0", "info": type(error).__name__ + ":" + str(error)[:120],
                "keyword": keyword, "results": []}
    if str(data.get("status")) != "1":
        return {"status": str(data.get("status", "0")),
                "info": data.get("info", "搜索失败"), "keyword": keyword, "results": []}
    results = []
    for poi in (data.get("pois") or [])[:10]:
        item = {"name": poi.get("name", ""), "address": poi.get("address", ""),
                "location": poi.get("location", ""), "type": poi.get("type", ""),
                "id": poi.get("id", "")}
        distance = poi.get("distance")
        if isinstance(distance, str) and distance.isdigit():
            item["distance_m"] = int(distance)
        elif isinstance(distance, (int, float)):
            item["distance_m"] = int(distance)
        results.append(item)
    return {"status": "1", "info": data.get("info", "OK"), "keyword": keyword,
            "city": city, "count": len(results), "results": results}


def recall(text: str, city: str | None = None, location: str | None = None) -> dict | None:
    """从原话召回目的地；不召回时返回 None，成功时返回地点卡载荷（含店名/地址/距离）。"""
    keyword = extract_destination(text)
    if not keyword:
        return None
    city = (city or "").strip() or DEFAULT_CITY
    location = (location or "").strip()
    found = _search(keyword, city, location)
    if str(found.get("status")) != "1" or not found.get("results"):
        return None
    return {"keyword": keyword, "city": city, "location": location,
            "status": found.get("status"), "count": found.get("count"),
            "results": found.get("results")}