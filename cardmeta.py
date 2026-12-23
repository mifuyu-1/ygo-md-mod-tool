# -*- coding: utf-8 -*-
"""卡牌元数据（卡种 / 等级 / 种族 / 属性）本地缓存。

游戏客户端本身不保存这些字段（由服务器下发），所以从公开卡表一次性拉取：
ygocdb 的 cards.zip 里每张卡带 cid（就是游戏内部卡号）与 data.type /
data.level / data.race / data.attribute。只保留筛选要用的四个数字，
压缩存成本地 ``card_meta.json.gz``，之后完全离线。该文件不进 Git。
"""
import gzip
import io
import json
import urllib.request
import zipfile
from pathlib import Path

import core

META_PATH = core.TOOL_DIR / "card_meta.json.gz"
META_URL = "https://ygocdb.com/api/v0/cards.zip"
_UA = {"User-Agent": "Mozilla/5.0"}

# 卡种：ygopro type 位掩码
KINDS = [
    ("全部", 0),
    ("怪兽", 0x1),
    ("魔法", 0x2),
    ("陷阱", 0x4),
    ("仪式", 0x80),
    ("融合", 0x40),
    ("同调", 0x1000),
    ("超量", 0x800000),
    ("连接", 0x4000000),
    ("灵摆", 0x1000000),
]
# 属性：ygopro attribute 位掩码
ATTRS = [
    ("全部", 0),
    ("光", 0x10), ("暗", 0x20), ("地", 0x01), ("水", 0x02),
    ("炎", 0x04), ("风", 0x08), ("神", 0x40),
]
# 种族：ygopro race 位掩码
RACES = [
    ("全部", 0),
    ("战士", 0x1), ("魔法师", 0x2), ("天使", 0x4), ("恶魔", 0x8),
    ("不死", 0x10), ("机械", 0x20), ("水族", 0x40), ("炎族", 0x80),
    ("岩石", 0x100), ("鸟兽", 0x200), ("植物", 0x400), ("昆虫", 0x800),
    ("雷", 0x1000), ("龙", 0x2000), ("兽", 0x4000), ("兽战士", 0x8000),
    ("恐龙", 0x10000), ("鱼", 0x20000), ("海龙", 0x40000), ("爬虫类", 0x80000),
    ("念动力", 0x100000), ("幻神兽", 0x200000), ("幻龙", 0x400000),
    ("电子界", 0x800000), ("幻想魔", 0x1000000),
]
# 等级 / 阶级 / 连接数
LEVELS = ["全部"] + [str(i) for i in range(1, 14)]

_cache = {"mtime": None, "data": {}}


def available() -> bool:
    try:
        return META_PATH.is_file() and META_PATH.stat().st_size > 0
    except OSError:
        return False


def load() -> dict:
    """{卡号(int): {"t":卡种位, "lv":等级, "r":种族位, "a":属性位}}"""
    try:
        st = META_PATH.stat()
    except OSError:
        _cache.update(mtime=None, data={})
        return {}
    key = (st.st_mtime_ns, st.st_size)
    if _cache["mtime"] == key:
        return _cache["data"]
    try:
        with gzip.open(META_PATH, "rt", encoding="utf-8") as f:
            raw = json.load(f)
        data = {int(k): v for k, v in raw.items()}
    except (OSError, ValueError):
        data = {}
    _cache.update(mtime=key, data=data)
    return data


def download(progress_cb=None) -> int:
    """拉取并保存卡表，返回收录条数。"""
    req = urllib.request.Request(META_URL, headers=_UA)
    with urllib.request.urlopen(req, timeout=180) as r:
        blob = r.read()
    if progress_cb:
        progress_cb(f"已下载 {len(blob) / 1048576:.1f} MB，解析中")
    cards = json.loads(zipfile.ZipFile(io.BytesIO(blob)).read("cards.json"))
    out = {}
    for v in cards.values():
        cid = v.get("cid")
        d = v.get("data")
        if not cid or not d:
            continue
        out[str(int(cid))] = {
            "t": int(d.get("type") or 0),
            "lv": int(d.get("level") or 0),
            "r": int(d.get("race") or 0),
            "a": int(d.get("attribute") or 0),
        }
    META_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(str(META_PATH) + ".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        json.dump(out, f, separators=(",", ":"))
    tmp.replace(META_PATH)
    if progress_cb:
        progress_cb(f"卡牌数据 {len(out)} 条")
    _cache.update(mtime=None, data={})
    return len(out)


def match(meta: dict, kind: int, attr: int, race: int, level: str) -> bool:
    """按当前筛选条件判断一张卡是否命中；meta 为空表示没有数据。"""
    if not (kind or attr or race or level != "全部"):
        return True
    if not meta:
        return False
    t = int(meta.get("t") or 0)
    if kind and not (t & kind):
        return False
    if attr and not (int(meta.get("a") or 0) & attr):
        return False
    if race and not (int(meta.get("r") or 0) & race):
        return False
    if level != "全部":
        # 灵摆卡把刻度塞进高位，等级取低 16 位
        lv = int(meta.get("lv") or 0) & 0xFFFF
        if lv != int(level):
            return False
    return True
