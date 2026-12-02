"""内心戏 · 主动召回卡片：8 类 `recall_card` 的判断与装配。

与旧版 `poi_recall`（「去/到」抠词 + 高德第一条）不同，本模块的**主判断**交给模型：
收住之后，把「人说的话」与「这一句收住触发的读心旁白」一起给模型，由模型决定：
    - 出不出卡（`none` = 对车直接指令 / 关系地址 / 闲聊，不出卡）；
    - 出哪种卡 + 关键信息。

硬口径（与派工卡一致）：
    - 只在对车里的人说话、打电话、或有行为 / 感受自然触发时出卡；对车直接指令不出卡
      （「放首晴天」「打开座椅按摩」「把温度调到 24 度」「打给 186…」「打开通风」都是对车说）。
    - 「我听到你说话了」不出卡。
    - 「回家 / 去公司 / 去妈妈家」等关系地址不出**地点**卡。
    - 人说的与读心不一致时，以人说的为准；话里已有要点按人说的出卡；话里没有、读心里有，
      必须等这句读心落地后再出（这一等由 server 侧的 recall worker 完成）。
    - 地点卡必须落在该地点本身：高德结果对不上要找的店名 / 地名就不出卡（不盲目取第一条）。

密钥 / 凭据：全部沿用 `mind.mind_llm.resolve_config()`（`LITELLM_API_KEY` / `~/.dsh` 私有位置），
本文件不打印、不落盘任何密钥；高德 key 沿用 `poi_recall.amap_key()`。
"""
from __future__ import annotations

import json
import os
import re
from typing import Any

import poi_recall  # 高德 POI 搜索（已调通），只负责「按店名/地名搜到那条 POI」这一件事

KINDS = ("poi", "phone", "temp", "calendar", "music", "seat", "air", "note")

# 关系地址：不是店名 / 地名，一律不出地点卡（与 poi_recall 的拦截口径对齐，另补「学校/家」等）。
_BLOCKED_POI_RE = re.compile(r"家|公司|单位|妈家|爸家|姥姥|奶奶|外婆|婆婆|丈母")
_PHONE_RE = re.compile(r"(?<!\d)(1[3-9]\d{9})(?!\d)")
_SEAT_LABEL = {"D": "主驾", "P": "副驾"}


