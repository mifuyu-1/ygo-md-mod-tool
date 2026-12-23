# -*- coding: utf-8 -*-
"""
功能B：卡图索引扫描、查询、预览、单图替换

索引的权威来源是 Bundle 自带的 container 资源清单：
  assets/resources[/assetbundle]/card/images/illust/(common|tcg|ocg)/.../<id>.bmp
只收录该路径下的 512x512 / 512x1024 贴图，彻底排除图标、3D 材质、卡框、
活动资源等同名数字贴图。资源分布在两个根目录：
  local  = LocalData\\<玩家>\\0000（按需下载）
  stream = masterduel_Data\\StreamingAssets\\AssetBundle（随安装包下发，含老牌经典卡）
"""
import hashlib
import io
import json
import sqlite3
import struct
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import UnityPy
from PIL import Image
from UnityPy.enums import ClassIDType

from core import (CARDS_JSON, GAME_NAMES_JSON, INDEX_DB, Manifest, Paths,
                  ROOT_LOCAL, ROOT_STREAM, _effective_backup, write_bundle_bytes)

ILLUST_MARKER = "card/images/illust/"
KIND_RANK = {"common": 0, "tcg": 1, "ocg": 2}
ROOT_RANK = {ROOT_LOCAL: 0, ROOT_STREAM: 1}


# ---------------- 索引数据库 ----------------

