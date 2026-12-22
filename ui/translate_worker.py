"""翻译 Worker 线程 — 支持分块、批量、取消"""

import os
import re
import time
import asyncio
import fitz  # PyMuPDF

from PyQt5.QtCore import QThread, pyqtSignal

# v2.3.27 (issue #29): 工作线程栈大小。
# macOS 主线程栈有 8MB，但 QThread 子线程用系统默认（约 512KB）。翻译大文档时
# PDF 解析递归一深就把子线程栈撑爆，撞到栈守护页 → EXC_BAD_ACCESS(SIGBUS)
# 整个程序硬崩，连 Python 的 RecursionError 都来不及抛（实测子线程递归还没到
# Python 默认上限 1000 就已经 SIGBUS 了），用户看到的就是"意外退出"。
# 500 多页 / 25MB 的 PDF 正好能触发。这里给工作线程显式留足栈空间；栈是虚拟地址
# 预留，不实际占物理内存，设大不会增加内存开销。
WORKER_STACK_SIZE = 64 * 1024 * 1024  # 64MB


def _table_cell_should_translate(text: str) -> bool:
    """判断表格单元格文字是否需要翻译（跳过纯数字/日期/编号/单字符），
    和 core/site-packages/pdf2zh/high_level.py 里 Win 端的 _should_translate 逻辑一致。
    没有这层过滤时纯数字单元格（如 "893"）会被送进翻译服务，偶尔被曲解成
    "第893章"这类无意义结果。
    v2.3.14: 学术表格里统计区间/置信区间常见写法（如 "87.2 (81.8–91.2)"）用的是
    半字线 – 而不是普通连字符 -，加上括号，原来的正则接不住，被当成"需要翻译"
    送进 Google 翻译——数字部分翻译器不会真的翻，但经常会顺手把换行/空格重新
    排版一下（比如去掉数字和括号之间的换行），导致 translated != 原文本，
    又触发白底覆盖+重新插入，新插入的文字用了不同的自动换行方式，和相邻单元格
    的内容挤在一起变成乱码堆。把这类"纯统计数值+区间符号"也一并识别成不需要
    翻译，从根上避免这次没意义的覆盖重排。"""
    if not text or not text.strip():
        return False
    t = text.strip()
    if len(t) <= 1:
        return False
    if re.match(r'^[+\-–—±()\[\]~\d.,\s%/:\-]+$', t):
        return False
    return True


def _table_cell_rotation_and_size(page, rect):
    """判断表格单元格里的文字排版方向 + 原始字号，一次 get_text 扫描顺带都拿到。
    返回 (rotate, ref_size) 或 (None, None)（拿不到可靠方向/字号，或同一格里混了
    不同方向时——大概率是 find_tables 格子边界不准，交给调用方跳过不处理）。
    ref_size 用原文里出现过的最大字号，插入译文时以它封顶——之前每个格子完全
    独立按译文长度反推字号，同一张表里长短不一的译文算出来的字号差异很大，
    看起来东一块大字西一块小字，比原表格乱很多；原表格本身字号通常是统一的，
    直接拿原字号当上限更接近原版观感。
    v2.3.14 (issue #28 后续): 论文里常见整张表格转 90° 排版（不只是列标题旋转，
    数据单元格本身也是转向的——之前只验证过标题行旋转，误以为数据格是水平的）。
    这类表格如果不加区分地把提取到的文字横排插入回去，会跟原有竖排内容方向不一致、
    版式全乱。这里用 PyMuPDF 提取到的文字行方向向量 dir 判断朝向，再插入时按同样
    角度旋转译文，保持和原表格一致的排版方向，而不是简单跳过整张表不翻译。
    dir≈(±1,0) 水平；dir≈(0,-1)（PyMuPDF 图像坐标系，文字从下往上走）对应
    insert_textbox 的 rotate=90；dir≈(0,1) 对应 rotate=270。
    v2.3.14 修正：第一版按"整句顺序读出来对不对"判断，结果和 270 判反了——
    对中文这种每个字本身方向对称的文字，顺序读得通不代表每个字"正立"方向对，
    实测拿原表格里未改动的英文原文字符(如"Model"/"IDx-DR")逐字对比朝向才发现
    刚好反了，插入译文单个字都是倒着立的，和原表格其他没被覆盖的旋转内容缺一撞就
    出现"有的顺时针有的逆时针"的观感。
    """
    d = page.get_text("dict", clip=rect)
    dirs = set()
    max_size = 0
    for blk in d.get("blocks", []):
        for ln in blk.get("lines", []):
            dx, dy = ln.get("dir", (1.0, 0.0))
            if abs(dx) >= abs(dy):
                dirs.add(180 if dx < 0 else 0)
            else:
                dirs.add(90 if dy < 0 else 270)
            for sp in ln.get("spans", []):
                max_size = max(max_size, sp.get("size", 0))
    if len(dirs) != 1 or max_size <= 0:
        return None, None  # 没有文字，或者同一格里混了不止一种方向(大概率是 find_tables 格子边界不准)，不处理
    return dirs.pop(), max_size


# v2.3.15: 部分学术 PDF 里的数学符号（≥、°等）用专门的嵌入子集字体单独排版，
# 但那个字体自带的 ToUnicode 映射表是错的——PyMuPDF/pdfminer 按它提取出来的
# 字符跟视觉上看到的完全对不上（比如"≥"被映射成"$"）。这是源 PDF 本身的字体
# 缺陷（"45°"提取出来是"�"也是同一类问题），没法在提取阶段"猜对"原字符，
# 但可以用一个可靠信号识别"这个字符大概率是错的"：真的用来打印美元金额的字体
# 通常也会用来排正文里其他文字/数字，而这种坏映射字体整份文档里从头到尾只
# 出现过这一个字符——同一个 embedded 子集字体如果只产出"$"，几乎不可能是
# 巧合，只会是"这个字体只内嵌了一个字形，凑巧被错误映射成了$"。命中这个特征
# 才做替换，不会误伤表格里真实的美元金额（那些走的是正文同一套字体）。
_SUSPECT_SYMBOL_FONT_MAP = {"$": "≥"}


def _detect_symbol_font_substitutions(doc):
    """扫一遍全文档的字体使用情况，找出"整份文档里只产出一种可疑符号字符"的
    嵌入字体，返回 {font_name: 应该替换成的正确字符}。只在命中这个强特征时才
    建议替换，避免误伤同名字体下混排的正常文字/真实美元金额。"""
    font_chars = {}
    for page in doc:
        d = page.get_text("dict")
        for blk in d.get("blocks", []):
            for ln in blk.get("lines", []):
                for sp in ln.get("spans", []):
                    font = sp.get("font", "")
                    txt = sp.get("text", "")
                    if not font or not txt:
                        continue
                    font_chars.setdefault(font, set()).update(txt.strip())
    subs = {}
    for font, chars in font_chars.items():
        if len(chars) == 1:
            only_char = next(iter(chars))
            if only_char in _SUSPECT_SYMBOL_FONT_MAP:
                subs[font] = _SUSPECT_SYMBOL_FONT_MAP[only_char]
    return subs


def _apply_symbol_font_fix(page, rect, text, symbol_subs):
    """如果这个格子的原文里混了命中 _detect_symbol_font_substitutions 的可疑字体，
    把提取出来的文字里对应的错误字符替换成真实字符，再拿去翻译——不然"ETDRS
    level ≥35"会被错误提取成"ETDRS level $35"，翻译引擎会把"$35"当成"35美元"
    翻，读起来莫名其妙，但内容本身并没有真的跟别的格子拼接/丢字。"""
    if not symbol_subs:
        return text
    d = page.get_text("dict", clip=rect)
    hit = set()
    for blk in d.get("blocks", []):
        for ln in blk.get("lines", []):
            for sp in ln.get("spans", []):
                font = sp.get("font", "")
                if font in symbol_subs:
                    hit.add(font)
    for font in hit:
        wrong_char = next(c for c, right in _SUSPECT_SYMBOL_FONT_MAP.items() if symbol_subs[font] == right)
        text = text.replace(wrong_char, symbol_subs[font])
    return text


def _table_cell_texts_equivalent(a: str, b: str) -> bool:
    """判断两段单元格文字是否"实质等价"（忽略空白/换行/破折号变体差异）。
    v2.3.14: 翻译服务经常对数字/符号为主的文本做无意义的格式重排（换行变空格、
    半字线变连字符等），如果只用严格字符串相等判断"是否需要重新插入"，会把这类
    格式抖动误判成"有实质变化"，导致没必要的白底覆盖+插入，反而和相邻单元格内容
    叠在一起。"""
    def _norm(s):
        s = re.sub(r'\s+', '', s.strip())  # 判等用途，直接去掉全部空白差异（不只是压缩）
        for dash in ('–', '—', '‐', '‑'):
            s = s.replace(dash, '-')
        return s
    return _norm(a) == _norm(b)


# ─── 语言 / 服务映射 ─────────────────────────────────────────

LANG_MAP = {
    "自动检测": "", "English": "en", "日本語": "ja",
    "한국어": "ko", "Français": "fr", "Deutsch": "de",
    "中文(简体)": "zh", "中文(繁體)": "zh-TW",
    "Русский": "ru", "Español": "es", "Italiano": "it",
}