def _json_of(content: str) -> dict[str, Any] | None:
    """从模型返回里抠出第一个 JSON 对象（容忍 ```json 围栏、前后夹话）。"""
    text = (content or "").strip()
    if not text:
        return None
    # 去掉 markdown 代码围栏
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*```$", "", text)
    start = text.find("{")
    if start < 0:
        return None
    # 扫到配平的右花括号（简单字符串感知）。
    depth = 0
    in_str = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_str:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_str = False
            continue
        if char == '"':
            in_str = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[start:index + 1])
                except (TypeError, ValueError):
                    return None
    try:
        return json.loads(text[start:])
    except (TypeError, ValueError):
        return None


def _llm_decide(say: str, scene: str, seat: str) -> dict[str, Any] | None:
    """真模型判断（文本 only，复用读心同一套 litellm 通道）。失败/缺凭据返回 None → 回落规则。"""
    from mind.mind_llm import config_for_model, resolve_config
    # 判断档：与读心同档 deepseek-v4.1-flash（该档的 config 自带 thinking={"type":"disabled"}，即关思考）。
    # 2026-12-02：cc/glm-5.2 与 cc/glm-5.3-flash 对这个 key 都是 403（team_model_access_denied）；
    # 403 在下面被静默吞掉 → 回落规则档 → 八卡只剩电话能出。改用 deepseek-v4.1-flash 后八类恢复正常。
    # 要 A/B 其它档仍可用环境变量 CARD_LLM_MODEL 覆盖。
    model_id = os.environ.get("CARD_LLM_MODEL", "deepseek-v4.1-flash")
    config = config_for_model(model_id) if model_id != os.environ.get("MIND_LLM_MODEL", "") else resolve_config()
    if not config:
        return None

    system = (
        "你是车内「主动召回卡片」判断器。输入：①人刚说的话；②读心旁白（车里此刻的场景，可能为空）。"
        "输出：只输出一个 JSON 对象，不要解释、不要代码围栏。字段：\n"
        '  "kind": "poi|phone|temp|calendar|music|seat|air|note|none"，\n'
        '  poi 时给 "poi_keyword"（只保留核心店名/地名，如「星巴克」「肯德基」「天安门」，'
        "不带「去/到/附近/三里屯」等修饰），\n"
        '  phone 时给 "phone"（不带空格/横线的数字串），\n'
        '  temp 时给 "temp_note"（如「车里的人可能有点热/冷」）和 "temp_direction"（cooler/warmer/null），\n'
        '  calendar 时给 "cal_title"（如「明天下午 3:00」）、"cal_note"（如「公司门口见面」），\n'
        '  music 时给 "music_song"（歌名）、"music_artist"（歌手，可空），\n'
        '  seat 时给 "seat_target"（主驾/副驾，说话人这席为准）、"seat_reason"（如「腰部有点酸」），\n'
        '  air 时给 "air_note"（如「车里有点闷」），\n'
        '  note 时给 "note_title"（如「到学校门口时」）、"note_text"（如「跟我说一声」）。\n'
        "硬规则：\n"
        "1. 只在对车里的人说话、打电话、或由行为/感受自然触发时出卡；对车直接下指令一律 none"
        "（「放首晴天」「打开座椅按摩」「把温度调到24度」「打给18618232392」「打开通风」「导航去星巴克」"
        "都是对车说，none）。\n"
        "2. 「我听到你说话了」这类闲聊 → none；「回家」「去公司」「去妈妈家」等关系地址 → none。\n"
        "3. 地点：话里说了店名/地名就出 poi（没有「去/到」也要出，如「今晚星巴克见」）；"
        "读心与话里不一致以话里为准（话里肯德基、读心星巴克 → 出肯德基）；"
        "话里没具体店名、读心里有（话里「晚上吃点什么吧」读心「今晚想去星巴克」）→ 出读心里的店名。\n"
        "4. 电话：话里提到具体手机/座机号码 → phone；但「打给xxx」是对车指令 → none。\n"
        "5. 温度：问车里的人冷不冷/热不热 → temp；日程：约定时间地点见面 → calendar；"
        "音乐：闲聊里提到想听某首歌（不是「放首歌」这种对车指令）→ music；"
        "座椅：说腰酸/背酸/坐得不舒服 → seat；通风：说闷/不透气 → air；"
        "提醒：叮嘱到某处/某时说一声 → note。\n"
        "拿不准时输出 none，宁可不出也不要误出。"
    )
    user = "人说的话：%s\n读心旁白：%s\n说话人：%s\n输出 JSON。" % (
        say or "（空）", scene or "（空）", _SEAT_LABEL.get(seat, "主驾"))

    import httpx2
    try:
        client = httpx2.Client(timeout=config["timeout"], trust_env=False, follow_redirects=False)
        body = {"model": config["model"],
                "messages": [{"role": "system", "content": system},
                             {"role": "user", "content": user}],
                "temperature": 0, "max_tokens": int(config.get("max_tokens", 768)),
                "stream": False}
        if config.get("thinking"):
            body["thinking"] = dict(config["thinking"])
        response = client.post(
            config["base"] + "/chat/completions",
            headers={"Authorization": "Bearer " + config["key"], "Content-Type": "application/json"},
            json=body)
    except Exception:  # noqa: BLE001 - 只回落规则，不带密钥
        return None
    if response.status_code >= 400:
        return None
    try:
        data = response.json()
    except (TypeError, ValueError):
        return None
    choices = data.get("choices") or []
    if not choices:
        return None
    message = choices[0].get("message") or {}
    content = message.get("content") or message.get("reasoning_content") or ""
    return _json_of(content)


def _rule_decide(say: str, scene: str, seat: str) -> dict[str, Any] | None:
    """离线规则替身：只在模型不可用时兜底，不是主路径（主路径 = 模型看人话 + 读心）。

    只覆盖「能确定性识别的」：电话号码、对车指令排除；含糊的宁可不出。
    """
    say = (say or "").strip()
    scene = (scene or "").strip()
    # 手机号（人对人说 / 通话里记号码）：1 开头 11 位，前后不是数字。打给/拨打 是对车指令。
    phone_hit = _PHONE_RE.search(say) or _PHONE_RE.search(scene)
    if phone_hit:
        if re.search(r"(打给|拨打|帮我打|拨一下|拨个)", say):
            return None
        return {"kind": "phone", "phone": phone_hit.group(1)}
    return None


def _normalize(intent: dict[str, Any] | None, say: str, scene: str, seat: str) -> dict[str, Any] | None:
    """校验模型/规则给回来的 intent，回整成统一结构；不合法就 None（不出卡）。"""
    if not isinstance(intent, dict):
        return None
    kind = str(intent.get("kind") or "").strip().lower()
    if kind not in KINDS:
        return None
    out: dict[str, Any] = {"kind": kind, "seat": seat}

    def s(key: str) -> str:
        value = intent.get(key)
        return str(value).strip() if value is not None else ""

    if kind == "poi":
        keyword = s("poi_keyword") or s("keyword")
        keyword = re.split(r"[，。？！,.?!、；;\s]", keyword, 1)[0].strip()
        if not keyword or len(keyword) < 1 or len(keyword) > 24:
            return None
        if _BLOCKED_POI_RE.search(keyword):
            return None
        out["keyword"] = keyword
    elif kind == "phone":
        number = re.sub(r"[^0-9]", "", s("phone"))
        if not re.fullmatch(r"1[3-9]\d{9}", number) and not (7 <= len(number) <= 12):
            return None
        out["phone"] = number
    elif kind == "temp":
        out["temp_note"] = s("temp_note") or "车里的人体感不适"
        direction = s("temp_direction").lower()
        out["temp_direction"] = direction if direction in ("cooler", "warmer") else None
    elif kind == "calendar":
        out["cal_title"] = s("cal_title")
        out["cal_note"] = s("cal_note")
        if not out["cal_title"] or not out["cal_note"]:
            return None
    elif kind == "music":
        out["song"] = s("music_song")
        out["artist"] = s("music_artist")
        if not out["song"]:
            return None
    elif kind == "seat":
        target = s("seat_target")
        if target in ("主驾", "副驾", "驾驶席", "席 D"):
            out["seat_target"] = "主驾" if target in ("主驾", "驾驶席", "席 D") else "副驾"
        else:
            out["seat_target"] = _SEAT_LABEL.get(seat, "主驾")
        out["seat_reason"] = s("seat_reason") or "体感不适"
    elif kind == "air":
        out["air_note"] = s("air_note") or "车里有点闷"
    elif kind == "note":
        out["note_title"] = s("note_title")
        out["note_text"] = s("note_text")
        if not out["note_title"]:
            return None
    return out


def decide(say: str, scene: str | None = None, seat: str = "D") -> dict[str, Any] | None:
    """收住后：模型看「人说的话 + 读心旁白」决定出哪种召回卡。返回 intent（含 kind）或 None。"""
    say = (say or "").strip()
    scene = (scene or "").strip()
    if not say and not scene:
        return None
    seat = seat if seat in _SEAT_LABEL else "D"
    parsed = _llm_decide(say, scene, seat)
    if parsed is None:
        parsed = _rule_decide(say, scene, seat)
    return _normalize(parsed, say, scene, seat)


# ---- 地点卡：高德按店名/地名搜，并对上才出（不盲目取第一条） -----------------------------
def _name_match(keyword: str, poi_name: str) -> int:
    """关键词与 POI 名是不是同一个点：2 全等 / 1 相互包含 / 0 对不上。

    「三里屯星巴克」这类「地标+店名」组合：整串对不上，但去掉地标词后再对得上，
    也算同一个点（高德店名里不会带「三里屯」这种前置地标）。
    """
    strip = r"[\s()（）·.\[\]]"
    k = re.sub(strip, "", (keyword or "").lower())
    n = re.sub(strip, "", (poi_name or "").lower())
    if not k or not n:
        return 0
    if k == n:
        return 2
    if k in n or n in k:
        return 1
    # 去掉尾部/前部的地标修饰（三里屯/工体/国贸/西单…）再试一次；仍对不上才是真的对不上。
    trimmed = re.sub(r"^(三里屯|工体|国贸|西单|五道口|中关村|望京|朝阳|海淀|东直门|亮马桥|双井|大悦城)", "", k)
    if trimmed and trimmed != k:
        if trimmed == n:
            return 2
        if trimmed in n or n in trimmed:
            return 1
    return 0


def resolve_poi(keyword: str, city: str | None = None, location: str | None = None) -> dict[str, Any] | None:
    """按店名/地名搜高德，选「名对得上」的那一条；对不上返回 None（不出地点卡）。

    返回 {name, address, location, type, distance_m, city}。第一眼就取对不上的那条 = 不出。
    """
    keyword = (keyword or "").strip()
    if not keyword or _BLOCKED_POI_RE.search(keyword):
        return None
    found = poi_recall._search(keyword, city or poi_recall.DEFAULT_CITY, location or "")
    if str(found.get("status")) != "1" or not found.get("results"):
        return None
    scored = []
    for poi in found.get("results") or []:
        score = _name_match(keyword, poi.get("name") or "")
        if score > 0:
            scored.append((score, poi))
    if not scored:
        return None
    scored.sort(key=lambda pair: -pair[0])
    poi = scored[0][1]
    type_full = str(poi.get("type") or "")
    type_short = type_full.split(";")[0].strip() if type_full else ""
    return {"name": poi.get("name") or "", "address": poi.get("address") or "",
            "location": poi.get("location") or "", "type": type_short,
            "type_full": type_full, "id": poi.get("id") or "",
            "distance_m": poi.get("distance_m"),
            "city": city or poi_recall.DEFAULT_CITY, "keyword": keyword}


def format_phone(number: str) -> str:
    """18618232392 → 186 1823 2392。"""
    digits = re.sub(r"[^0-9]", "", number or "")
    if len(digits) == 11:
        return digits[:3] + " " + digits[3:7] + " " + digits[7:]
    return number or ""