def init_db(db_path: Path = INDEX_DB) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    cols = conn.execute("PRAGMA table_info(cards)").fetchall()
    if cols:
        names = [c[1] for c in cols]
        # v1 旧结构（无 root/path_id，按贴图名猜测)必须重建
        if "root" not in names or "path_id" not in names:
            conn.execute("DROP TABLE cards")
        elif "over" not in names:
            # 旧库补列：默认 0，重建索引后才有准确值
            conn.execute("ALTER TABLE cards ADD COLUMN over INTEGER DEFAULT 0")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS cards(
            card_id TEXT NOT NULL,
            root TEXT NOT NULL,
            rel_path TEXT NOT NULL,
            path_id INTEGER,
            width INT, height INT, format INT, mip INT, kind TEXT,
            over INTEGER DEFAULT 0,
            PRIMARY KEY (card_id, root, rel_path, path_id)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_cards_id ON cards(card_id)")
    conn.execute("CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT)")
    conn.commit()
    return conn


def get_index_count(conn) -> int:
    """可浏览的不同卡号数量"""
    try:
        return conn.execute("SELECT COUNT(DISTINCT card_id) FROM cards").fetchone()[0]
    except Exception:
        return 0


def _illust_kind(key: str) -> str | None:
    for k in ("common", "tcg", "ocg"):
        if f"/{k}/" in key:
            return k
    return None


def _inspect_bundle(root: str, path: Path) -> list[tuple]:
    """检查单个 Bundle，依据 container 清单返回卡图记录"""
    rows = []
    rel = f"{path.parent.name}/{path.name}"
    try:
        env = UnityPy.load(str(path))
        for key in env.container.keys():
            if ILLUST_MARKER not in key or "_info" in key:
                continue
            kind = _illust_kind(key)
            if kind is None:
                continue
            stem = key.split("/")[-1].split(".")[0]
            try:
                ptr = env.container[key]
                if ptr.type.name != "Texture2D":
                    continue
                t = ptr.read()
            except Exception:
                continue
            # 卡图只有 512x512（常规）、512x1024（竖版/压缩存放的超框）与
            # 704x1024（本工具制作的超框整卡图，原生版式宽度）三种
            if t.m_Width not in (512, 704) or t.m_Height not in (512, 1024):
                continue
            cid = t.m_Name if getattr(t, "m_Name", "").isdigit() else stem
            if not cid.isdigit():
                continue
            # 超框美术：完整卡面，官方是 .png，本工具写入的是 704 宽整卡图
            over = 1 if t.m_Height == 1024 and (
                key.lower().endswith(".png") or t.m_Width >= 704) else 0
            rows.append((cid, root, rel, int(ptr.path_id),
                         t.m_Width, t.m_Height, int(t.m_TextureFormat),
                         getattr(t, "m_MipCount", 0), kind, over))
    except Exception:
        pass
    return rows


def scan_index(paths: Paths, progress_cb=None, workers: int = 8) -> dict:
    """
    多线程扫描 local + stream 两个根，重建索引。
    返回 {"rows": 记录数, "ids": 不同卡号数}。
    """
    jobs = [(ROOT_LOCAL, f) for f in paths.data_dir.rglob("*") if f.is_file()]
    if paths.stream_dir.exists():
        jobs += [(ROOT_STREAM, f) for f in paths.stream_dir.rglob("*") if f.is_file()]
    total = len(jobs)

    conn = init_db()
    conn.execute("DELETE FROM cards")
    batch, found, done = [], 0, 0

    def flush():
        nonlocal batch, found
        if batch:
            conn.executemany(
                "INSERT OR REPLACE INTO cards"
                "(card_id,root,rel_path,path_id,width,height,format,mip,kind,over)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)", batch)
            found += len(batch)
            batch.clear()

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [pool.submit(_inspect_bundle, root, f) for root, f in jobs]
        for fut in as_completed(futs):
            batch.extend(fut.result())
            done += 1
            if len(batch) >= 500:
                flush()
            if progress_cb and done % 200 == 0:
                progress_cb(done, total)
    flush()
    conn.execute("INSERT OR REPLACE INTO meta VALUES ('total_files', ?)", (str(total),))
    conn.commit()
    ids = conn.execute("SELECT COUNT(DISTINCT card_id) FROM cards").fetchone()[0]
    conn.close()
    if progress_cb:
        progress_cb(total, total)
    return {"rows": found, "ids": ids}


# ---------------- 查询 ----------------

def index_ready() -> bool:
    """索引库是否已有数据（整包替换前据此提示镜像同步可用性）"""
    try:
        conn = init_db()
        n = conn.execute("SELECT COUNT(*) FROM cards").fetchone()[0]
        conn.close()
        return n > 0
    except Exception:
        return False


def get_card_rows(conn, card_id: str) -> list[dict]:
    """一张卡的全部卡图资源（可能跨根/多版本），按 根(local优先) 与 版本(common优先) 排序"""
    cur = conn.execute(
        "SELECT root, rel_path, path_id, width, height, format, mip, kind, over "
        "FROM cards WHERE card_id=?", (str(card_id),))
    rows = [dict(root=r[0], rel=r[1], path_id=r[2], w=r[3], h=r[4],
                 fmt=r[5], mip=r[6], kind=r[7], over=bool(r[8])) for r in cur.fetchall()]
    rows.sort(key=lambda r: (ROOT_RANK.get(r["root"], 9), KIND_RANK.get(r["kind"], 9)))
    return rows


def pick_preferred(rows: list[dict]) -> dict | None:
    return rows[0] if rows else None


def official_card_ids(conn, ordered_ids: list[str]) -> list[str]:
    """按 CARD_Prop 顺序，返回在索引里有卡图的卡号（即游戏已实装且有图的卡）"""
    if not ordered_ids:
        return [r[0] for r in conn.execute(
            "SELECT DISTINCT card_id FROM cards ORDER BY CAST(card_id AS INT)")]
    have = {r[0] for r in conn.execute("SELECT DISTINCT card_id FROM cards")}
    return [cid for cid in ordered_ids if cid in have]


def browse_card_ids(conn, ordered_ids: list[str]) -> list[str]:
    """浏览列表用：已实装卡 + 索引里的超框专用 ID（后者常不在 CARD_Prop）。
    不含其它未实装条目，避免列表膨胀。"""
    base = official_card_ids(conn, ordered_ids)
    try:
        over_ids = {r[0] for r in conn.execute(
            "SELECT DISTINCT card_id FROM cards WHERE over=1")}
    except sqlite3.OperationalError:
        return base
    known = set(base)
    extra = sorted((c for c in over_ids if c not in known), key=lambda x: int(x))
    return base + extra


# ---------------- 超框登记表 ----------------

# of_card_asset 所在的 gate bundle（游戏更新后 ID 可能变化，找不到就返回空表）
GATE_KNOWN_IDS = ("99f84cce",)


def load_overframe_map(paths: Paths) -> dict:
    """读取 of_card_asset：{超框美术ID: 原图ID}。用于把超框 ID 关联到原卡名。"""
    if not paths or not paths.data_dir:
        return {}
    gate = None
    for gid in GATE_KNOWN_IDS:
        cand = paths.data_dir / gid[:2] / gid
        if cand.is_file():
            gate = cand
            break
    if gate is None:
        return {}
    try:
        env = UnityPy.load(str(gate))
        for o in env.objects:
            if o.type.name != "TextAsset":
                continue
            d = o.read()
            if d.m_Name != "of_card_asset":
                continue
            raw = d.m_Script
            if isinstance(raw, str):
                raw = raw.encode("utf-8", "surrogateescape")
            raw = bytes(raw)
            return {str(struct.unpack_from("<H", raw, i)[0]):
                    str(struct.unpack_from("<H", raw, i + 2)[0])
                    for i in range(0, len(raw) - 3, 4)}
    except Exception:
        pass
    return {}


# ---------------- 卡名库 ----------------

def load_card_names() -> dict:
    """加载可选的旧版卡号→卡名 JSON"""
    if CARDS_JSON.exists():
        try:
            return json.loads(CARDS_JSON.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def load_game_names() -> tuple[dict, list[str]]:
    """加载官方卡名 game_card_names.json。
    返回 ({card_id: {cn,en,ja}}, [按 Prop 顺序的 card_id])；文件不存在时回退旧库。"""
    if GAME_NAMES_JSON.exists():
        try:
            data = json.loads(GAME_NAMES_JSON.read_text(encoding="utf-8"))
            ordered = data.get("__ids__", [])
            names = {k: v for k, v in data.items()
                     if k != "__ids__" and isinstance(v, dict)}
            return names, ordered
        except Exception:
            pass
    # 回退：旧的第三方完整卡名库（键名 jp）
    old_full = Path(CARDS_JSON).parent / "card_names_full.json"
    if old_full.exists():
        try:
            data = json.loads(old_full.read_text(encoding="utf-8"))
            out = {}
            for cid, v in data.items():
                out[cid] = {"cn": v.get("cn", ""), "en": v.get("en", ""),
                            "ja": v.get("ja", "") or v.get("jp", "")}
            return out, []
        except Exception:
            pass
    return {}, []


# ---------------- 已替换状态（走索引，免解析 Bundle） ----------------

_modded_cache: dict = {}


def get_modded_card_ids(conn, manifest_entries: dict) -> set[str]:
    """清单中的文件 -> 卡号集合（经索引反查，含 stream 根）"""
    key = tuple(sorted(manifest_entries.keys()))
    if _modded_cache.get("key") == key:
        return _modded_cache["ids"]
    ids = set()
    if key:
        rels = list(key)
        # 兼容旧版裸 rel（local）
        norm = ["local/" + r if r.split("/", 1)[0] not in (ROOT_LOCAL, ROOT_STREAM) else r
                for r in rels]
        for i in range(0, len(norm), 400):
            chunk = norm[i:i + 400]
            ph = ",".join("?" * len(chunk))
            cur = conn.execute(
                f"SELECT DISTINCT card_id FROM cards WHERE root||'/'||rel_path IN ({ph})",
                chunk)
            ids.update(r[0] for r in cur.fetchall())
    _modded_cache.clear()
    _modded_cache.update(key=key, ids=ids)
    return ids


def invalidate_replaced_cache():
    """替换/还原后调用，使缓存失效"""
    global _name_index_cache
    _modded_cache.clear()
    _name_index_cache = None


def rel_card_map(conn, rels) -> dict[str, str]:
    """清单相对路径 → 卡号，用于还原时按卡联动全部 Bundle。
    rel 兼容 local/xx/hash、stream/xx/hash 与旧版裸 xx/hash。"""
    norm = {r: (r if r.split("/", 1)[0] in (ROOT_LOCAL, ROOT_STREAM)
                else f"{ROOT_LOCAL}/{r}") for r in rels}
    vals = list(norm.values())
    found = {}
    for i in range(0, len(vals), 400):
        chunk = vals[i:i + 400]
        ph = ",".join("?" * len(chunk))
        for full, cid in conn.execute(
                f"SELECT root||'/'||rel_path, card_id FROM cards "
                f"WHERE root||'/'||rel_path IN ({ph})", chunk):
            found[full] = cid
    return {r: found[n] for r, n in norm.items() if n in found}


# ---------------- 卡图读取与替换 ----------------

def refresh_bundles(paths: Paths, rels) -> int:
    """只重扫指定的几个 Bundle，更新尺寸和 over 标记。

    超框写入后调用：整表重建太慢，但不刷新的话索引里还是旧的 512×512，
    浏览页和状态栏会一直显示成“没改”。

    over 只按原版规则判定（.png container 或宽 704），不因为本工具改过就
    标成超框——普通卡做成超框之后仍然是普通卡。
    """
    items = [str(r).replace('\\', '/') for r in (rels or []) if r]
    if not items:
        return 0
    conn = init_db()
    n = 0
    try:
        for full in dict.fromkeys(items):
            if '/' not in full:
                continue
            root, rel = full.split('/', 1)
            path = paths.bundle_path(full)
            if not path.is_file():
                # 文件已被删掉（新增文件还原时删除）：索引里的旧记录也要清掉，
                # 否则浏览页还按已删除的竖图显示
                conn.execute("DELETE FROM cards WHERE root=? AND rel_path=?",
                             (root, rel))
                continue
            rows = _inspect_bundle(root, path)
            conn.execute("DELETE FROM cards WHERE root=? AND rel_path=?",
                         (root, rel))
            if rows:
                conn.executemany(
                    "INSERT OR REPLACE INTO cards"
                    "(card_id,root,rel_path,path_id,width,height,format,mip,kind,over)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
                n += len(rows)
        conn.commit()
    finally:
        conn.close()
    invalidate_replaced_cache()
    return n


def _find_texture(env, path_id: int):
    for obj in env.objects:
        if obj.type == ClassIDType.Texture2D and obj.path_id == path_id:
            return obj.read()
    # 兜底：path_id 对不上时取 bundle 内第一张纯数字贴图
    for obj in env.objects:
        if obj.type == ClassIDType.Texture2D:
            t = obj.read()
            if getattr(t, "m_Name", "").isdigit():
                return t
    return None


# 超框美术的实际版式是 704×1024（与卡片比例一致）。官方贴图横向压缩成 512×1024 存放；
# 本工具写入的超框贴图保持 704×1024。预览/导出一律按 704×1024 还原，否则整张卡会被压扁
OVERFRAME_W, OVERFRAME_H = 704, 1024


def read_card_art(paths: Paths, root: str, rel: str, path_id: int | None = None,
                  overframe: bool = False, keep_alpha: bool = False):
    """从指定根目录读取卡图（用于预览）。
    overframe=True 用于超框美术，需按游戏内展示还原两点：
      1) alpha 是游戏端合成用遮罩（框外溢出部分/效果框延续），不是透明度 → 置为不透明；
      2) 官方贴图把 704×1024 横向压缩成 512×1024 存放 → 拉伸回卡片比例，否则看起来被压扁
    keep_alpha=True 时保留遮罩 alpha，交给调用方合成（双层超框预览用）。"""
    base = paths.data_dir if root == ROOT_LOCAL else paths.stream_dir
    bundle = base / rel
    if not bundle.exists():
        return None
    env = UnityPy.load(str(bundle))
    img = None
    if path_id is not None:
        tex = _find_texture(env, int(path_id))
        if tex is not None:
            img = tex.image
    if img is None:
        for obj in env.objects:
            if obj.type == ClassIDType.Texture2D:
                img = obj.read().image
                break
    if img is not None and overframe:
        img = img.convert("RGBA")
        if not keep_alpha:
            img.putalpha(255)
        if img.size != (OVERFRAME_W, OVERFRAME_H):
            img = img.resize((OVERFRAME_W, OVERFRAME_H), Image.LANCZOS)
    return img


# ---------------- 同名同图卡号（区域双建档） ----------------

_name_index_cache = None


def _name_index() -> dict:
    """(简中, 英, 日) 全等卡名 → 卡号列表"""
    global _name_index_cache
    if _name_index_cache is None:
        names, _ = load_game_names()
        idx = {}
        for cid, v in names.items():
            key = (v.get("cn", ""), v.get("en", ""), v.get("ja", ""))
            if not key[0] or key[0] == "未知":
                continue
            idx.setdefault(key, []).append(cid)
        _name_index_cache = idx
    return _name_index_cache


def _bundle_pixel_md5(path: Path, path_id: int | None) -> str | None:
    """Bundle 内指定贴图的像素 MD5（解码为 RGBA 后计算，与压缩格式无关）"""
    try:
        env = UnityPy.load(io.BytesIO(Path(path).read_bytes()))
        for obj in env.objects:
            if obj.type != ClassIDType.Texture2D:
                continue
            if path_id is not None and obj.path_id != path_id:
                continue
            t = obj.read()
            # 普通卡图 512×512；官方超框压缩存放 512×1024；本工具写入的超框是 704×1024
            if (t.m_Width, t.m_Height) not in ((512, 512), (512, 1024), (704, 1024)):
                continue
            return hashlib.md5(t.image.convert("RGBA").tobytes()).hexdigest()
    except Exception:
        return None
    return None


def _row_fingerprint(paths: Paths, row: dict) -> str | None:
    """卡图行的像素指纹；有备份时读备份，替换后仍能取到原图"""
    full_rel = f"{row['root']}/{row['rel']}"
    bak = _effective_backup(paths, full_rel)
    p = bak if bak.exists() else paths.bundle_path(full_rel)
    if not p.exists():
        return None
    return _bundle_pixel_md5(p, int(row["path_id"]))


def same_art_card_ids(paths: Paths, conn, card_id: str,
                      max_candidates: int = 20) -> list[str]:
    """找出与 card_id 卡名完全相同、且首选卡图像素完全一致的其它卡号。
    用于区域双建档（3171/22089 这类）联动替换、联动还原；异画因图不同不会命中。"""
    names, _ = load_game_names()
    info = names.get(str(card_id))
    if not info:
        return []
    key = (info.get("cn", ""), info.get("en", ""), info.get("ja", ""))
    if not key[0] or key[0] == "未知":
        return []
    cand = [i for i in _name_index().get(key, []) if i != str(card_id)]
    if not cand or len(cand) > max_candidates:
        return []
    rows = get_card_rows(conn, card_id)
    if not rows:
        return []
    base = _row_fingerprint(paths, rows[0])
    if not base:
        return []
    out = []
    for cid in cand:
        for r in get_card_rows(conn, cid):
            if _row_fingerprint(paths, r) == base:
                out.append(cid)
                break
    return out


# ---------------- 卡图写入 ----------------

def _write_texture_rgba32(tex, img: Image.Image):
    """把 PIL 图片写入 Texture2D（RGBA32，保持原尺寸，含 512x1024 竖版图）"""
    img = img.convert("RGBA").resize((tex.m_Width, tex.m_Height), Image.LANCZOS)
    data = img.transpose(Image.Transpose.FLIP_TOP_BOTTOM).tobytes()
    tex.image_data = data
    tex.m_CompleteImageSize = len(data)
    tex.m_TextureFormat = 4  # RGBA32
    if getattr(tex, "m_MipCount", None) is not None:
        tex.m_MipCount = 1
    if getattr(tex, "m_MipMap", None) is not None:
        tex.m_MipMap = False
    if getattr(tex, "m_StreamData", None) is not None:
        tex.m_StreamData.path = ""
        tex.m_StreamData.offset = 0
        tex.m_StreamData.size = 0
    tex.save()


def replace_card_art(paths: Paths, manifest: Manifest, conn, card_id: str,
                     img: Path | Image.Image, extra_ids: list[str] | None = None) -> int:
    """
    用本地图片替换该卡的全部卡图资源（local/stream、common/tcg/ocg 一并替换，
    保证游戏无论走哪个根/地区版本都显示新图）。各 Bundle 只备份一次。
    同名同图的其它卡号（区域双建档，如 3171/22089）默认一起替换；异画不受影响。
    img 可以是图片路径，也可以是已裁剪好的 PIL Image。
    返回替换的 Bundle 数。
    """
    ids = [str(card_id)]
    if extra_ids is None:
        extra_ids = same_art_card_ids(paths, conn, card_id)
    ids += [str(i) for i in extra_ids if str(i) != str(card_id)]
    src = img if isinstance(img, Image.Image) else Image.open(img)
    done_keys = set()
    count = 0
    for cid in ids:
        for row in get_card_rows(conn, cid):
            full_rel = f"{row['root']}/{row['rel']}"
            if full_rel in done_keys:
                continue
            done_keys.add(full_rel)
            base = paths.data_dir if row["root"] == ROOT_LOCAL else paths.stream_dir
            bundle = base / row["rel"]
            if not bundle.exists():
                continue
            env = UnityPy.load(str(bundle))
            tex = _find_texture(env, int(row["path_id"]))
            if tex is None:
                continue
            _write_texture_rgba32(tex, src)
            data = env.file.save()
            if isinstance(data, str):
                data = data.encode("latin-1")
            write_bundle_bytes(paths, manifest, full_rel, bytes(data))
            count += 1
    return count


def export_card_art(paths: Paths, root: str, rel: str, out_path: Path,
                    path_id: int | None = None, overframe: bool = False) -> bool:
    """导出当前卡图为 PNG（overframe=True 用于超框美术：去 alpha 遮罩并还原 704×1024 比例）"""
    img = read_card_art(paths, root, rel, path_id, overframe=overframe)
    if img is None:
        return False
    img.save(out_path)
    return True


# ---------------- 整包替换后的镜像 Bundle 同步 ----------------

def sync_mirror_bundles(paths: Paths, manifest: Manifest, mod_files: list[dict],
                       conn=None, progress_cb=None) -> int:
    """
    Mod 整包覆盖后同步同一卡号的其他 Bundle（含 stream 根与 tcg/ocg 版本）。
    mod_files: [{rel: 裸rel(local), path: mod包源文件或已在游戏目录的路径}]
    """
    if conn is None:
        conn = init_db()
        own_conn = True
    else:
        own_conn = False

    # 1. 从 mod 包读出 {card_id: PIL 图}
    mod_images: dict[str, Image.Image] = {}
    replaced_rels = set()
    for mf in mod_files:
        rel = mf["rel"]
        full_rel = rel if rel.split("/", 1)[0] in (ROOT_LOCAL, ROOT_STREAM) \
            else f"{ROOT_LOCAL}/{rel}"
        replaced_rels.add(full_rel)
        fp = mf.get("path")
        try:
            env = UnityPy.load(str(fp))
            for obj in env.objects:
                if obj.type == ClassIDType.Texture2D:
                    t = obj.read()
                    if t.m_Name and t.m_Name.isdigit():
                        mod_images[t.m_Name] = t.image
        except Exception:
            pass

    if not mod_images:
        if own_conn:
            conn.close()
        return 0

    # 1.5 同名同图卡号联动：mod 只覆盖了一个卡号时，另一个卡号也写入同一张图
    #     （原图指纹优先取备份，因此即使本包已覆盖也能比对）
    for cid in list(mod_images):
        for tid in same_art_card_ids(paths, conn, cid):
            mod_images.setdefault(tid, mod_images[cid])

    # 2. 索引反查这些卡号的全部其他 Bundle
    targets: dict[tuple[str, str], list[tuple[str, int]]] = {}
    for cid, img in mod_images.items():
        for row in get_card_rows(conn, cid):
            full_rel = f"{row['root']}/{row['rel']}"
            if full_rel in replaced_rels:
                continue
            targets.setdefault((row["root"], row["rel"]), []).append((cid, int(row["path_id"])))

    total = len(targets)
    if total == 0:
        if own_conn:
            conn.close()
        return 0

    # 3. 逐个重打包
    count = 0
    for (root, rel), entries in targets.items():
        base = paths.data_dir if root == ROOT_LOCAL else paths.stream_dir
        bundle = base / rel
        if not bundle.exists():
            continue
        try:
            env = UnityPy.load(str(bundle))
            touched = False
            idmap = {pid: cid for cid, pid in entries}
            for obj in env.objects:
                if obj.type == ClassIDType.Texture2D and obj.path_id in idmap:
                    _write_texture_rgba32(obj.read(), mod_images[idmap[obj.path_id]])
                    touched = True
            if touched:
                data = env.file.save()
                if isinstance(data, str):
                    data = data.encode("latin-1")
                write_bundle_bytes(paths, manifest, f"{root}/{rel}", bytes(data))
                count += 1
        except Exception:
            pass
        if progress_cb:
            progress_cb(count, total)
    if own_conn:
        conn.close()
    return count