SERVICE_MAP = {
    "Google 翻译": "google",
    "Bing 翻译": "bing",
    "DeepSeek": "deepseek",
    "DeepL": "deepl",
    "DeepLX": "deeplx",
    "OpenAI": "openai",
    "Azure": "azure",
    "AzureOpenAI": "azure-openai",
    "Gemini": "gemini",
    "Ollama": "ollama",
    "Xinference": "xinference",
    "Zhipu (智谱)": "zhipu",
    "Tencent (腾讯)": "tencent",
    "Dify": "dify",
    "AnythingLLM": "anythingllm",
    # Argos Translate 因离线包依赖（ctranslate2 等）过大未集成，桌面版不开放此服务
    # "Argos Translate": "argos",
    "Groq": "groq",
    "Grok": "grok",
    "Silicon": "silicon",
    # v2.3.43: 下面两个的值以前写成 "qwen-mt" / "openai-liked"，Mac 内核里没有这两个名字
    # （OpenAI 兼容在内核叫 openailiked；qwen-mt 是 Windows 1.9.9 内核才有的），选了就报
    # 「Unsupported translation service」。通义千问走 DashScope 的 OpenAI 兼容接口。
    # 打包前 scripts/check_service_map.py 会逐个核对这里的值在内核里都存在。
    "Ali Qwen": "openailiked",
    "OpenAI-liked": "openailiked",
}

PAGE_PRESETS = {
    "全部页面": None,
    "仅首页": [0],
    "前5页": list(range(0, 5)),
    "自定义": None,
}

OUTPUT_MODES = {
    "双语交替 (Dual)": "dual",
    "仅翻译 (Mono)": "mono",
    "左右并排 (Side by Side)": "side_by_side",
    "全部格式（单语+双语+并排）": "all",   # v2.3.40: 三种都保留
}


# v2.3.19: 之前正则把 Zotero 数据目录名写死成 "Zotero"（[Zz]otero/storage/），
# 但数据目录名用户可以随便改（设置里能选），比如 E:\Zotero文档\storage、
# D:\我的文献\storage、zotero-data\storage 等。改了名就匹配失败 → 判成非
# Zotero 文件 → 存储型附件也不回写。Zotero storage 的真正特征是
# "storage/<8位大小写字母数字 key>/"，父目录叫什么无所谓——只认这个特征，
# 不再写死父目录名。（万一误命中非 Zotero 的同构路径，后续 auto-link 会因
# 查不到条目而无害失败，不会写坏东西。）
_ZOTERO_STORAGE_RE = re.compile(r'[/\\]storage[/\\]([A-Za-z0-9]{8})[/\\]')


def detect_zotero_source(file_path: str):
    """检测文件是否来自 Zotero storage，返回 storage 子文件夹路径或 None。
    匹配 .../<任意数据目录名>/storage/XXXXXXXX/...（父目录名不限）。"""
    m = _ZOTERO_STORAGE_RE.search(file_path)
    if m:
        return file_path[:m.end()]
    return None


def get_zotero_item_key(file_path: str):
    """从 Zotero 路径提取 8 位 item key，如 'KSII2GGN'（父目录名不限）。"""
    m = _ZOTERO_STORAGE_RE.search(file_path)
    return m.group(1) if m else None


def _zotero_profile_dir():
    """定位 Zotero profile 目录（含 prefs.js），用于读取附件基目录设置。"""
    import glob, platform
    roots = []
    if platform.system() == "Darwin":
        roots.append(os.path.expanduser("~/Library/Application Support/Zotero/Profiles"))
    roots.append(os.path.expanduser("~/Zotero/Profiles"))
    for r in roots:
        hits = glob.glob(os.path.join(r, "*.default*"))
        if hits:
            return hits[0]
    return None


def _zotero_base_attachment_path():
    """读取 Zotero「链接附件基目录」(extensions.zotero.baseAttachmentPath)，
    没设则返回 None。ZotFile/Attanger/自定义基目录用户会用到。"""
    prof = _zotero_profile_dir()
    if not prof:
        return None
    prefs = os.path.join(prof, "prefs.js")
    if not os.path.isfile(prefs):
        return None
    try:
        with open(prefs, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if "baseAttachmentPath" in line:
                    m = re.search(r'"extensions\.zotero\.baseAttachmentPath"\s*,\s*"([^"]+)"', line)
                    if m:
                        return m.group(1).replace("\\\\", "\\")
    except Exception:
        pass
    return None


def _norm_zpath(p):
    import unicodedata
    return unicodedata.normalize("NFC", os.path.normcase(os.path.abspath(p)))


def _resolve_zotero_attachment_fullpath(path_val, key, data_dir, base_path):
    """itemAttachments.path → 磁盘完整路径（storage: / attachments:基目录 / 绝对 / data_dir 相对）"""
    if not path_val:
        return None
    if path_val.startswith("storage:"):
        return os.path.join(data_dir, "storage", key, path_val[len("storage:"):]) if data_dir else None
    if path_val.startswith("attachments:"):
        return os.path.join(base_path, path_val[len("attachments:"):]) if base_path else None
    if os.path.isabs(path_val):
        return path_val
    return os.path.join(data_dir, path_val) if data_dir else None


def find_zotero_key_by_path(file_path: str):
    """路径不在 Zotero/storage/ 下（链接文件型附件）时，去库里按解析后的完整路径反查 item key。"""
    import sqlite3
    data_dir = _find_zotero_data_dir()
    if not data_dir:
        return None
    db_path = os.path.join(data_dir, "zotero.sqlite")
    if not os.path.isfile(db_path):
        return None
    base_path = _zotero_base_attachment_path()
    target = _norm_zpath(file_path)
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro&immutable=1", uri=True)
        try:
            cur = conn.cursor()
            cur.execute("SELECT ia.path, i.key FROM itemAttachments ia JOIN items i ON i.itemID = ia.itemID WHERE ia.contentType = 'application/pdf'")
            for path_val, key in cur.fetchall():
                full = _resolve_zotero_attachment_fullpath(path_val, key, data_dir, base_path)
                if full and _norm_zpath(full) == target:
                    return key
        finally:
            conn.close()
    except Exception:
        pass
    return None


def get_zotero_item_key_ex(file_path: str):
    """先按路径抠（存储型附件，快），抠不到再去库里按路径反查（链接型附件）。"""
    return get_zotero_item_key(file_path) or find_zotero_key_by_path(file_path)


def _local_opener():
    """v2.3.2: 到 127.0.0.1 / localhost 的请求必须绕过系统 HTTP 代理
    (clash/v2ray/学术代理 等会把 loopback 请求转到外网返回 502 Bad Gateway)
    """
    import urllib.request
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def zotero_auto_link(item_key: str, file_path: str, title: str):
    """
    通过 pdf2zh-connector 插件将译文自动添加为 Zotero 附件。
    端点: POST http://127.0.0.1:23119/pdf2zh/attach
    返回 (success: bool, message: str)
    """
    import urllib.request
    import urllib.error
    import unicodedata
    import json
    # macOS 文件系统用 NFD，Python 默认 NFC，混用会导致 Zotero 找不到文件
    normalized_path = unicodedata.normalize('NFC', os.path.abspath(file_path))
    payload = json.dumps({
        "itemKey": item_key,
        "filePath": normalized_path,
        "title": title,
    }, ensure_ascii=False).encode("utf-8")
    try:
        req = urllib.request.Request(
            "http://127.0.0.1:23119/pdf2zh/attach",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with _local_opener().open(req, timeout=10) as resp:
            body = resp.read().decode("utf-8", errors="ignore")
            data = json.loads(body)
            if "error" in data:
                return False, f"Zotero 插件报错：{data['error']}"
            return True, (f"✅ 已同步到 Zotero(key={data.get('key','?')})"
                          " → 打开 Zotero 看原文献下的『Translated PDF』附件")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return False, "❌ Zotero 联动失败：插件未装或未启用 → 请下载最新 xpi 手动装"
        if e.code == 502:
            return False, "❌ Zotero 联动失败：HTTP 502 (代理拦截了 loopback 请求；已修，请重启 pdf2zh)"
        return False, f"❌ Zotero 联动失败：HTTP {e.code} {e.reason}"
    except urllib.error.URLError as e:
        return False, "❌ Zotero 联动失败：Zotero 未打开 → 请打开 Zotero 后重新翻译"
    except Exception as e:
        return False, f"❌ Zotero 联动失败：{str(e)[:120]}"


def zotero_plugin_installed():
    """检测 pdf2zh-connector 插件是否已安装"""
    import urllib.request
    try:
        req = urllib.request.Request("http://127.0.0.1:23119/pdf2zh/ping")
        # v2.3.2: 绕过系统代理
        with _local_opener().open(req, timeout=3) as resp:
            return resp.status == 200
    except Exception:
        return False


def _find_zotero_data_dir():
    """定位 Zotero 数据目录（含 zotero.sqlite）。
    v2.3.19: 权威优先——先认 prefs.js 里 Zotero 自己配置的活动数据目录
    (extensions.zotero.dataDir)，处理"用户把数据目录搬到别处、默认位置还残留旧库"
    的情况；prefs 没有或无效才回退到默认位置。"""
    import platform
    prof = _zotero_profile_dir()
    if prof:
        prefs = os.path.join(prof, "prefs.js")
        if os.path.isfile(prefs):
            try:
                with open(prefs, "r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        if "extensions.zotero.dataDir" in line and "user_pref" in line:
                            m = re.search(r'"extensions\.zotero\.dataDir"\s*,\s*"([^"]+)"', line)
                            if m:
                                d = m.group(1).replace("\\\\", "\\")
                                if os.path.isfile(os.path.join(d, "zotero.sqlite")):
                                    return d
            except Exception:
                pass
    candidates = [os.path.expanduser("~/Zotero")]
    if platform.system() == "Darwin":
        candidates.append(os.path.expanduser(
            "~/Library/Application Support/Zotero"))
    for d in candidates:
        if os.path.isfile(os.path.join(d, "zotero.sqlite")):
            return d
    return None


def resolve_zotero_items(item_ids):
    """从 Zotero SQLite 数据库把 itemID 列表解析为 PDF 文件路径列表。

    每个父条目只取最早的 PDF 附件（原始论文），跳过后来添加的翻译件。
    参数 item_ids: 数值型 item ID 列表（来自 zotero/item MIME）
    返回: PDF 绝对路径列表
    """
    import sqlite3
    data_dir = _find_zotero_data_dir()
    if not data_dir:
        return []
    db_path = os.path.join(data_dir, "zotero.sqlite")
    storage_dir = os.path.join(data_dir, "storage")
    pdfs = []
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro&immutable=1", uri=True)
        cur = conn.cursor()
        placeholders = ",".join("?" * len(item_ids))
        # 1) item_ids 本身是 PDF 附件的情况
        cur.execute(
            f"SELECT i.key, ia.path FROM items i "
            f"JOIN itemAttachments ia ON i.itemID = ia.itemID "
            f"WHERE ia.contentType = 'application/pdf' "
            f"AND i.itemID IN ({placeholders})",
            item_ids,
        )
        for key, path in cur.fetchall():
            pdf = _resolve_zotero_path(storage_dir, key, path)
            if pdf:
                pdfs.append(pdf)
        # 2) item_ids 是父条目 → 只取每个父条目最早的 PDF 子附件
        #    ORDER BY ia.itemID 确保最早添加的排在前面
        cur.execute(
            f"SELECT ia.parentItemID, i.key, ia.path FROM items i "
            f"JOIN itemAttachments ia ON i.itemID = ia.itemID "
            f"WHERE ia.contentType = 'application/pdf' "
            f"AND ia.parentItemID IN ({placeholders}) "
            f"ORDER BY ia.itemID",
            item_ids,
        )
        seen_parents = set()
        for parent_id, key, path in cur.fetchall():
            if parent_id in seen_parents:
                continue  # 跳过同一父条目的后续附件（翻译件）
            pdf = _resolve_zotero_path(storage_dir, key, path)
            if pdf:
                pdfs.append(pdf)
                seen_parents.add(parent_id)
        conn.close()
    except Exception:
        pass
    # 去重保序
    seen = set()
    return [p for p in pdfs if not (p in seen or seen.add(p))]


def resolve_zotero_collection(collection_id_or_key):
    """从 Zotero SQLite 数据库把集合 ID 或 key 解析为 PDF 文件路径列表。

    参数: 数字型 collectionID 或 8 位 key（如 '7ZRBP23W'）
    返回: PDF 绝对路径列表
    """
    import sqlite3
    data_dir = _find_zotero_data_dir()
    if not data_dir:
        return []
    db_path = os.path.join(data_dir, "zotero.sqlite")
    storage_dir = os.path.join(data_dir, "storage")
    pdfs = []
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro&immutable=1", uri=True)
        cur = conn.cursor()
        # 支持 numeric ID 或 string key
        raw = str(collection_id_or_key).strip()
        if raw.isdigit():
            cur.execute(
                "SELECT collectionID FROM collections WHERE collectionID = ?",
                (int(raw),),
            )
        else:
            cur.execute(
                "SELECT collectionID FROM collections WHERE key = ?",
                (raw,),
            )
        row = cur.fetchone()
        if not row:
            conn.close()
            return []
        coll_id = row[0]
        # 集合里的父条目 → 每个只取最早的 PDF 附件
        cur.execute(
            "SELECT ia.parentItemID, i.key, ia.path FROM items i "
            "JOIN itemAttachments ia ON i.itemID = ia.itemID "
            "WHERE ia.contentType = 'application/pdf' "
            "AND ia.parentItemID IN "
            "(SELECT itemID FROM collectionItems WHERE collectionID = ?) "
            "ORDER BY ia.itemID",
            (coll_id,),
        )
        seen_parents = set()
        for parent_id, key, path in cur.fetchall():
            if parent_id in seen_parents:
                continue
            pdf = _resolve_zotero_path(storage_dir, key, path)
            if pdf:
                pdfs.append(pdf)
                seen_parents.add(parent_id)
        conn.close()
    except Exception:
        pass
    return pdfs


def _resolve_zotero_path(storage_dir, key, db_path):
    """把 Zotero 数据库中的 path 值解析为实际文件路径。

    Zotero path 格式: 'storage:filename.pdf'
    实际路径: {storage_dir}/{key}/{filename.pdf}
    """
    if not db_path:
        return None
    filename = db_path
    if filename.startswith("storage:"):
        filename = filename[len("storage:"):]
    full = os.path.join(storage_dir, key, filename)
    if os.path.isfile(full):
        return full
    return None


def resolve_zotero_by_title(text):
    """从 text/plain 中的标题文本匹配 Zotero 条目，返回对应 PDF 路径列表。

    macOS 跨进程拖拽时 Zotero 自定义 MIME 不可用，只能靠 text/plain。
    Zotero 拖拽条目时 text/plain 通常是引用文本，包含标题。
    """
    import sqlite3
    data_dir = _find_zotero_data_dir()
    if not data_dir:
        return []
    db_path = os.path.join(data_dir, "zotero.sqlite")
    storage_dir = os.path.join(data_dir, "storage")
    pdfs = []
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro&immutable=1", uri=True)
        cur = conn.cursor()
        # 每个父条目只取最早的 PDF 附件（原始论文）
        cur.execute(
            "SELECT ia.parentItemID, i.key, ia.path, ia.itemID "
            "FROM itemAttachments ia "
            "JOIN items i ON i.itemID = ia.itemID "
            "WHERE ia.contentType = 'application/pdf' "
            "AND ia.parentItemID IS NOT NULL "
            "ORDER BY ia.itemID"
        )
        parent_to_pdf = {}  # parentID → 第一个 PDF 路径
        for parent_id, key, path, _ in cur.fetchall():
            if parent_id in parent_to_pdf:
                continue
            pdf = _resolve_zotero_path(storage_dir, key, path)
            if pdf:
                parent_to_pdf[parent_id] = pdf
        if not parent_to_pdf:
            conn.close()
            return []
        # 查父条目的标题
        placeholders = ",".join("?" * len(parent_to_pdf))
        cur.execute(
            f"SELECT id.itemID, idv.value FROM itemData id "
            f"JOIN itemDataValues idv ON id.valueID = idv.valueID "
            f"WHERE id.fieldID IN (SELECT fieldID FROM fields WHERE fieldName='title') "
            f"AND id.itemID IN ({placeholders})",
            list(parent_to_pdf.keys()),
        )
        for item_id, title in cur.fetchall():
            # 标题长度 >= 8 才做子串匹配，避免 "4"、"AI" 等短标题误中
            if title and len(title) >= 8 and title in text:
                pdfs.append(parent_to_pdf[item_id])
        conn.close()
    except Exception:
        pass
    # 去重保序
    seen = set()
    return [p for p in pdfs if not (p in seen or seen.add(p))]


def resolve_zotero_collection_by_name(name):
    """通过集合名称匹配 Zotero 集合，返回其中所有 PDF 路径。

    macOS 跨进程拖拽时用：text/plain 可能包含集合名。
    """
    import sqlite3
    data_dir = _find_zotero_data_dir()
    if not data_dir:
        return []
    db_path = os.path.join(data_dir, "zotero.sqlite")
    storage_dir = os.path.join(data_dir, "storage")
    pdfs = []
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro&immutable=1", uri=True)
        cur = conn.cursor()
        cur.execute(
            "SELECT collectionID FROM collections WHERE collectionName = ?",
            (name.strip(),),
        )
        row = cur.fetchone()
        if not row:
            conn.close()
            return []
        coll_id = row[0]
        cur.execute(
            "SELECT ia.parentItemID, i.key, ia.path FROM items i "
            "JOIN itemAttachments ia ON i.itemID = ia.itemID "
            "WHERE ia.contentType = 'application/pdf' "
            "AND ia.parentItemID IN "
            "(SELECT itemID FROM collectionItems WHERE collectionID = ?) "
            "ORDER BY ia.itemID",
            (coll_id,),
        )
        seen_parents = set()
        for parent_id, key, path in cur.fetchall():
            if parent_id in seen_parents:
                continue
            pdf = _resolve_zotero_path(storage_dir, key, path)
            if pdf:
                pdfs.append(pdf)
                seen_parents.add(parent_id)
        conn.close()
    except Exception:
        pass
    return pdfs


def build_service_envs(svc_display_name):
    """从 GUI 配置构建翻译器 envs 字典

    将设置页保存的 api_/url_/model_ 前缀配置，映射为
    pdf2zh translator 所需的环境变量名（如 DEEPSEEK_API_KEY）。
    """
    from ui.config_manager import UserConfigManager

    # 翻译页显示名 → (设置页配置前缀, {gui字段: translator环境变量名})
    _MAP = {
        "OpenAI":          ("OpenAI",           {"api": "OPENAI_API_KEY",       "url": "OPENAI_BASE_URL",       "model": "OPENAI_MODEL"}),
        "Azure":           ("Azure",            {"api": "AZURE_API_KEY",        "url": "AZURE_ENDPOINT"}),
        "AzureOpenAI":     ("Azure OpenAI",     {"api": "AZURE_OPENAI_API_KEY", "url": "AZURE_OPENAI_BASE_URL", "model": "AZURE_OPENAI_MODEL"}),
        "DeepL":           ("DeepL",            {"api": "DEEPL_AUTH_KEY"}),
        "Gemini":          ("Gemini",           {"api": "GEMINI_API_KEY",       "url": "GEMINI_BASE_URL",       "model": "GEMINI_MODEL"}),
        "Groq":            ("Groq",             {"api": "GROQ_API_KEY",         "url": "GROQ_BASE_URL",         "model": "GROQ_MODEL"}),
        "DeepSeek":        ("DeepSeek",         {"api": "DEEPSEEK_API_KEY",     "url": "DEEPSEEK_BASE_URL",     "model": "DEEPSEEK_MODEL"}),
        "Zhipu (智谱)":   ("Zhipu 智谱",      {"api": "ZHIPU_API_KEY",        "url": "ZHIPU_BASE_URL",        "model": "ZHIPU_MODEL"}),
        "Tencent (腾讯)": ("Tencent 腾讯",     {"api": "TENCENTCLOUD_SECRET_ID"}),
        "Dify":            ("Dify",             {"api": "DIFY_API_KEY",         "url": "DIFY_API_URL"}),
        "Silicon":         ("Silicon 硅基流动", {"api": "SILICON_API_KEY",      "url": "SILICON_BASE_URL",      "model": "SILICON_MODEL"}),
        "Ollama":          ("Ollama 本地",      {"model": "OLLAMA_MODEL"}),
        "AnythingLLM":     ("AnythingLLM",      {"api": "AnythingLLM_APIKEY",   "url": "AnythingLLM_URL"}),
        "Grok":            ("Grok",             {"api": "GORK_API_KEY",         "url": "GORK_BASE_URL",         "model": "GORK_MODEL"}),
        "Ali Qwen":        ("Qwen 通义千问",   {"api": "OPENAILIKED_API_KEY",  "url": "OPENAILIKED_BASE_URL",  "model": "OPENAILIKED_MODEL"}),
        "OpenAI-liked":    ("OpenAI 兼容",     {"api": "OPENAILIKED_API_KEY",  "url": "OPENAILIKED_BASE_URL",  "model": "OPENAILIKED_MODEL"}),
    }

    mapping = _MAP.get(svc_display_name)
    if not mapping:
        return {}

    cfg_prefix, env_keys = mapping
    cfg = UserConfigManager.load()
    envs = {}

    for field, env_key in env_keys.items():
        if field == "api":
            raw = cfg.get(f"api_{cfg_prefix}", "")
            val = UserConfigManager.decode_sensitive(raw) if raw else ""
        elif field == "model":
            val = cfg.get(f"model_{cfg_prefix}", "")
        elif field == "url":
            val = cfg.get(f"url_{cfg_prefix}", "")
        else:
            continue
        if val:
            envs[env_key] = val

    # v2.3.43: 通义千问没填地址/模型时用 DashScope 的 OpenAI 兼容接口和默认模型
    if svc_display_name == "Ali Qwen":
        envs.setdefault("OPENAILIKED_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1")
        envs.setdefault("OPENAILIKED_MODEL", "qwen-plus")
    return envs


def parse_page_range(text: str):
    """解析页码范围字符串，如 '1-5, 8, 10-12'，返回 0-indexed list"""
    pages = []
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            start, end = part.split("-", 1)
            pages.extend(range(int(start.strip()) - 1, int(end.strip())))
        else:
            pages.append(int(part) - 1)
    return sorted(set(p for p in pages if p >= 0))


def create_side_by_side_pdf(mono_path: str, dual_path: str, output_path: str):
    """
    从 dual PDF 生成左右并排 PDF:
    左边 = 原文页（dual 偶数页），右边 = 译文页（dual 奇数页）
    """
    doc_dual = fitz.open(dual_path)
    doc_out = fitz.open()

    # dual 格式: page 0 = 原文第1页, page 1 = 译文第1页, page 2 = 原文第2页, ...
    num_pairs = len(doc_dual) // 2

    for i in range(num_pairs):
        orig_page = doc_dual[i * 2]
        trans_page = doc_dual[i * 2 + 1]

        orig_rect = orig_page.rect
        trans_rect = trans_page.rect

        new_w = orig_rect.width + trans_rect.width
        new_h = max(orig_rect.height, trans_rect.height)

        new_page = doc_out.new_page(width=new_w, height=new_h)

        # 左边放原文
        new_page.show_pdf_page(
            fitz.Rect(0, 0, orig_rect.width, new_h),
            doc_dual, i * 2
        )
        # 右边放译文
        new_page.show_pdf_page(
            fitz.Rect(orig_rect.width, 0, new_w, new_h),
            doc_dual, i * 2 + 1
        )
        # 中间分割线
        new_page.draw_line(
            fitz.Point(orig_rect.width, 0),
            fitz.Point(orig_rect.width, new_h),
            color=(0.7, 0.7, 0.7),
            width=0.8,
        )

    doc_out.save(output_path, deflate=True, garbage=3)
    doc_dual.close()
    doc_out.close()
    return output_path


class TranslateWorker(QThread):
    """单文件翻译 Worker — 支持分块"""

    progress = pyqtSignal(int, int)       # current_page, total_pages
    status = pyqtSignal(str)
    finished = pyqtSignal(dict)           # {"mono": path, "dual": path, "side_by_side": path}
    error = pyqtSignal(str)

    def __init__(self, file_path, output_dir, lang_in, lang_out, service,
                 pages=None, thread_count=8, chunk_enabled=False,
                 chunk_size=50, chunk_delay=10, envs=None,
                 skip_subset_fonts=False, ignore_cache=False,
                 scan_mode=False, translate_tables=False, table_pages=None, ocr_mode=False,
                 glossary=None, auto_glossary=False, parent=None):
        super().__init__(parent)
        self.setStackSize(WORKER_STACK_SIZE)  # issue #29: 防子线程栈溢出硬崩
        self.file_path = file_path
        self.output_dir = output_dir
        self.lang_in = lang_in
        self.lang_out = lang_out
        self.service = service
        self.pages = pages
        self.thread_count = thread_count
        self.chunk_enabled = chunk_enabled
        self.chunk_size = chunk_size
        self.chunk_delay = chunk_delay
        self.envs = envs
        self.skip_subset_fonts = skip_subset_fonts
        self.ignore_cache = ignore_cache
        self.scan_mode = scan_mode
        self.translate_tables = translate_tables
        self.table_pages = table_pages
        self.ocr_mode = ocr_mode
        self.glossary = glossary or {}   # issue #31: 手工术语库，注入翻译 prompt
        self.auto_glossary = auto_glossary  # issue #31: 翻译前自动提取术语
        self._ocr_tmp_path = None  # OCR 预处理产出的临时文件，翻译结束后清理
        self.cancelled = False
        self._cancel_event = None
        self._net_state = None     # issue #30: 网络策略的错误记录
        self._auto_terms = 0       # issue #31: 自动提取到的术语条数

    # 需要 API Key 的服务列表
    SERVICES_NEED_KEY = {
        "deepseek", "openai", "azure", "azure-openai", "deepl", "deeplx",
        "gemini", "zhipu", "tencent", "dify", "anythingllm", "groq", "grok",
        "silicon", "openailiked",
    }

    def run(self):
        try:
            from pdf2zh import translate
            from pdf2zh.doclayout import OnnxModel
        except ImportError as e:
            self.error.emit(f"模块加载失败: {e}")
            return

        # API Key 预检查（修复 issue #16: 精确检查当前 service 对应的 key 字段）
        if self.service in self.SERVICES_NEED_KEY:
            envs_for_check = self.envs or {}
            # service 名 → API Key 环境变量名
            _SVC_TO_ENV = {
                "deepseek": "DEEPSEEK_API_KEY",
                "openai": "OPENAI_API_KEY",
                "azure": "AZURE_API_KEY",
                "azure-openai": "AZURE_OPENAI_API_KEY",
                "deepl": "DEEPL_AUTH_KEY",
                "deeplx": "DEEPLX_AUTH_KEY",
                "gemini": "GEMINI_API_KEY",
                "zhipu": "ZHIPU_API_KEY",
                "tencent": "TENCENTCLOUD_SECRET_ID",
                "dify": "DIFY_API_KEY",
                "anythingllm": "AnythingLLM_APIKEY",
                "groq": "GROQ_API_KEY",
                "grok": "GORK_API_KEY",
                "silicon": "SILICON_API_KEY",
                "openailiked": "OPENAILIKED_API_KEY",
            }
            need_env = _SVC_TO_ENV.get(self.service)
            import os as _os
            has_key = bool(envs_for_check.get(need_env)) if need_env else False
            if not has_key and need_env:
                # 兜底：环境变量
                has_key = bool(_os.environ.get(need_env))
            if not has_key:
                self.error.emit(
                    f"「{self.service}」的 API Key 未配置。\n\n"
                    f"请进入「设置」页，找到对应服务（如 DeepSeek）填入密钥，"
                    f"然后**点击输入框外任意位置**或按 Tab，确保保存生效。\n\n"
                    f"如已填写仍报错：检查 ~/.config/pdf2zh/config.json 里 "
                    f"api_<服务名> 字段是否为空。"
                )
                return

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        actual_file = self.file_path  # 提前初始化：OCR 分支会提前 return，finally 里仍会引用它
        try:
            self.status.emit("正在加载 AI 布局模型…")
            # 优先用打包内的模型文件
            import sys
            bundled_model = os.path.join(
                getattr(sys, '_MEIPASS', os.path.dirname(os.path.dirname(__file__))),
                'assets', 'doclayout_yolo.onnx'
            )
            if os.path.exists(bundled_model):
                model = OnnxModel(bundled_model)
            else:
                model = OnnxModel.load_available()
            self._cancel_event = asyncio.Event()

            # issue #30: 装上网络策略（超时 + 重试分级 + 错误可见）。
            # 原本 converter.py 的重试装饰器没有 stop 条件，API Key 失效这类
            # 永久性错误会被每秒重试一次、永不放弃 —— 界面上不报错，只表现成
            # 「翻译极慢 / 卡住不动」。实测 60 秒重试 34 次仍在继续。
            try:
                from pdf2zh import net_policy
                self._net_state = net_policy.install(
                    cancellation_event=self._cancel_event,
                    service=self.service)
            except Exception as _e:   # 模块缺失不该让翻译跑不起来
                self._net_state = None
                print(f"[net_policy] 未启用: {_e}")

            # v2.3.41: 源语言「自动检测」传给内核的是 ""，Bing 只认 "auto-detect"，
            # 收到 "" 会返回错误对象（每段 KeyError: 0），整篇保持原文——默认设置
            # （Bing + 自动检测）就会撞上。Mac 内核 translator.py 不在仓库里，在这里补映射；
            # Windows 内核已在 translator.py 里改。
            # v2.3.44: 同类问题推广到所有要显式传源语言的服务：DeepL/Azure 不认 ""/auto，
            # 映射成 None = 不传源语言、服务自己识别（DeepL 报 Value for 'source_lang' not supported）；
            # DeepLX/腾讯/Google 认 "auto"。大模型类服务的提示词不用源语言，不动。
            _AUTO_LANG = {"BingTranslator": "auto-detect", "DeepLTranslator": None, "AzureTranslator": None,
                          "DeepLXTranslator": "auto", "TencentTranslator": "auto", "GoogleTranslator": "auto"}
            try:
                import pdf2zh.translator as _tr
                for _cls_name, _code in _AUTO_LANG.items():
                    _cls = getattr(_tr, _cls_name, None)
                    if _cls is None:
                        continue
                    _m = dict(getattr(_cls, "lang_map", None) or {})
                    _m.setdefault("", _code); _m.setdefault("auto", _code)
                    _cls.lang_map = _m
            except Exception:
                pass

            # 获取总页数
            doc = fitz.open(self.file_path)
            total_pages = len(doc)
            doc.close()

            # v2.3.21: 扫描件走独立管线（OCR→分栏→合段→整段翻译→白底渲染），
            # 不经过 pdf2zh 版面模型——彻底避开扫描件译文里"部分正文漏翻成英文、原
            # 扫描图透出、中英糊叠"的问题。直接产出 mono/dual/side_by_side 后返回。
            if self.ocr_mode:
                self.status.emit("正在 OCR 识别…")
                # v2.3.25: 管线抽到 pdf2zh/ocr_pipeline.py，Mac 与 Windows 共用一套实现
                from pdf2zh.ocr_pipeline import ScannedPdfTranslator
                import sys as _sys
                _asset = os.path.join(
                    getattr(_sys, "_MEIPASS", os.path.dirname(os.path.dirname(__file__))),
                    "assets")
                mono_path, dual_path = ScannedPdfTranslator(
                    file_path=self.file_path, output_dir=self.output_dir,
                    pages=self.pages, lang_out=self.lang_out,
                    translator=self._get_table_translator(), layout_model=model,
                    status_cb=self.status.emit,
                    progress_cb=lambda c, t: self.progress.emit(c, t),
                    is_cancelled=lambda: self.cancelled, asset_dir=_asset,
                ).translate()
                if self.cancelled:
                    self.error.emit("已取消"); return
                output_formats = getattr(self, "output_formats", None) or ["mono", "dual", "side_by_side"]
                base = os.path.splitext(mono_path)[0]
                if base.endswith("-mono"):
                    base = base[:-5]
                sbs_path = ""
                if "side_by_side" in output_formats and dual_path and os.path.exists(dual_path):
                    sbs_path = base + "-side_by_side.pdf"
                    self.status.emit("正在生成左右并排版…")
                    try:
                        create_side_by_side_pdf(mono_path, dual_path, sbs_path)
                    except Exception as e:
                        sbs_path = ""; self.status.emit(f"并排版生成失败: {e}")
                # v2.3.40: 所选格式一个都没生成出来（如拼并排版失败）时不删，免得什么都拿不到
                _have = {"mono": mono_path, "dual": dual_path, "side_by_side": sbs_path}
                if any(_have.get(f) and os.path.exists(_have[f]) for f in output_formats):
                    try:
                        if "mono" not in output_formats and mono_path and os.path.exists(mono_path):
                            os.remove(mono_path); mono_path = ""
                        if "dual" not in output_formats and dual_path and os.path.exists(dual_path):
                            os.remove(dual_path); dual_path = ""
                    except Exception:
                        pass
                self.status.emit("翻译完成")
                self.finished.emit({"mono": mono_path, "dual": dual_path,
                                    "side_by_side": sbs_path, "table_translate_result": None})
                return

            # 预处理链
            actual_file = self.file_path

            # v2.3.39 (issue #35 后续): 源 PDF 里有坏对象时（MuPDF 报 cannot parse object），
            # pdf2zh 翻译开头另存就会失败。修好的副本放输出目录的临时文件夹（文件名不变，产物
            # 命名照旧；不动用户原文件，Zotero 回写仍按原文件找条目），结束时由下方清理删除。
            try:
                from pdf2zh.output_util import repair_pdf_bytes, SourcePdfError
                with open(actual_file, "rb") as _f:
                    _fixed, _how = repair_pdf_bytes(_f.read())
                if _fixed is not None:
                    _rdir = os.path.join(self.output_dir, ".pdf2zh_repair_tmp")
                    os.makedirs(_rdir, exist_ok=True)
                    actual_file = os.path.join(_rdir, os.path.basename(self.file_path))
                    with open(actual_file, "wb") as _f:
                        _f.write(_fixed)
                    self.status.emit("这份 PDF 内部有损坏的数据，已自动修复，继续翻译…")
            except SourcePdfError as e:
                self.error.emit(str(e))
                return

            # 翻译参数基础模板（pdf2zh 1.8.9 兼容）
            base_param = dict(
                files=[actual_file],
                output=self.output_dir,
                lang_in=self.lang_in,
                lang_out=self.lang_out,
                service=self.service,
                thread=self.thread_count,
                model=model,
                cancellation_event=self._cancel_event,
                envs=self.envs or {},
                # v2.3.20: OCR 模式必须同时开 scan_mode。扫描件的原文是图片、去不掉，
                # 普通模式(scan_mode=False)把译文直接叠加上去 → 中文和原英文图糊成一团。
                # pdf2zh 的 scan_mode 会在每个译文块下先铺白底矩形(converter.py 约531行)，
                # 正好把对应区域的原图盖白，中文落在干净背景上，扫描件才有可读性。
                scan_mode=self.scan_mode or self.ocr_mode,
                # issue #31: 术语库。之前 macOS 版根本没往下传，界面上的术语库是摆设。
                glossary=self.glossary,
            )

            # issue #31: 自动提取术语。先通读全文采样让模型抽一张术语对照表，
            # 再和手工术语库合并（手工优先）注入后续翻译，保证同一术语全文统一。
            # 失败只是少一张表，不影响翻译本身。
            if self.auto_glossary:
                try:
                    from pdf2zh import auto_glossary as _ag
                    _doc = fitz.open(actual_file)
                    _tr = self._get_table_translator()
                    _auto = _ag.extract(_doc, _tr, self.lang_in or "English",
                                        self.lang_out or "Chinese",
                                        status_cb=lambda m: self.status.emit(m))
                    _doc.close()
                    if _auto:
                        base_param["glossary"] = _ag.merge(_auto, self.glossary)
                        self._auto_terms = len(_auto)
                except Exception as _e:
                    self.status.emit(f"术语提取跳过（{_e}）")

            def on_progress(p):
                try:
                    c = getattr(p, 'n', 0) or 0
                    t = getattr(p, 'total', 0) or 0
                    if t > 0:
                        self.progress.emit(int(c), int(t))
                except Exception:
                    pass

            # ══════════════════════════════════════════
            #  分块翻译（和原版 AaronGIG 逻辑一致）
            #  条件：开启分块 AND 翻译全部页面（无自定义页码）
            # ══════════════════════════════════════════
            if self.chunk_enabled and self.pages is None:
                num_chunks = (total_pages + self.chunk_size - 1) // self.chunk_size
                self.status.emit(
                    f"分块翻译: {total_pages} 页 → {num_chunks} 块 "
                    f"(每块 {self.chunk_size} 页, 间隔 {self.chunk_delay}s)"
                )

                for chunk_idx in range(num_chunks):
                    if self.cancelled:
                        self.error.emit("已取消")
                        return

                    start_page = chunk_idx * self.chunk_size
                    end_page = min(start_page + self.chunk_size, total_pages)
                    chunk_pages = list(range(start_page, end_page))

                    self.status.emit(
                        f"第 {chunk_idx+1}/{num_chunks} 块 "
                        f"(第 {start_page+1}-{end_page} 页)…"
                    )

                    base_param["pages"] = chunk_pages
                    base_param["callback"] = on_progress
                    translate(**base_param)

                    # 块间延迟（防限流 — 和原版一致，逐秒倒计时）
                    if self.chunk_delay > 0 and chunk_idx < num_chunks - 1 and not self.cancelled:
                        for sec in range(self.chunk_delay, 0, -1):
                            if self.cancelled:
                                break
                            self.status.emit(f"暂停 {sec} 秒，避免限流…")
                            time.sleep(1)

                # 最终合成：pages=None，利用缓存，速度很快
                self.status.emit("正在利用缓存合成完整文件…")
                base_param["pages"] = None
                base_param["callback"] = on_progress
                results = translate(**base_param)

            # ══════════════════════════════════════════
            #  直接翻译（无分块 或 自定义页码）
            # ══════════════════════════════════════════
            else:
                self.status.emit("正在翻译…")
                base_param["pages"] = self.pages  # None = 全部, list = 指定
                base_param["callback"] = on_progress
                results = translate(**base_param)

            if self.cancelled:
                self.error.emit("已取消")
                return

            # issue #30: 永久性错误（Key 失效/余额不足…）时，pdf2zh 可能已经把
            # 当前页跑完、正常返回了一份「原文照抄」的 PDF。这时候绝不能当成功
            # 交付 —— 必须把原因报出来，否则用户拿到一份没翻译的文件还不知道为什么。
            _ns = getattr(self, "_net_state", None)
            if _ns is not None and _ns.aborted:
                self.error.emit(_ns.abort_reason)
                return

            result_list = list(results)
            if not result_list:
                self.error.emit("翻译返回空结果")
                return

            mono_path, dual_path = result_list[0]

            # ── 表格翻译后处理 ──
            table_translate_result = None
            if self.translate_tables:
                self.status.emit("正在翻译表格内容…")
                for pdf_path, is_dual in [(mono_path, False), (dual_path, True)]:
                    if pdf_path and os.path.exists(pdf_path):
                        r = self._translate_tables_postprocess(pdf_path, dual=is_dual)
                        # mono/dual 各跑一次，取"更有信息量"的结果（累计翻译数，取最后一次报错）
                        if table_translate_result is None:
                            table_translate_result = r
                        else:
                            table_translate_result["tables_found"] += r.get("tables_found", 0)
                            table_translate_result["cells_translated"] += r.get("cells_translated", 0)
                            if r.get("error"):
                                table_translate_result["error"] = r["error"]

            # 注：ocr_mode 扫描件已在前面走独立管线并 return，不会到这里；此处只处理
            # 普通(数字版)PDF 的常规流程。

            # ── 目录页排版还原（v2.3.26）──
            # 带点线的目录页("标题 …… 页码")被当成流水正文翻译后，分级缩进丢失、
            # 页码塞进行内、条目跨行断开甚至丢条。这里从原文页抽出条目，标题打包成
            # 一次请求翻译，再按原缩进/点线/右对齐页码重排回译文页。检测很保守，
            # 普通正文页不会命中；任何一页失败都只跳过该页。
            try:
                from pdf2zh.toc_fix import fix_toc_pages
                from pdf2zh.ocr_pipeline import ScannedPdfTranslator as _SPT
                import sys as _sys2
                _fb = _SPT(  # 复用同一套取字体逻辑(思源宋体/GoNoto)
                    file_path="", output_dir="", pages=None,
                    lang_out=self.lang_out, translator=None,
                    asset_dir=os.path.join(
                        getattr(_sys2, "_MEIPASS", os.path.dirname(os.path.dirname(__file__))),
                        "assets"),
                )._ocr_font_bytes()
                _tf = 0
                for pdf_path, is_dual in [(mono_path, False), (dual_path, True)]:
                    if pdf_path and os.path.exists(pdf_path):
                        _tf += fix_toc_pages(
                            self.file_path, pdf_path,
                            translator=self._get_table_translator(),
                            font_bytes=_fb,
                            dual=is_dual, pages=self.pages,
                            status_cb=self.status.emit)
                if _tf:
                    self.status.emit(f"目录页排版已还原（{_tf} 页）")
            except Exception:
                pass

            # ── 生成 Side-by-Side（可选：output_formats 控制是否生成）──
            base = os.path.splitext(mono_path)[0]
            if base.endswith("-mono"):
                base = base[:-5]
            sbs_path = base + "-side_by_side.pdf"

            # v2.3.0：output_formats 控制只输出用户要的格式（默认全出保持兼容）
            output_formats = getattr(self, "output_formats", None) or ["mono", "dual", "side_by_side"]
            need_sbs = "side_by_side" in output_formats

            if need_sbs:
                self.status.emit("正在生成左右并排版…")
                try:
                    create_side_by_side_pdf(mono_path, dual_path, sbs_path)
                except Exception as e:
                    sbs_path = ""
                    self.status.emit(f"并排版生成失败: {e}")
            else:
                sbs_path = ""

            # 删掉用户不要的中间文件（比如只要 side_by_side 时删 mono/dual）
            # v2.3.40: 所选格式一个都没生成出来（如拼并排版失败）时不删，免得什么都拿不到
            _have = {"mono": mono_path, "dual": dual_path, "side_by_side": sbs_path}
            if any(_have.get(f) and os.path.exists(_have[f]) for f in output_formats):
                try:
                    if "mono" not in output_formats and mono_path and os.path.exists(mono_path):
                        os.remove(mono_path); mono_path = ""
                    if "dual" not in output_formats and dual_path and os.path.exists(dual_path):
                        os.remove(dual_path); dual_path = ""
                except Exception:
                    pass

            # v2.3.32: 用户选了页码范围（如「仅首页」）时，把产物裁成只含这些页。
            # pdf2zh 只翻选中页、但输出整篇文档，用户会看到「首页中文 + 其余全是
            # 英文原文」，翻到后面就以为「没翻译」、看到全部页数就以为「翻了全部」。
            if self.pages:
                try:
                    from pdf2zh.output_util import crop_to_pages
                    for _p, _k in ((mono_path, "mono"), (dual_path, "dual"),
                                   (sbs_path, "side_by_side")):
                        if _p:
                            crop_to_pages(_p, self.pages, _k)
                except Exception as _e:
                    print(f"[crop] 页码裁剪跳过: {_e}")

            # v2.3.32: 大面积段落都保留了原文 —— 基本是网络/服务不通（最典型：
            # 用 Google 翻译但没科学上网，每段都超时）。产物是一份没翻译的英文
            # PDF，绝不能报「翻译完成」骗用户，必须当错误报出来。
            _ns = getattr(self, "_net_state", None)
            if _ns is not None and _ns.mostly_failed:
                self.error.emit(_ns.network_failure_message)
                return
            # 少量段落失败（网络偶发抖动）：正常完成，但把失败数提示出来
            if _ns is not None and _ns.failed_count:
                self.status.emit(
                    f"翻译完成（{_ns.failed_count} 段失败已保留原文：{_ns.warnings[0][1]}）")
            else:
                self.status.emit("翻译完成")
            self.finished.emit({
                "mono": mono_path,
                "dual": dual_path,
                "side_by_side": sbs_path,
                "table_translate_result": table_translate_result,
            })

        except KeyError as e:
            self.error.emit(f"缺少 API Key: {e}。请在「设置」中填写对应服务的密钥。")
        except Exception as e:
            import traceback
            tb = traceback.format_exc()
            # issue #30: 网络策略判定为永久性错误时（Key 失效、余额不足…），
            # 报它给出的中文原因，而不是底层那句 "task cancelled"
            _ns = getattr(self, "_net_state", None)
            if _ns is not None and _ns.aborted:
                self.error.emit(_ns.abort_reason)
            else:
                # 取最后一行有意义的错误信息
                msg = str(e) or tb.strip().split('\n')[-1]
                self.error.emit(msg)
        finally:
            # 清理 OCR 预处理临时目录（output_dir/.pdf2zh_ocr_tmp/，含 OCR 文件 + pdf2zh 可能留下的中间产物）
            if self._ocr_tmp_path:
                try:
                    import shutil as _shutil
                    _tmp_dir = os.path.dirname(self._ocr_tmp_path)
                    if os.path.basename(_tmp_dir) == ".pdf2zh_ocr_tmp" and os.path.isdir(_tmp_dir):
                        _shutil.rmtree(_tmp_dir, ignore_errors=True)
                    elif os.path.exists(self._ocr_tmp_path):
                        os.remove(self._ocr_tmp_path)
                except Exception:
                    pass
            try:
                loop.close()
            except Exception:
                pass
            # 清理 OCR 预处理产生的临时文件
            if actual_file != self.file_path and os.path.exists(actual_file):
                try:
                    os.remove(actual_file)
                except OSError:
                    pass

    # ── OCR 预处理：纯图片扫描件添加不可见文字层 ──

    def _ocr_preprocess(self, file_path):
        """对纯图片 PDF 先 OCR 识别，添加文字层后返回临时文件路径"""
        try:
            from rapidocr_onnxruntime import RapidOCR
        except ImportError:
            self.status.emit("OCR 模块未安装，跳过")
            return file_path

        doc = None
        try:
            ocr = RapidOCR()
            doc = fitz.open(file_path)
            modified = False

            # v2.3.21: 只 OCR 用户选的页码范围（self.pages，0-indexed）。之前写死
            # range(doc.page_count) 无视页码选择——选了"仅首页"也把整本几十页全 OCR
            # 一遍（每页约 10 秒，纯属白等），且和后面翻译实际只处理选中页对不上。
            # self.pages=None 表示"全部页面"。
            if self.pages:
                ocr_pages = [p for p in self.pages if 0 <= p < doc.page_count]
            else:
                ocr_pages = list(range(doc.page_count))
            total_ocr = len(ocr_pages)

            for idx, page_num in enumerate(ocr_pages):
                if self.cancelled:
                    break
                page = doc[page_num]
                if page.get_text().strip():
                    continue  # 已有文字层，跳过

                pix = page.get_pixmap(dpi=300)
                img_data = pix.tobytes("png")
                result, _ = ocr(img_data)
                if not result:
                    continue

                scale_x = page.rect.width / pix.width
                scale_y = page.rect.height / pix.height
                # 先收集本页所有识别行 + 各自框高，算一个"整页统一字号"
                page_lines = []
                heights = []
                for line in result:
                    box, text, confidence = line
                    if confidence < 0.5:
                        continue
                    x0 = min(p[0] for p in box) * scale_x
                    y0 = min(p[1] for p in box) * scale_y
                    x1 = max(p[0] for p in box) * scale_x
                    y1 = max(p[1] for p in box) * scale_y
                    page_lines.append((x0, y1, text))
                    heights.append(y1 - y0)
                if not page_lines:
                    self.status.emit(f"OCR 识别中… {idx+1}/{total_ocr}")
                    continue
                # v2.3.21: 整页用统一字号（取各行框高中位数×0.8）。之前每行按各自
                # 识别框高度单独算字号，OCR 框高天然参差 → 字号忽大忽小。而 pdf2zh
                # 核心有条规则：某字符字号 < 相邻正文字号的 79% 就当下标/公式处理、
                # 直接保留原文不翻译（converter.py 约247行）。字号参差很容易踩这条，
                # 导致一部分正文行被误判成公式、留成没翻的英文——这正是扫描件译文里
                # 「中英交错、残留英文」的一大来源。统一字号后同页字符尺寸一致，不再
                # 无意中触发下标判定，pdf2zh 能把整页正文当同级文字连续翻译。
                heights.sort()
                med_h = heights[len(heights) // 2]
                uni_font = max(med_h * 0.8, 4)
                for x0, y1, text in page_lines:
                    # insert_text 定点插入（不受框宽约束、不丢行）；render_mode=3 隐藏，
                    # 视觉上仍是干净扫描图，只在底层留一份可被 pdf2zh 提取翻译的文字层。
                    page.insert_text(
                        (x0, y1), text, fontsize=uni_font,
                        fontname="helv", color=(0, 0, 0),
                        render_mode=3,
                    )
                    modified = True
                self.status.emit(f"OCR 识别中… {idx+1}/{total_ocr}")

            if modified:
                # v2.3.20: 之前用 tempfile.NamedTemporaryFile 写到系统 /var/folders/T，
                # 开了分块翻译时 translate() 会被调用两趟（先分块、后 pages=None 合成），
                # 系统临时目录里的 OCR 文件在两趟之间被清掉，第二趟 check_files 报
                # 「The following files do not exist」→ 整个翻译失败，用户看到的就是
                # 「勾了 OCR、也识别了，但最后没翻译出来」。改成写到 output_dir 下的稳定
                # 子目录，跨两趟 translate 都在；跑完由 run() 统一清理。
                # 关键：临时文件保留“原始文件名”（只是放进 .pdf2zh_ocr_tmp 子目录），
                # 这样 pdf2zh 按输入 basename 命名的输出仍是干净的 scan_test-mono.pdf，
                # 不会带上临时前缀。
                tmp_dir = os.path.join(self.output_dir, ".pdf2zh_ocr_tmp")
                os.makedirs(tmp_dir, exist_ok=True)
                ocr_out = os.path.join(tmp_dir, os.path.basename(file_path))
                doc.save(ocr_out)
                doc.close()
                doc = None
                if os.path.exists(ocr_out) and os.path.getsize(ocr_out) > 0:
                    self._ocr_tmp_path = ocr_out
                    self.status.emit("OCR 完成，开始翻译…")
                    return ocr_out
                self.status.emit("OCR 保存失败，用原文件翻译")
        except Exception as e:
            self.status.emit(f"OCR 失败: {e}")
        finally:
            if doc:
                try: doc.close()
                except Exception: pass
        return file_path

    def _ocr_strip_images(self, pdf_path, translated_side_only=False):
        """v2.3.21: OCR 模式专用后处理——把翻译输出里的原扫描底图去掉，只留译好的
        中文矢量文字。扫描件原文是整页一张图，pdf2zh 只在翻译到的区域打白补丁盖住，
        它没翻到的区域(被版面模型误判成图/公式)原图英文就露出来，和中文糊叠成一团
        ——这是扫描件译文观感差的最大来源，根子在核心版面模型、外壳改不了。换个思路:
        译文本身是矢量文字(不是图)，直接把底层那张扫描图删掉，露出来的英文栅格随之
        消失，页面变成干净白底中文。实测残留英文肉眼几乎消失。
        translated_side_only=True 用于 dual: 只删译文侧(奇数页)的底图，偶数原文页
        保留扫描图作参考对照。代价:扫描件里的插图/表格也会被一起删掉(纯文字扫描件
        可接受;这也是为什么只在用户明确勾了 OCR 的扫描件流程里做)。"""
        try:
            if self.pages:
                ocr_orig_pages = set(p for p in self.pages)
            else:
                ocr_orig_pages = None  # None 表示全部页
            doc = fitz.open(pdf_path)
            for pno in range(doc.page_count):
                if translated_side_only:
                    if pno % 2 == 0:
                        continue  # dual 偶数=原文侧，保留底图
                    orig_page = (pno - 1) // 2
                    if ocr_orig_pages is not None and orig_page not in ocr_orig_pages:
                        continue
                else:
                    if ocr_orig_pages is not None and pno not in ocr_orig_pages:
                        continue
                page = doc[pno]
                for im in page.get_images(full=True):
                    try:
                        page.delete_image(im[0])
                    except Exception:
                        pass
            import tempfile as _tf
            fd, tmp = _tf.mkstemp(suffix=".pdf", dir=os.path.dirname(pdf_path))
            os.close(fd)
            doc.save(tmp, garbage=3, deflate=True)  # garbage 顺带把删掉的大图数据真正回收，文件反而更小
            doc.close()
            os.replace(tmp, pdf_path)
        except Exception as e:
            self.status.emit(f"清理扫描底图失败(不影响译文): {e}")

    # ── 扫描件独立翻译管线（v2.3.21）──
    # 扫描件不走 pdf2zh 的版面模型：pdf2zh 会把扫描页的部分正文误判成图/公式而漏翻、
    # 且保留整张原扫描图导致英文透出来，中英糊叠、观感很差（外壳改不动，根子在核心
    # 版面模型）。这里自己搭一条管线：OCR→分栏→合段→整段翻译→白底渲染。全文都翻、
    # 白底、无原图英文，扫描件译文因此几乎全中文（人名/引文年份由翻译服务正常保留）。

    # ── 表格翻译后处理 ──

    def _get_table_translator(self):
        """构造和正文翻译同一个服务的翻译器实例。
        v2.3.11 修复：这里原来固定调用 ui/ai_client.py 的 chat_completion，
        那是一套独立的"AI 助手"配置（在设置里单独填 DeepSeek/OpenAI 等 key），
        和用户在主界面选的翻译服务（哪怕选的是完全不需要 key 的 Google/Bing）
        是两码事。用户只配了正文用的翻译服务、没额外配 AI 助手 key 时，
        chat_completion 每个单元格都会抛 RuntimeError，又被下面的
        `except: pass` 悄悄吞掉——界面上看起来就是"勾了表格翻译但表格纹丝不动，
        也不报错"。改成直接复用正文那个服务/model/envs 构造同一个 translator
        实例，和正文用的是同一套翻译能力，不再依赖额外配置。
        """
        import pdf2zh.translator as _t
        # 用 getattr 逐个取，不用一次性 from...import：不同版本 pdf2zh 打包进来的
        # translator 类集合不完全一样（比如老版本类名是 GorkTranslator 不是
        # GrokTranslator、没有 QwenMtTranslator），整体 import 一个都不存在就
        # 全部失败；这里缺哪个就跳过哪个，用 .name 属性匹配用户选的服务标识符
        # （和类名拼写无关）。
        candidate_names = [
            "GoogleTranslator", "BingTranslator", "DeepLTranslator", "DeepLXTranslator",
            "OllamaTranslator", "XinferenceTranslator", "AzureOpenAITranslator",
            "OpenAITranslator", "ZhipuTranslator", "ModelScopeTranslator",
            "SiliconTranslator", "GeminiTranslator", "AzureTranslator",
            "TencentTranslator", "DifyTranslator", "AnythingLLMTranslator",
            "ArgosTranslator", "GrokTranslator", "GorkTranslator", "GroqTranslator",
            "DeepseekTranslator", "OpenAIlikedTranslator", "QwenMtTranslator",
        ]
        param = (self.service or "").split(":", 1)
        service_name = param[0]
        service_model = param[1] if len(param) > 1 else None
        for cls_name in candidate_names:
            translator_cls = getattr(_t, cls_name, None)
            if translator_cls is None:
                continue
            if service_name == getattr(translator_cls, "name", None):
                # ignore_cache 在 macOS 打包的 pdf2zh 1.8.9 里是**类属性**不是构造
                # 参数（BaseTranslator.__init__ 只收 lang_in/lang_out/model），
                # 之前当成关键字传进去每次都抛 TypeError → 表格翻译被 except 静默
                # 吞掉，界面上只闪一句「表格翻译跳过」。构造后再赋值才对。
                _tr = translator_cls(self.lang_in, self.lang_out, service_model,
                                     envs=self.envs or {})
                _tr.ignore_cache = False
                return _tr
        raise RuntimeError(f"未识别的翻译服务: {self.service}")

    def _translate_tables_postprocess(self, pdf_path, dual=False):
        """提取表格文字，翻译后写回（独立管线，不影响正文排版）。
        v2.3.15: dual/side_by_side 输出的根因 bug——dual.pdf 不是原始页码 1:1，
        而是"偶数页=原文、奇数页=译文"隔行排列（比如原始第 5 页对应 dual 的
        index 8=原文、9=译文，总页数是原文档的 2 倍）。之前这里直接把
        self.table_pages/self.pages 里的 0-indexed 原始页号当成 dual 文件自己的
        页索引来用，"第 5 页"在 26 页的 dual 文件里被当成 index 4——那其实是
        原始第 3 页的原文那一侧，完全翻错了页，而且还是原文侧（不该动）。
        导致 mono.pdf 表格翻译明明成功了，用户实际打开的是根据 dual 生成的
        left-right (side by side) 版本，看到的却是两边都没翻译的原文表格。
        dual=True 时把 self.table_pages/self.pages 里的原始页号换算成 dual 文件
        自己的页索引，且只处理译文那一侧（偶数原文侧不动，保持纯参考对照）。
        v2.3.13: 之前不管成功还是失败都只往 self.status（transient 的进度条文案，
        马上会被"翻译完成"等后续状态覆盖掉）发一条消息，用户基本看不到。这里
        改成返回一个诊断结果 dict（表格数/翻译成功数/最后一次报错），交给调用方
        （run() -> finished 信号）带出去，在主界面用持久提示展示，而不是转瞬即逝
        的状态栏文字——这正是 v2.3.11 那个"勾了但悄无声息失败"问题的同款根因，
        这次把"看不见"这一层也一起堵上，不管以后是什么新原因导致翻译失败，
        用户都能看到具体报错，而不是又一次"什么都没发生"。
        返回: {"tables_found": int, "cells_translated": int, "error": str|None}
        """
        result = {"tables_found": 0, "cells_translated": 0, "error": None}
        try:
            translator = self._get_table_translator()
        except Exception as e:
            result["error"] = str(e)
            self.status.emit(f"表格翻译跳过（{e}）")
            return result
        last_cell_error = None
        try:
            doc = fitz.open(pdf_path)
            symbol_subs = _detect_symbol_font_substitutions(doc)
            # v2.3.11: 表格后处理原来永远扫全篇，不管主翻译有没有限定页码范围
            # （self.pages）。改成同步遵守同一个页码限制。
            # v2.3.12: 支持表格翻译单独指定页码（self.table_pages）——常见需求是
            # "正文整篇正常翻译，只想对某几页的表格做单元格翻译"，这时主翻译的
            # self.pages 是 None（全篇），但用户只想让表格翻译跑在指定的几页上。
            # 优先级：table_pages（表格专用页码）> pages（主翻译页码范围）> 全篇。
            effective_pages = self.table_pages if self.table_pages else self.pages
            if dual:
                if effective_pages:
                    # 原始页号 p（0-indexed）-> dual 文件里译文那一侧的 index：2p+1
                    page_range = [2 * p + 1 for p in effective_pages if 0 <= 2 * p + 1 < doc.page_count]
                else:
                    # 没限定页码：处理 dual 里所有译文侧（奇数 index），原文侧不动
                    page_range = [i for i in range(doc.page_count) if i % 2 == 1]
            else:
                page_range = range(doc.page_count) if not effective_pages else [p for p in effective_pages if 0 <= p < doc.page_count]
            for page_num in page_range:
                if self.cancelled:
                    break
                page = doc[page_num]
                tables = page.find_tables()
                if not tables or not tables.tables:
                    continue
                result["tables_found"] += len(tables.tables)
                for table in tables.tables:
                    # v2.3.15: 之前每个格子各自独立算字号（哪怕有原文字号封顶），
                    # 短译文和长译文在同一张表里还是会分别选到差异很大的字号，
                    # 看起来东一块大字西一块小字，比原表格乱很多。原表格本身
                    # 通常整张表统一字号——这里先扫一遍表里各格子的原始字号，
                    # 取众数当作"这张表的标准字号"，所有格子都先按这个统一字号
                    # 尝试插入，某个格子译文实在太长放不下时才单独往下降级，
                    # 不会反过来影响其他格子。
                    size_votes = {}
                    for cell in table.cells:
                        if cell is None:
                            continue
                        _, sz = _table_cell_rotation_and_size(page, fitz.Rect(cell))
                        if sz:
                            key = round(sz)
                            size_votes[key] = size_votes.get(key, 0) + 1
                    table_ref_size = max(size_votes, key=size_votes.get) if size_votes else 8

                    for cell in table.cells:
                        if cell is None:
                            continue
                        rect = fitz.Rect(cell)
                        text = page.get_textbox(rect).strip()
                        text = _apply_symbol_font_fix(page, rect, text, symbol_subs)
                        if not _table_cell_should_translate(text):
                            continue
                        rot, ref_size = _table_cell_rotation_and_size(page, rect)
                        if rot is None:
                            continue  # 方向不明或一格里混了多种方向(find_tables 边界不准)，跳过更安全
                        # 翻译单元格文字
                        try:
                            translated = translator.translate(text)
                            if translated and translated.strip() and not _table_cell_texts_equivalent(translated, text):
                                # 白底覆盖 + 写入译文（按原方向旋转插入，保持和周围表格一致的排版方向）
                                shape = page.new_shape()
                                shape.draw_rect(rect)
                                shape.finish(color=None, fill=(1, 1, 1))
                                shape.commit()
                                translated_text = translated.strip()
                                # v2.3.15: 改用 insert_htmlbox 代替 insert_textbox，一次性解决三个问题：
                                # 1) 之前手写的 _table_cell_fit_fontsize 只是按经验系数粗略估算文字能不能
                                #    放下，和 PyMuPDF 实际排版结果有偏差，同一张表里长短不一的译文算出的
                                #    字号仍然此起彼伏；htmlbox 的 scale_low=0 让 PyMuPDF 自己用真实字体
                                #    度量算需不需要缩小，缩多少，不再靠猜。
                                # 2) 之前纯英文缩写/数字整段用中文字体（china-s）会被拉出很宽的字间距，
                                #    整段用拉丁字体（helv）遇到中文字符又渲染成问号；htmlbox 按字符自动
                                #    做西文/中文的字体回退，同一段文字里中英文各自用合适的字体，不用再
                                #    手工判断整段该用哪个字体。
                                # 3) rotate= 参数经过和 insert_textbox 同款校准（用原表格里未改动的英文
                                #    原文逐字核对朝向），旋转方向一致。
                                css = f"* {{font-family: sans-serif; font-size: {min(12, max(table_ref_size, 6)):.1f}px; color: black; text-align: left;}}"
                                escaped = (translated_text.replace("&", "&amp;").replace("<", "&lt;")
                                           .replace(">", "&gt;"))
                                page.insert_htmlbox(rect, escaped, css=css, rotate=rot, scale_low=0)
                                result["cells_translated"] += 1
                        except Exception as e:
                            last_cell_error = str(e)  # 单个单元格失败不影响其他，但记下最后一次报错
                self.status.emit(f"表格翻译… {page_num+1}/{doc.page_count}")
            # v2.3.15b: insert_htmlbox 每次调用都会给中文内容独立内嵌一份完整
            # CJK 字体子集（不会跨调用复用/去重），166 个单元格 = 166 份几乎
            # 重复的字体数据，saveIncr() 又是增量追加、不做垃圾回收，实测
            # mono/dual 从 5.85MB 膨胀到 313MB/319MB。改成完整重写 + garbage=4
            # （回收阶段会合并内容完全相同的重复对象，含重复字体子集）+
            # deflate=True，隔离测试同样的膨胀样本从 72MB 压到 1.75MB（41倍），
            # 不用改动已经校准过方向/字体渲染的逐格插入逻辑本身。
            # saveIncr() 只能原地增量写回原文件，做不了垃圾回收，所以这里改成
            # 存到临时文件再替换回 pdf_path。
            import tempfile as _tempfile
            tmp_fd, tmp_path = _tempfile.mkstemp(suffix=".pdf")
            os.close(tmp_fd)
            try:
                doc.save(tmp_path, garbage=4, deflate=True)
                doc.close()
                doc = None
                os.replace(tmp_path, pdf_path)
            except Exception:
                if doc:
                    doc.close()
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
                raise
        except Exception as e:
            result["error"] = str(e)
            return result
        if result["cells_translated"] == 0 and last_cell_error:
            result["error"] = last_cell_error
        return result

    def cancel(self):
        self.cancelled = True
        if self._cancel_event:
            self._cancel_event.set()


# ─── AI 摘要 Worker ──────────────────────────────────────────

class SummaryWorker(QThread):
    """后台提取 PDF 文本 → 调用 LLM 生成结构化摘要"""
    result = pyqtSignal(str)
    error = pyqtSignal(str)

    def __init__(self, pdf_path: str, parent=None):
        super().__init__(parent)
        self.setStackSize(WORKER_STACK_SIZE)  # issue #29: 防子线程栈溢出硬崩
        self.pdf_path = pdf_path

    def run(self):
        try:
            doc = fitz.open(self.pdf_path)
            text = ""
            for i in range(min(8, len(doc))):
                text += doc[i].get_text()
            doc.close()
            text = text[:6000]  # 控制 token 用量

            from ui.ai_client import chat_completion
            system = (
                "你是学术论文摘要助手。请根据以下论文内容，用中文生成结构化摘要。\n"
                "严格按照以下格式输出（每个部分 2-3 句话）：\n\n"
                "📌 研究目标\n...\n\n"
                "🔬 研究方法\n...\n\n"
                "📊 核心结论\n...\n\n"
                "💡 主要贡献\n...\n\n"
                "如果论文不是中文的，请翻译为中文。"
            )
            result = chat_completion([
                {"role": "system", "content": system},
                {"role": "user", "content": f"论文内容：\n{text}"}
            ])
            self.result.emit(result)
        except Exception as e:
            self.error.emit(str(e))


# ─── AI 问答 Worker ──────────────────────────────────────────

class QAWorker(QThread):
    """后台流式调用 LLM 问答"""
    chunk = pyqtSignal(str)     # 流式文本片段
    finished = pyqtSignal(str)  # 完整回答
    error = pyqtSignal(str)

    def __init__(self, messages: list, parent=None):
        super().__init__(parent)
        self.setStackSize(WORKER_STACK_SIZE)  # issue #29: 防子线程栈溢出硬崩
        self.messages = messages

    def run(self):
        try:
            from ui.ai_client import chat_completion_stream
            full = ""
            for text in chat_completion_stream(self.messages):
                full += text
                self.chunk.emit(text)
            self.finished.emit(full)
        except Exception as e:
            self.error.emit(str(e))


# ─── 检查更新 Worker ──────────────────────────────────────────

class UpdateCheckWorker(QThread):
    """后台查询 GitHub 最新 Release, 只检测+返回信息, 不下载不替换任何文件"""
    found = pyqtSignal(str, str)  # 最新版本号(不带v前缀), release 页面 URL
    error = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setStackSize(WORKER_STACK_SIZE)  # issue #29: 统一给工作线程留足栈

    def run(self):
        try:
            import json
            import urllib.request
            req = urllib.request.Request(
                "https://api.github.com/repos/AaronGIG/pdf2zh-desktop/releases/latest",
                headers={"Accept": "application/vnd.github+json", "User-Agent": "pdf2zh-desktop"},
            )
            with urllib.request.urlopen(req, timeout=6) as resp:
                data = json.loads(resp.read().decode())
            tag = (data.get("tag_name") or "").lstrip("vV").strip()
            url = data.get("html_url") or "https://github.com/AaronGIG/pdf2zh-desktop/releases/latest"
            if tag:
                self.found.emit(tag, url)
        except Exception as e:
            self.error.emit(str(e))
