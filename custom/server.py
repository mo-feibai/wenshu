# -*- coding: utf-8 -*-
"""文枢 · 轻量服务：静态站点 + 共享密码登录 + 单文档临时分享 + Admin API（AI/插件用）
依赖：仅 Python 标准库
"""
import datetime
import difflib
import email.utils
import gzip
import http.server
import io
import json
import os
import pathlib
import re
import secrets
import subprocess
import threading
import time
import urllib.parse
from html import escape

try:                       # 语义检索（可选能力）：模块缺失或损坏都不得影响主服务
    import embed_index
except Exception as _embed_exc:                            # noqa: BLE001
    embed_index = None
    _EMBED_ERR = _embed_exc
else:
    _EMBED_ERR = None

BASE = pathlib.Path(__file__).resolve().parent
ROOT = BASE / "dist"
CONFIG_PATH = BASE / "server_config.json"
SHARES_PATH = BASE / "shares.json"
SESSIONS_PATH = BASE / "sessions.json"

config = {}
if CONFIG_PATH.exists():
    try:
        config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        pass
PASSWORD = config.get("password", "")
PORT = int(config.get("port", 8903))
SESSION_TTL = 7 * 24 * 3600
# 登录限速：同一来源在窗口内的失败次数用尽后，连正确密码也先拒绝一段时间，
# 否则爆破只要打到成功为止，限速就没有意义。
LOGIN_MAX_FAILURES = 5
LOGIN_WINDOW = 60
# 分享过期后仍保留一段时间（不再授权，仅用于区分「已过期」与「链接无效」的提示文案）
SHARE_EXPIRED_KEEP = 30 * 24 * 3600
DOCS = pathlib.Path(config.get("docs_dir", "/opt/wenshu/docs"))
API_TOKEN = config.get("api_token", "")
# 主题治理：单个项目里「只有一篇文档的主题」达到这个数量就在 lint 里报警。
# 只报警不拦截——确实可能有新主题，硬拦会挡住正常写作。
TOPIC_SINGLE_ALERT = 5

sessions = {}
shares = {}
lock = threading.RLock()
WRITE_LOCK = threading.Lock()
_LOGIN_FAILURES = {}
_LOGIN_LOCK = threading.Lock()

PUBLIC_PREFIXES = ("/fonts/",)
PUBLIC_FILES = ("/favicon.svg", "/logo.svg")
SHARE_ASSET_PREFIXES = ("/fonts/", "/_astro/", "/favicon.svg", "/logo.svg")

# 静态响应策略：可压缩的文本类资源 + 按目录分级的缓存时长。
# HTML 走 no-cache（必须带 ETag 回源校验）：文档库一改就重建，缓存住会让站点看起来「没更新」。
COMPRESSIBLE_EXTS = {".html", ".htm", ".css", ".js", ".mjs", ".json", ".svg", ".txt", ".xml", ".map", ".webmanifest"}
GZIP_MIN_BYTES = 1024


def cache_control_for(raw_path):
    """按资源类别给出 Cache-Control。

    _astro 文件名带内容哈希 → 可以 immutable 一年；fonts/pagefind 文件名不带哈希，
    只能给中等时长；/files 是分享附件，走私有短缓存；其余按扩展名给一天。
    """
    path = urllib.parse.urlsplit(raw_path).path
    if path.startswith("/_astro/"):
        return "public, max-age=31536000, immutable"
    if path.startswith("/fonts/"):
        return "public, max-age=2592000"
    if path.startswith("/pagefind/"):
        return "public, max-age=86400"
    if path.startswith("/files/"):
        return "private, max-age=600"
    if pathlib.PurePosixPath(path).suffix.lower() in ("", ".html", ".htm"):
        return "no-cache"
    return "public, max-age=86400"

LOG_PATH = BASE / "wenshu.log"
_LOG_LOCK = threading.Lock()


def log_line(msg):
    """追加一行运行日志（>5MB 轮转一份 .1）；任何写入失败静默，不影响请求。"""
    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with _LOG_LOCK:
            if LOG_PATH.exists() and LOG_PATH.stat().st_size > 5 * 1024 * 1024:
                os.replace(LOG_PATH, LOG_PATH.with_name(LOG_PATH.name + ".1"))
            with LOG_PATH.open("a", encoding="utf-8") as fh:
                fh.write(f"[{stamp}] {msg}\n")
    except OSError:
        pass


DOC_TYPES = ["sql", "api", "openapi", "adr", "analysis", "scheme", "report", "other"]
STATUS_SETS = {
    "sql": ["pending", "executed", "archived"],
    "api": ["pending", "implemented", "archived"],
    "openapi": ["pending", "implemented", "archived"],
    "adr": ["accepted", "archived"],
    "analysis": ["draft", "final", "archived"],
    "scheme": ["draft", "final", "archived"],
    "report": ["draft", "final", "archived"],
    "other": ["draft", "final", "archived"],
}
DEFAULT_STATUS = {"sql": "pending", "api": "pending", "openapi": "pending", "adr": "accepted",
                  "analysis": "draft", "scheme": "draft", "report": "draft", "other": "draft"}
TYPE_SUBDIR = {"sql": "sql", "api": "api", "openapi": "api", "adr": "adr"}
# 状态中文名（与站点 helpers.ts 的 statusText 保持一致，供 /api/status-options 使用）
STATUS_LABELS = {"pending": "待处理", "executed": "已执行", "implemented": "已实现",
                 "draft": "草稿", "final": "定稿", "accepted": "已采纳", "archived": "已归档"}


class ApiError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def now_ts():
    return time.time()


def load_shares():
    if SHARES_PATH.exists():
        try:
            data = json.loads(SHARES_PATH.read_text(encoding="utf-8"))
            t = now_ts()
            for token, item in data.items():
                # 过期记录保留 SHARE_EXPIRED_KEEP 天：不再授权，但能让访客看到「已过期」而非「链接无效」
                if item.get("expires", 0) > t - SHARE_EXPIRED_KEEP:
                    shares[token] = item
        except Exception:
            pass


def save_shares():
    SHARES_PATH.write_text(json.dumps(shares, ensure_ascii=False, indent=2), encoding="utf-8")


def load_sessions():
    if SESSIONS_PATH.exists():
        try:
            data = json.loads(SESSIONS_PATH.read_text(encoding="utf-8"))
            t = now_ts()
            for token, expires in data.items():
                if expires > t:
                    sessions[token] = expires
        except Exception:
            pass


def save_sessions():
    SESSIONS_PATH.write_text(json.dumps(sessions), encoding="utf-8")


def purge_expired():
    t = now_ts()
    changed = False
    sessions_changed = False
    with lock:
        for k in [k for k, v in sessions.items() if v < t]:
            del sessions[k]
            sessions_changed = True
        for k in [k for k, v in shares.items() if v.get("expires", 0) < t - SHARE_EXPIRED_KEEP]:
            del shares[k]
            _SHARE_FILE_CACHE.pop(k, None)
            changed = True
        if changed:
            save_shares()
        if sessions_changed:
            save_sessions()


def login_throttle_state(key):
    """返回 (是否应拒绝本次尝试, 建议的 Retry-After 秒数)。

    只统计窗口内的失败时间戳：读取时顺手丢掉过期记录，字典不会随时间无限增长。
    """
    t = now_ts()
    with _LOGIN_LOCK:
        stamps = [s for s in _LOGIN_FAILURES.get(key, []) if t - s < LOGIN_WINDOW]
        if stamps:
            _LOGIN_FAILURES[key] = stamps
        else:
            _LOGIN_FAILURES.pop(key, None)
        if len(stamps) < LOGIN_MAX_FAILURES:
            return False, 0
        return True, max(1, int(LOGIN_WINDOW - (t - stamps[0])))


def note_login_failure(key):
    t = now_ts()
    with _LOGIN_LOCK:
        stamps = [s for s in _LOGIN_FAILURES.get(key, []) if t - s < LOGIN_WINDOW]
        stamps.append(t)
        _LOGIN_FAILURES[key] = stamps
        # 桶数量设上限：伪造来源地址不能把内存撑大。
        if len(_LOGIN_FAILURES) > 1024:
            for stale in sorted(_LOGIN_FAILURES, key=lambda k: _LOGIN_FAILURES[k][-1])[:-1024]:
                del _LOGIN_FAILURES[stale]


def clear_login_failures(key):
    with _LOGIN_LOCK:
        _LOGIN_FAILURES.pop(key, None)


def safe_next(value: str) -> str:
    if not value.startswith("/") or value.startswith("//"):
        return "/"
    # 浏览器会把反斜杠、制表符/换行与其它控制字符归一化：/\evil.example 会变成
    # https://evil.example/，等于把登录后的跳转变成开放重定向。这类值一律回落到站点根。
    if any(ch in "\\\t\r\n" or ord(ch) < 0x20 or ord(ch) == 0x7f for ch in value):
        return "/"
    return value


def doc_path_segment(value: str, label: str) -> str:
    """文档库内的相对路径段：拒绝绝对路径、盘符、上级目录与空段，避免写出 DOCS。"""
    text = value.strip()
    if not text:
        raise ApiError(400, label + " 不能为空")
    if text.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", text):
        raise ApiError(400, label + " 必须是文档库内的相对路径")
    if any(part in (".", "..") for part in re.split(r"[\\/]+", text)):
        raise ApiError(400, label + " 不能包含上级目录或点路径段")
    return text


def doc_version(value):
    """显式版本号必须是正整数。

    直接 int() 解析非数字会抛 ValueError，被通用异常分支兜成 500 并把内部
    异常文本回显给调用方；参数问题应当在写入前按 400 拒绝。
    """
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        raise ApiError(400, "version 必须是正整数")
    if number < 1:
        raise ApiError(400, "version 必须是正整数")
    return number


def load_topic_aliases():
    """主题别名表：{"别名": "正名"}，放在文档库根的 topics.json。

    只在读取时解析：文件内容、文档 id、URL 全都不变，删掉一行即恢复原样，
    因此治理主题泛滥不需要任何数据迁移。
    """
    try:
        data = json.loads((DOCS / "topics.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k).strip(): str(v).strip()
            for k, v in data.items() if str(k).strip() and str(v).strip()}


def resolve_topic(name, aliases=None):
    """把别名解析成正名；支持链式指向，遇到环就停在当前值。"""
    text = str(name or "").strip()
    if not text:
        return text
    table = load_topic_aliases() if aliases is None else aliases
    seen = set()
    while text in table and text not in seen:
        seen.add(text)
        text = table[text]
    return text


def topic_suggestions(topic, entries, limit=5):
    """给新主题名推荐已有的相近主题：只建议，不拒绝写入。

    用标准库 difflib 比较主题名，不依赖嵌入服务：离线可用、结果确定，
    而主题名本身很短，名字相似度已经足够挡住「换个说法就新开一个主题」。
    """
    text = str(topic or "").strip()
    if not text:
        return []
    stats = {}
    for e in entries:
        name = str(e["meta"].get("topic") or "").strip()
        if not name:
            continue
        item = stats.setdefault(name, {"topic": name, "count": 0, "projects": []})
        item["count"] += 1
        project = str(e["meta"].get("project") or "").strip()
        if project and project not in item["projects"]:
            item["projects"].append(project)
    scored = []
    for name, item in stats.items():
        score = 1.0 if name == text else difflib.SequenceMatcher(None, text, name).ratio()
        if score < 0.5:
            continue
        scored.append(dict(item, score=round(score, 3)))
    scored.sort(key=lambda x: (-x["score"], -x["count"], x["topic"]))
    return scored[:limit]


def topic_stats(entries):
    """按项目统计主题分布：单篇主题越多，说明主题正在被按文档碎片化。"""
    per_project = {}
    for e in entries:
        project = str(e["meta"].get("project") or "").strip()
        topic = str(e["meta"].get("topic") or "").strip()
        if not project or not topic:
            continue
        counts = per_project.setdefault(project, {})
        counts[topic] = counts.get(topic, 0) + 1
    projects = []
    for project, counts in sorted(per_project.items()):
        singles = sorted(name for name, n in counts.items() if n == 1)
        projects.append({
            "project": project,
            "topics": len(counts),
            "documents": sum(counts.values()),
            "single_topics": len(singles),
            "singles": singles[:8],
            "alert": len(singles) >= TOPIC_SINGLE_ALERT,
        })
    return {"threshold": TOPIC_SINGLE_ALERT,
            "total_single_topics": sum(p["single_topics"] for p in projects),
            "projects": projects}


def extract_doc_files(target_path: str):
    """从被分享文档的构建产物中提取它自己的附件链接（仅限 /files/ 下）。"""
    rel = urllib.parse.unquote(target_path).split("?", 1)[0].lstrip("/")
    index_file = ROOT / rel / "index.html"
    try:
        index_file.relative_to(ROOT)
    except ValueError:
        return []
    if not index_file.exists():
        return []
    html = index_file.read_text(encoding="utf-8", errors="ignore")
    files = {urllib.parse.unquote(m.group(1)) for m in re.finditer(r'href="(/files/[^"#?]+)"', html)}
    return sorted(files)


# ---------------- 文档库读写（Admin API 用） ----------------

def parse_md(text: str):
    if not text.startswith("---\n"):
        return None, text
    end = text.find("\n---\n", 4)
    if end == -1:
        return None, text
    block = text[4:end]
    rest = text[end + 5:]
    meta, arrays, cur = {}, {}, None
    for line in block.splitlines():
        if line.startswith("  - ") and cur:
            raw = line[4:].strip()
            arrays[cur].append(json.loads(raw) if raw.startswith('"') else raw)
            continue
        if ":" in line:
            k, v = line.split(":", 1)
            k, v = k.strip(), v.strip()
            if v == "":
                cur = k
                arrays[k] = []
            else:
                cur = None
                if v.startswith('"'):
                    meta[k] = json.loads(v)
                elif re.fullmatch(r"-?\d+", v):
                    meta[k] = int(v)
                else:
                    meta[k] = v
    for k, arr in arrays.items():
        meta[k] = arr
    return meta, rest


def render_md(meta: dict, rest: str) -> str:
    lines = ["---"]
    for k, v in meta.items():
        if isinstance(v, list):
            lines.append(f"{k}:")
            for item in v:
                lines.append(f"  - {json.dumps(str(item), ensure_ascii=False)}")
        elif isinstance(v, int):
            lines.append(f"{k}: {v}")
        else:
            lines.append(f"{k}: {json.dumps(str(v), ensure_ascii=False)}")
    lines.append("---")
    return "\n".join(lines) + "\n" + rest


def parse_sql_meta(text: str):
    if not text.startswith("-- @meta"):
        return None, text
    lines = text.splitlines()
    meta, i = {}, 1
    while i < len(lines) and lines[i].strip() != "-- @end":
        line = lines[i].strip()
        if line.startswith("-- ") and ":" in line:
            k, v = line[3:].split(":", 1)
            k, v = k.strip(), v.strip()
            if k == "related":
                meta[k] = [x.strip() for x in v.split(",") if x.strip()]
            else:
                meta[k] = v
        i += 1
    rest = "\n".join(lines[i + 1:]) if i < len(lines) else ""
    return meta, rest


def render_sql_meta(meta: dict, rest: str) -> str:
    lines = ["-- @meta"]
    for k, v in meta.items():
        if isinstance(v, list):
            if not v:
                continue
            lines.append(f"-- {k}: {', '.join(str(x) for x in v)}")
        else:
            lines.append(f"-- {k}: {v}")
    lines.append("-- @end")
    return "\n".join(lines) + "\n\n" + rest.lstrip("\n")


def read_entries():
    out = []
    if not DOCS.exists():
        return out
    for p in sorted(DOCS.rglob("*")):
        if p.is_dir() or ".git" in p.parts:
            continue
        suffix = p.suffix.lower()
        rel = p.relative_to(DOCS).as_posix()
        try:
            text = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        if suffix == ".md":
            meta, _ = parse_md(text)
            if not meta:
                continue
            out.append({"path": p, "rel": rel, "id": rel[:-3], "kind": "md", "meta": meta, "text": text})
        elif suffix == ".sql":
            meta, _ = parse_sql_meta(text)
            if not meta:
                continue
            out.append({"path": p, "rel": rel, "id": rel[:-4], "kind": "sql", "meta": meta, "text": text})
    aliases = load_topic_aliases()
    if aliases:
        # 别名只在内存里解析成正名：文件里的 topic 不变，站点与接口看到的是统一后的主题。
        for e in out:
            topic = e["meta"].get("topic")
            if topic:
                e["meta"]["topic"] = resolve_topic(topic, aliases)
    return out


def find_entry(entries, doc_id: str):
    low = doc_id.strip().rstrip("/").lower()
    for e in entries:
        if e["id"].lower() == low:
            return e
    return None


def resolve_ref(entries, ref: str):
    low = ref.strip().lower()
    for e in entries:
        if e["id"].lower() == low:
            return e
    for ext in (".yml", ".yaml", ".json", ".sql", ".md", ".xlsx", ".pdf", ".png", ".html", ".csv"):
        if (DOCS / (ref + ext)).exists():
            return ref
    return None


def doc_url(doc_id: str) -> str:
    """文档 URL。优先使用构建产物中的真实路径（Astro 会把 id 变成 slug：小写、去标点），
    找不到时退回按原 id 逐段编码。两者对同一文档给出同一 URL。"""
    mapped = _URL_MAP.get(norm_key(doc_id))
    if mapped:
        return mapped
    return "/docs/" + "/".join(urllib.parse.quote(seg) for seg in doc_id.split("/")) + "/"


def norm_key(s: str) -> str:
    """规范化比较键：小写 + 只保留字母数字（含 CJK）。

    用于把「文档库里的原始 id」与「Astro 生成的 slug 目录名」对上：
      API 文档规范（人读 + OpenAPI + curl） → api文档规范人读openapicurl
      api-文档规范人读--openapi--curl        → api文档规范人读openapicurl
    """
    return "".join(ch for ch in str(s).lower() if ch.isalnum())


def build_url_map():
    """扫描 dist/docs 产物，建立 norm_key → 真实站点 URL 的映射。"""
    root = ROOT / "docs"
    out = {}
    if not root.exists():
        return out
    for p in root.rglob("index.html"):
        rel = p.parent.relative_to(root).as_posix()
        url = "/docs/" + "/".join(urllib.parse.quote(seg) for seg in rel.split("/")) + "/"
        out[norm_key(rel)] = url
    return out


def doc_path_key(url: str) -> str:
    """把任意形态的 doc URL 归一化为比较键：解码 → 去尾斜杠 → 小写。

    库内所有 id 比较（find_entry / resolve_ref）都是大小写不敏感的，
    这里沿用同一约定，避免服务端与前端 URL 生成规则不一致导致授权失败。
    """
    return urllib.parse.unquote(url or "").split("?")[0].rstrip("/").lower()


def save_entry_fields(entry, fields: dict):
    if entry["kind"] == "md":
        meta, rest = parse_md(entry["text"])
        meta.update(fields)
        text = render_md(meta, rest)
    else:
        meta, rest = parse_sql_meta(entry["text"])
        meta.update(fields)
        text = render_sql_meta(meta, rest)
    entry["path"].write_text(text, encoding="utf-8")
    entry["text"] = text
    entry["meta"].update(fields)


def remove_entry_fields(entry, keys):
    if entry["kind"] == "md":
        meta, rest = parse_md(entry["text"])
        for k in keys:
            meta.pop(k, None)
        text = render_md(meta, rest)
    else:
        meta, rest = parse_sql_meta(entry["text"])
        for k in keys:
            meta.pop(k, None)
        text = render_sql_meta(meta, rest)
    entry["path"].write_text(text, encoding="utf-8")
    entry["text"] = text
    for k in keys:
        entry["meta"].pop(k, None)


# ---------------- 模块分享：当前版快照 ----------------

_SNAPSHOT = None              # 不可变快照；读侧无锁，写侧整体替换
_URL_MAP = build_url_map()    # norm_key(doc_id) -> 站点真实 URL（导入时扫一次，重建后刷新）
_SHARE_FILE_CACHE = {}        # token -> {"files": set, "at": epoch}
FILE_CACHE_TTL = 300
MAX_BODY_BYTES = 16 * 1024 * 1024   # 请求体上限：超限直接拒绝，不无限读取占死线程


def _entry_is_current(entry, superseded):
    """是否「当前版」：没有新版本指向它 + 自身未被标记取代 + 非 archived + 未淘汰。

    superseded_by 挂在旧版上（表示「我被谁取代」），因此它自身非空即历史版；
    supersedes 是新版指向旧版的正向链接，取其反向集合可兼容未回填 superseded_by 的情况。
    pending/draft 也算当前版（未实现的文档照样可以分享给外部）。
    """
    m = entry["meta"]
    if str(m.get("status") or "").strip() == "archived":
        return False
    if str(m.get("retired_at") or "").strip():
        return False
    if str(m.get("superseded_by") or "").strip():
        return False
    return entry["id"] not in superseded


def build_snapshot():
    """构建快照：取代反向索引 + doc URL 索引 + 按 topic 分组的当前版清单。

    「是否当前版」需要知道有没有别的文档用 supersedes 指向它，这是反向关系，
    只能全库扫描得出。因此这里一次性算好后缓存，写操作后失效重建，
    避免每次文档页请求都 O(N) 扫库。
    """
    entries = read_entries()
    global _URL_MAP
    _URL_MAP = build_url_map()
    superseded = set()
    for e in entries:
        sp = str(e["meta"].get("supersedes") or "").strip()
        if sp:
            superseded.add(sp)
    by_url = {}
    modules = {}
    by_project = {}
    kinds = {}
    for e in entries:
        by_url[doc_path_key(doc_url(e["id"]))] = e
        topic = str(e["meta"].get("topic") or "").strip()
        project = str(e["meta"].get("project") or "").strip()
        dtype = str(e["meta"].get("type") or "other").strip() or "other"
        if dtype not in STATUS_SETS:
            dtype = "other"
        if project:
            kinds.setdefault(project, {}).setdefault(dtype, 0)
            kinds[project][dtype] += 1
        if not _entry_is_current(e, superseded):
            continue
        if topic:
            modules.setdefault(topic, []).append(e)
        if project:
            by_project.setdefault(project, []).append(e)
    for lst in list(modules.values()) + list(by_project.values()):
        lst.sort(key=lambda x: (str(x["meta"].get("date") or ""), x["id"]), reverse=True)
    return {"by_url": by_url, "modules": modules, "by_project": by_project, "kinds": kinds}


def snapshot():
    global _SNAPSHOT
    if _SNAPSHOT is None:
        with lock:
            if _SNAPSHOT is None:
                _SNAPSHOT = build_snapshot()
    return _SNAPSHOT


def invalidate_snapshot():
    """任何写操作后调用：快照与附件白名单都失效重建。"""
    global _SNAPSHOT
    with lock:
        _SNAPSHOT = None
        _SHARE_FILE_CACHE.clear()


def module_scope(item):
    """分享记录 → 规范化 scope；单篇分享返回 None。

    scope 为多维模型，形如：
      {"kind": "topic",    "topic": "助农", "projects": {...} | None}
      {"kind": "project",  "project": "xingtai", "type": "sql" | None}
    只允许这两种 module 组合（project-type 是 project 的特化）。
    projects 为空表示该 topic 名下的全部项目都包含（与主题页跨项目合并的展示一致）。
    """
    if not item or item.get("scope") != "module":
        return None
    topic = str(item.get("topic") or "").strip()
    if topic:
        raw = item.get("projects")
        if isinstance(raw, str):
            raw = [raw]
        projs = {str(p).strip() for p in (raw or []) if str(p).strip()}
        return {"kind": "topic", "topic": topic, "project": "", "type": "",
                "projects": projs or None}
    project = str(item.get("project") or "").strip()
    if not project:
        return None
    dtype = str(item.get("type") or "").strip()
    return {"kind": "project", "project": project, "type": dtype, "topic": "", "projects": None}


def scope_label(scope):
    """分享管理页/失效页用的作用域标签。"""
    if not scope:
        return ""
    if scope["kind"] == "topic":
        return "主题 · " + scope["topic"]
    if scope["type"]:
        return f"项目 · {scope['project']} · {scope['type']}"
    return "项目 · " + scope["project"]


def scope_landing(scope):
    """分享落地页 URL（访客点 /s/<token> 后被重定向到这里）。"""
    if not scope:
        return ""
    if scope["kind"] == "topic":
        return "/topics/" + urllib.parse.quote(scope["topic"]) + "/?share=1"
    q = "?share=1" + ("&type=" + urllib.parse.quote(scope["type"]) if scope["type"] else "")
    return "/projects/" + urllib.parse.quote(scope["project"]) + "/" + q


def scope_entries(scope):
    """作用域覆盖的文档（当前版 + 动态跟随）。"""
    if not scope:
        return []
    snap = snapshot()
    if scope["kind"] == "topic":
        lst = snap["modules"].get(scope["topic"], [])
        if scope["projects"]:
            lst = [e for e in lst if str(e["meta"].get("project") or "").strip() in scope["projects"]]
        return lst
    lst = snap["by_project"].get(scope["project"], [])
    if scope["type"]:
        lst = [e for e in lst if str(e["meta"].get("type") or "other").strip() == scope["type"]]
    return lst


def module_entries(item):
    """分享记录 → 作用域内当前版文档（兼容旧调用名）。"""
    return scope_entries(module_scope(item))


def scope_matches_entry(scope, entry):
    """该文档是否落在作用域内（用于文档页鉴权与链接过滤）。"""
    if not scope or not entry:
        return False
    meta = entry["meta"]
    if scope["kind"] == "topic":
        if str(meta.get("topic") or "").strip() != scope["topic"]:
            return False
        if scope["projects"] and str(meta.get("project") or "").strip() not in scope["projects"]:
            return False
        return True
    if str(meta.get("project") or "").strip() != scope["project"]:
        return False
    if scope["type"] and str(meta.get("type") or "other").strip() != scope["type"]:
        return False
    return True


def share_files(token, item):
    """某分享的附件白名单：单篇=该文档引用的 /files/；模块=模块内全部文档的并集。带 TTL 缓存。"""
    now = now_ts()
    hit = _SHARE_FILE_CACHE.get(token)
    if hit and hit["at"] + FILE_CACHE_TTL > now:
        return hit["files"]
    files = set()
    if module_scope(item):
        for e in module_entries(item):
            files.update(extract_doc_files(doc_url(e["id"])))
    else:
        files.update(extract_doc_files(item.get("path", "")))
    with lock:
        _SHARE_FILE_CACHE[token] = {"files": files, "at": now}
    return files


def share_valid(item):
    return bool(item) and not item.get("revoked_at") and item.get("expires", 0) > now_ts()


def share_brief(token, item):
    scope = module_scope(item)
    brief = {
        "token": token,
        "scope": scope["kind"] if scope else "doc",
        "path": item.get("path", ""),
        "expires": item.get("expires", 0),
        "created": item.get("created"),
        "revoked": bool(item.get("revoked_at")),
        "revoked_at": item.get("revoked_at"),
    }
    if scope:
        brief["kind"] = scope["kind"]
        brief["topic"] = scope["topic"]
        brief["project"] = scope["project"]
        brief["type"] = scope["type"]
        briefs = sorted({str(p) for p in (scope.get("projects") or []) if p})
        brief["projects"] = briefs
        entries = module_entries(item)
        brief["doc_count"] = len(entries)
        brief["label"] = scope_label(scope)
        brief["docs"] = [{"id": e["id"], "title": str(e["meta"].get("title", "")),
                          "type": str(e["meta"].get("type", "")),
                          "status": str(e["meta"].get("status", ""))} for e in entries]
    else:
        entry = snapshot()["by_url"].get(doc_path_key(item.get("path", "")))
        title = str(entry["meta"].get("title", "")) if entry else ""
        brief["doc_count"] = 1 if entry else 0
        brief["label"] = f"单篇 · {title}" if title else f"单篇 · {item.get('path', '')}"
        brief["docs"] = [{"id": entry["id"], "title": title,
                          "type": str(entry["meta"].get("type", "")),
                          "status": str(entry["meta"].get("status", ""))}] if entry else []
    return brief


def _entry_body(entry):
    """文档正文（不含 frontmatter / -- @meta），搜索与摘要共用。"""
    if entry["kind"] == "md":
        _, rest = parse_md(entry["text"])
    else:
        _, rest = parse_sql_meta(entry["text"])
    return rest


def _snippet(body, term, width=110):
    """截取命中位置前后片段，返回 (片段, 是否前面被截断)。"""
    idx = body.lower().find(term)
    if idx < 0:
        return None, False
    start = max(0, idx - width // 2)
    end = min(len(body), idx + len(term) + width)
    frag = body[start:end].strip()
    if "\n" in frag:
        frag = " ".join(frag.split())
    return frag, start > 0


def search_module(items, term, limit=50):
    """在给定文档集合内做朴素子串搜索（中文无需分词）。返回按命中数降序的结果。"""
    q = term.strip()
    if not q:
        return []
    ql = q.lower()
    out = []
    for e in items:
        m = e["meta"]
        body = _entry_body(e)
        bl = body.lower()
        title = str(m.get("title", ""))
        hay = " ".join(str(m.get(k, "")) for k in ("title", "topic", "project", "summary")).lower()
        if ql not in bl and ql not in hay:
            continue
        frag, head = _snippet(body, ql) or ("", False)
        count = bl.count(ql) + hay.count(ql)
        out.append({
            "id": e["id"], "title": title,
            "type": str(m.get("type", "")), "status": str(m.get("status", "")),
            "url": doc_url(e["id"]), "hits": count,
            "snippet": (("…" if head else "") + frag) if frag else (title or body[:110].strip()),
        })
    out.sort(key=lambda x: (-x["hits"], x["title"]))
    return out[:limit]


# ---------------- 生命周期淘汰 ----------------

RETENTION_PATH = BASE / "retention.json"
RETENTION_DEFAULTS = {
    "T_A1": 90, "T_A2": 90, "T_B": 60, "T_C": 90, "T_D": 7, "T_E": 180,
    "GRACE_STALE_RETIRED": 7, "GRACE_RETIRED_DELETE": 30,
}


def load_retention():
    try:
        data = json.loads(RETENTION_PATH.read_text(encoding="utf-8"))
        out = dict(RETENTION_DEFAULTS)
        for k in out:
            if isinstance(data.get(k), int) and data[k] > 0:
                out[k] = data[k]
        return out
    except Exception:
        return dict(RETENTION_DEFAULTS)


_GIT_DATES = {"key": None, "map": {}}


def _git_last_dates():
    """一次 git log 建立 {相对路径: 最后提交日}，按 HEAD 缓存（替代逐篇 spawn git，review 从秒级到毫秒级）。"""
    code, head, _ = run_git(["rev-parse", "HEAD"])
    key = head if code == 0 else ""
    cache = _GIT_DATES
    if key and cache["key"] == key and cache["map"]:
        return cache["map"]
    dates = {}
    code, out, _ = run_git(["log", "--format=%cs", "--name-only"])
    if code == 0:
        cur = ""
        for raw in out.splitlines():
            line = raw.strip()
            if not line:
                continue
            if len(line) == 10 and line[4] == "-" and line[7] == "-":
                cur = line
            elif cur and line not in dates:
                dates[line] = cur
    cache["key"] = key
    cache["map"] = dates
    return dates


def last_active(entry):
    """文档最后活跃日：git 最后提交日（兜底 frontmatter.updated）。"""
    v = _git_last_dates().get(entry["rel"])
    if v:
        try:
            return datetime.date.fromisoformat(v)
        except ValueError:
            pass
    for k in ("updated", "date"):
        v = entry["meta"].get(k)
        if v:
            try:
                return datetime.date.fromisoformat(str(v)[:10])
            except ValueError:
                pass
    return datetime.date.today()


def _inbound_refs(entries, entry):
    n = 0
    for other in entries:
        if other is entry:
            continue
        m = other["meta"]
        if entry["id"] in [str(x) for x in (m.get("related") or [])]:
            n += 1
        if m.get("supersedes") == entry["id"]:
            n += 1
    return n


def _has_active_share(entry):
    """是否有有效分享引用这篇文档（模块/项目分享按作用域豁免其全部当前版文档）。"""
    key = doc_path_key(doc_url(entry["id"]))
    for item in shares.values():
        if not share_valid(item):
            continue
        scope = module_scope(item)
        if scope:
            # B1：主题/项目两种 scope 都要能豁免，交给统一匹配函数
            if scope_matches_entry(scope, entry):
                return True
            continue
        if doc_path_key(item.get("path", "")) == key:
            return True
    return False


def _mutate_status(entries, payload):
    """状态翻转的唯一实现：admin_status（API Key）与 api_status（页面 session）共用。"""
    doc_id = str(payload.get("id", "")).strip()
    status = str(payload.get("status", "")).strip()
    if not doc_id or not status:
        raise ApiError(400, "id 与 status 必填")
    entry = find_entry(entries, doc_id)
    if not entry:
        raise ApiError(404, "文档不存在: " + doc_id)
    if str(entry["meta"].get("retired_at") or "").strip():
        raise ApiError(400, "已淘汰文档只读，请先 restore")
    dtype = str(entry["meta"].get("type", "other"))
    allowed = STATUS_SETS.get(dtype, STATUS_SETS["other"])
    if status not in allowed:
        raise ApiError(400, f"{dtype} 的状态只能是 {allowed}")
    old = entry["meta"].get("status")
    if old == status:
        return {"id": entry["id"], "status": status, "unchanged": True,
                "url": doc_url(entry["id"]), "commit_message": "chore: noop status"}
    # archived 是单向终态：旧版本被新版取代后不应再回到待办被重新实现
    if old == "archived":
        raise ApiError(400, "已归档是单向终态，不能翻回其它状态；需要恢复请出新版本")
    save_entry_fields(entry, {"status": status})
    _auto_clear_stale(entry)
    return {"id": entry["id"], "status": status, "previous": old,
            "url": doc_url(entry["id"]), "commit_message": f"chore: {entry['id']} {old} -> {status}"}


def _review_item(e, cls, stage, today):
    m = e["meta"]
    idle = (today - last_active(e)).days
    action = {"candidate": "标记过期", "retire_pending": "淘汰隐藏",
              "delete_pending": "建议删除", "review_only": "人工审阅"}.get(stage, "")
    return {
        "id": e["id"], "title": m.get("title", ""), "project": m.get("project", ""),
        "topic": m.get("topic", ""), "type": m.get("type", ""), "status": m.get("status", ""),
        "cls": cls, "stage": stage, "idle": idle, "last_active": last_active(e).isoformat(),
        "stale_at": m.get("stale_at"), "retired_at": m.get("retired_at"),
        "action": action, "url": doc_url(e["id"]),
    }


def review_entries(entries, overrides=None):
    """扫描全库，返回淘汰候选清单（只读）。"""
    th = load_retention()
    if overrides:
        for k in th:
            if isinstance(overrides.get(k), int) and overrides[k] > 0:
                th[k] = overrides[k]
    today = datetime.date.today()
    out = []
    for e in entries:
        m = e["meta"]
        status = str(m.get("status") or "")
        dtype = str(m.get("type") or "other")
        stale_at = m.get("stale_at")
        retired_at = m.get("retired_at")
        if dtype == "sql" and status == "executed":
            continue
        if status in ("implemented", "final", "accepted") and not str(m.get("superseded_by") or "").strip():
            idle = (today - last_active(e)).days
            if idle >= th["T_E"]:
                out.append(_review_item(e, "E", "review_only", today))
            continue
        if _inbound_refs(entries, e) > 0:
            continue
        if m.get("attachment") or m.get("attachments"):
            continue
        if _has_active_share(e):
            continue
        if stale_at or retired_at:
            stage = "candidate"
            if stale_at:
                try:
                    if (today - datetime.date.fromisoformat(str(stale_at)[:10])).days >= th["GRACE_STALE_RETIRED"]:
                        stage = "retire_pending"
                except ValueError:
                    pass
            if retired_at:
                try:
                    if (today - datetime.date.fromisoformat(str(retired_at)[:10])).days >= th["GRACE_RETIRED_DELETE"]:
                        stage = "delete_pending"
                except ValueError:
                    pass
            cls = "A1" if str(m.get("superseded_by") or "").strip() else "A2"
            out.append(_review_item(e, cls, stage, today))
            continue
        idle = (today - last_active(e)).days
        cls = None
        if status == "archived":
            cls = "A1" if str(m.get("superseded_by") or "").strip() else "A2"
            if idle < th["T_A1"]:
                cls = None
        elif status in ("pending", "draft"):
            if idle >= th["T_B"]:
                cls = "B"
        elif idle >= th["T_C"]:
            cls = "C"
        if cls is None:
            proj = str(m.get("project", ""))
            title = str(m.get("title", ""))
            if (proj == "demo" or any(k in title for k in ("临时", "测试", "示例"))) and idle >= th["T_D"]:
                cls = "D"
        if cls:
            out.append(_review_item(e, cls, "candidate", today))
    order = {"delete_pending": 0, "retire_pending": 1, "candidate": 2, "review_only": 3}
    out.sort(key=lambda x: (order.get(x["stage"], 9), -x["idle"]))
    return out


def _auto_clear_stale(entry):
    """写操作后自动清除 stale_at（编辑即复活）。"""
    if entry["meta"].get("stale_at"):
        remove_entry_fields(entry, ["stale_at"])


def recent_deletions(days=30):
    """最近 N 天删除的文档（从 git 历史读），用于看板「最近删除」与一键恢复。"""
    since = (datetime.date.today() - datetime.timedelta(days=days)).isoformat()
    code, out, _ = run_git(["log", "--diff-filter=D", "--since=" + since,
                            "--format=%H|%cs|%s", "--name-only"])
    if code != 0 or not out:
        return []
    commits = []
    cur = None
    for line in out.splitlines():
        if "|" in line:
            if cur:
                commits.append(cur)
            sha, d, msg = line.split("|", 2)
            cur = {"sha": sha, "date": d[:10], "message": msg, "files": []}
        elif line.strip() and cur is not None:
            cur["files"].append(line.strip())
    if cur:
        commits.append(cur)
    res = []
    for c in commits:
        for f in c["files"]:
            if f.endswith((".md", ".sql")):
                res.append({"file": f, "sha": c["sha"], "date": c["date"], "message": c["message"]})
    return res


CHANGELOG_RE = re.compile(r"^##\s+本版变更\s*$", re.M)
ITEM_RE = re.compile(r"^(?:[-*+]|\d+\.)\s+")


def changelog_list_end(text: str, start: int) -> int:
    """从 start 起，吃掉空行与连续列表项；遇到任何非列表内容立即停止（绝不越界删除）。"""
    end = start
    for m in re.finditer(r"[^\n]*\n?", text[start:]):
        stripped = m.group(0).strip()
        if stripped == "":
            continue
        if ITEM_RE.match(stripped):
            end = start + m.end()
            continue
        break
    return end


def changelog_md(changes) -> str:
    items = "\n".join("- " + str(c).strip() for c in changes if str(c).strip())
    return f"## 本版变更\n\n{items}\n\n"


def inject_changelog_md(rest: str, changes) -> str:
    section = changelog_md(changes)
    m = CHANGELOG_RE.search(rest)
    if m:
        head_end = rest.find("\n", m.end())
        head_end = len(rest) if head_end == -1 else head_end + 1
        end = changelog_list_end(rest, head_end)
        return rest[:m.start()] + section + rest[end:].lstrip("\n")
    m1 = re.match(r"(#\s+[^\n]*\n)", rest)
    if m1:
        return rest[:m1.end()] + "\n" + section + rest[m1.end():].lstrip("\n")
    return section + rest.lstrip("\n")


def inject_changelog_sql(rest: str, changes) -> str:
    items = "\n".join("--   - " + str(c).strip() for c in changes if str(c).strip())
    block = f"-- 本版变更:\n{items}\n\n"
    m = re.search(r"^--\s*本版变更[^\n]*\n(?:--\s*-\s[^\n]*\n)*", rest, re.M)
    if m:
        return rest[:m.start()] + block + rest[m.end():].lstrip("\n")
    return block + rest.lstrip("\n")


# ---------- API/OpenAPI 文档格式：规范骨架检查（lint）与脚手架 ----------
# 规范原文：`通用规范/文档/API 文档规范（人读 + OpenAPI + curl）`。
# 这里只做机械可判定的检查（小节是否存在、是否仍是「（待填写）」占位），不判断内容质量。
API_MD_ORDER = ["基本信息", "调用示例与变量", "数据权限与口径", "接口清单",
                "枚举与字典", "错误信息总表", "口径与边界", "部署前置", "代码位置", "待确认"]

API_MD_CHECKS = [
    ("## 基本信息", r"^##\s*基本信息"),
    ("## 调用示例与变量", r"^##\s*调用示例与变量"),
    ("## 数据权限与口径", r"^##\s*数据权限"),
    ("## 接口清单", r"^##\s*接口清单"),
    ("逐接口小节（### 请求参数/请求体）", r"^###\s*请求参数|^###\s*请求体"),
    ("curl 可执行示例", r"\bcurl\b"),
    ("失败/错误响应示例", r"失败响应|失败示例|错误示例|校验失败"),
    ("## 枚举与字典", r"^##\s*枚举"),
    ("## 错误信息总表", r"^##\s*错误信息"),
    ("## 口径与边界", r"^##\s*口径"),
    ("## 部署前置", r"^##\s*部署前置"),
    ("## 待确认", r"^##\s*待确认"),
    ("related 关联配套 OpenAPI", r"(?m)^related:[\s\S]{0,900}?OpenAPI"),
]

OPENAPI_CHECKS = [
    ("```yaml 代码块", r"```yaml"),
    ("openapi 3.x 版本声明", r"(?m)^\s*openapi:\s*3\."),
    ("info.description（平台约定/数据权限/前置）", r"(?s)info:.*?\n\s*description:"),
    ("成功响应示例", r"(?s)examples?:\s*\n?\s*success|code:\s*200"),
    ("失败响应示例", r"(?s)examples?:\s*\n?\s*fail|code:\s*500"),
    ("related 关联（须含人读文档）", r"(?m)^related:\s*(\r?\n\s*-\s*\S|\[)"),
]

PLACEHOLDER = "（待填写）"

API_MD_STUBS = {
    "基本信息": ("| 项 | 说明 |\n|---|---|\n| 请求前缀 | `（待填写）` |\n"
               "| 请求格式 | GET（query string）；POST/PUT（`application/json`） |\n"
               "| 响应格式 | `application/json`；HTTP 200 + body.code |\n"
               "| 统一响应 | `{code,msg,data}` |\n"
               "| 认证 | `Authorization: Bearer {token}` |\n"
               "| 时间格式 | `yyyy-MM-dd HH:mm:ss`（GMT+8） |\n"
               "| 数据权限 | （待填写） |\n"
               "| 权限点 | （待填写） |\n"
               "| OpenAPI 规范 | （待填写：配套 type=openapi 文档 id） |\n"
               "| 状态码 | 200 成功；500 业务校验失败；401 未登录；403 无权限 |"),
    "调用示例与变量": ("```bash\nBASE='http://127.0.0.1:8080'   # 取配套 OpenAPI 的 servers\n"
                 "TOKEN='<登录接口返回的 token>'      # 平台统一登录态\n```\n\n"
                 "> 下列 curl 只替换 `BASE` / `TOKEN` 即可直接执行。"),
    "数据权限与口径": "| 入参 | 语义 |\n|---|---|\n| 不传 | 登录人数据权限内全部（汇总） |\n\n（待填写）：写操作校验口径、越权时的报错原文。",
    "接口清单": "| # | 接口 | 方法 | 权限点 | 说明 |\n|---|---|---|---|---|\n| 1 | （待填写） | GET | — | — |",
    "枚举与字典": "| 枚举 | 值 | 含义 | 来源 |\n|---|---|---|---|\n| （待填写） | | | |",
    "错误信息总表": "| 错误信息 | 触发场景 |\n|---|---|\n| （待填写） | |",
    "口径与边界": "1. （待填写）：明确写出「本轮不做/允许」的行为（越权、null 语义、历史数据等）。",
    "部署前置": "1. （待填写）：SQL 执行顺序；2. 角色权限点整组勾选；3. 是否需重启；4. 前端改造点。",
    "代码位置": "- （待填写）：Controller / Service / Mapper / 枚举 / 前端页面（全路径）。",
    "待确认": "- （待填写）：未定口径写这里（现象 + 影响面），不得编造。",
}

OPENAPI_STUB = (
    "> 本页为 OpenAPI 3.0.x 规范，可导入 Apifox / Bruno（源文件导出："
    "`E:\\project-docs\\<project>\\api\\<业务名>-OpenAPI.yaml`）。\n"
    "> 字段与业务口径见配套人读文档（vN）。**前置**：（待填写）\n\n"
    "```yaml\n"
    "openapi: 3.0.1\n"
    "info:\n"
    "  title: （待填写）\n"
    "  version: \"1.0.0\"\n"
    "  description: |\n"
    "    ## 平台约定\n"
    "    - 响应统一 HTTP 200 + body.code（200 成功 / 500 业务失败 / 401 未登录 / 403 无权限）\n"
    "    - 认证：Authorization: Bearer {token}\n"
    "    ## 数据权限\n"
    "    - （待填写）\n"
    "    ## 前置\n"
    "    - （待填写）\n"
    "servers:\n"
    "  - url: http://127.0.0.1:8080\n"
    "    description: 测试环境\n"
    "paths: {}\n"
    "components:\n"
    "  schemas: {}\n"
    "```"
)


def _md_h2_spans(rest: str):
    """[(名称, 起始行, 结束行)]：正文里每个 H2 小节的范围（结束行=下一小节起始行或文末）。"""
    lines = rest.split("\n")
    spans = []
    for i, line in enumerate(lines):
        m = re.match(r"^##\s+(.+?)\s*$", line)
        if m:
            spans.append([m.group(1), i, len(lines)])
    for j in range(len(spans) - 1):
        spans[j][2] = spans[j + 1][1]
    return [(n, s, e) for n, s, e in spans]


def _api_section_key(name: str):
    """小节名 → 规范骨架键：去掉「一、」「1.」等序号后与骨架名互含即命中。"""
    clean = re.sub(r"^[一二三四五六七八九十0-9]+\s*[、.．:：]\s*", "", str(name)).strip()
    if len(clean) < 2:
        return ""
    for key in API_MD_ORDER:
        if clean.startswith(key) or key.startswith(clean):
            return key
    return ""


def lint_doc(dtype: str, text: str):
    """规范骨架检查：返回 {ok, missing, placeholders}（缺哪些必填小节、哪些小节还是占位）。"""
    checks = OPENAPI_CHECKS if dtype == "openapi" else API_MD_CHECKS
    missing = [label for label, rx in checks if not re.search(rx, text, re.M)]
    placeholders = []
    if dtype == "openapi":
        if PLACEHOLDER in text:
            placeholders.append("正文仍含「（待填写）」占位")
    else:
        lines = text.split("\n")
        for name, s, e in _md_h2_spans(text):
            key = _api_section_key(name)
            if key and PLACEHOLDER in "\n".join(lines[s:e]):
                placeholders.append(key)
        placeholders = sorted(set(placeholders))
    return {"ok": not missing and not placeholders, "missing": missing, "placeholders": placeholders}


def scaffold_api_md(rest: str):
    """按规范骨架补齐缺失的 H2 小节（占位内容带「（待填写）」），返回 (新正文, 插入的小节名)。"""
    spans = _md_h2_spans(rest)
    present = {k for k in (_api_section_key(n) for n, _s, _e in spans) if k}
    missing = [k for k in API_MD_ORDER if k not in present]
    if not missing:
        return rest, []
    groups = {}
    for key in missing:
        want = API_MD_ORDER.index(key)
        pos = len(rest.split("\n"))
        for name, s, _e in spans:
            other = _api_section_key(name)
            if other and API_MD_ORDER.index(other) > want:
                pos = s
                break
        groups.setdefault(pos, []).append(key)
    lines = rest.split("\n")
    for pos in sorted(groups, reverse=True):
        block = []
        for key in groups[pos]:
            block += ["", f"## {key}", ""] + API_MD_STUBS[key].split("\n") + [""]
        lines[pos:pos] = block
    return "\n".join(lines), missing


def scaffold_openapi_md(rest: str):
    """规范要求 YAML 包在 ```yaml 代码块内；没有就补一段骨架。"""
    if re.search(r"```yaml", rest):
        return rest, []
    return rest.rstrip("\n") + "\n\n" + OPENAPI_STUB + "\n", ["OpenAPI YAML 骨架"]


def run_git(args, cwd=None):
    proc = subprocess.run(["git"] + args, cwd=str(cwd or DOCS), capture_output=True, text=True)
    return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()
def run_build():
    t0 = time.monotonic()
    try:
        proc = subprocess.run(["npm", "run", "build"], cwd=str(BASE), capture_output=True, text=True, timeout=900)
        ok = proc.returncode == 0
        out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    except subprocess.TimeoutExpired:
        ok, out = False, "build timeout (>900s)"
    tail = "\n".join(out.splitlines()[-8:])
    dur = time.monotonic() - t0
    log_line(f"build {'ok' if ok else 'FAILED'} in {dur:.1f}s" + ("" if ok else " | " + tail.replace("\n", " ⏎ ")[:800]))
    return ok, tail


LOGIN_HTML = """<!DOCTYPE html>
<html lang="zh-CN" data-theme="dark">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>登录 · 文枢</title>
<link rel="icon" type="image/svg+xml" href="/favicon.svg" />
<style>
  @font-face { font-family: 'Maple Mono CN'; src: url('/fonts/MapleMono-CN-Regular.woff2') format('woff2'); font-weight: 400; font-display: swap; }
  @font-face { font-family: 'Maple Mono CN'; src: url('/fonts/MapleMono-CN-Bold.woff2') format('woff2'); font-weight: 700; font-display: swap; }
  * { box-sizing: border-box; }
  html { font-synthesis: none; -webkit-font-smoothing: antialiased; }
  :root {
    --bg: #0a0e1a; --raise: #131d33; --line: #2c3d5f; --line-soft: #1b2740;
    --text: #e8edf7; --muted: #8d99b3; --faint: #5d6a86;
    --accent: #6ea8fe; --violet: #a78bfa; --red: #f87171;
    --font-read: 'PingFang SC', 'Hiragino Sans GB', 'Microsoft YaHei', system-ui, sans-serif;
    --shadow: 0 24px 60px rgba(0, 0, 0, .45);
  }
  @media (prefers-color-scheme: light) {
    :root {
      --bg: #f6f8fc; --raise: #ffffff; --line: #c9d5e8; --line-soft: #dfe6f2;
      --text: #18202f; --muted: #5d6b85; --faint: #7b8aa3;
      --accent: #2563eb; --violet: #7c3aed; --red: #dc2626;
      --shadow: 0 18px 44px rgba(23, 42, 84, .14);
    }
  }
  body {
    margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center;
    background-color: var(--bg);
    background-image:
      radial-gradient(1100px 620px at 82% -8%, color-mix(in srgb, var(--accent) 16%, transparent), transparent 62%),
      radial-gradient(900px 520px at -8% 102%, color-mix(in srgb, var(--violet) 12%, transparent), transparent 64%);
    background-attachment: fixed;
    color: var(--text);
    font-family: 'Maple Mono CN', Consolas, monospace;
  }
  .card {
    width: min(400px, calc(100% - 40px));
    background: color-mix(in srgb, var(--raise) 78%, transparent);
    -webkit-backdrop-filter: blur(20px) saturate(150%);
    backdrop-filter: blur(20px) saturate(150%);
    border: 1px solid var(--line-soft); border-radius: 20px; padding: 32px 30px 28px;
    box-shadow: var(--shadow);
  }
  .brand { display: flex; align-items: center; gap: 12px; margin-bottom: 6px; }
  .brand img { width: 40px; height: 40px; }
  .brand h1 { margin: 0; font-family: var(--font-read); font-size: 24px; font-weight: 700; letter-spacing: 1px; color: var(--accent); }
  .sub { margin: 0 0 24px; color: var(--muted); font-size: 12.5px; letter-spacing: 0; }
  label { display: block; font-size: 12px; color: var(--muted); margin-bottom: 8px; }
  input[type=password] {
    width: 100%; height: 42px; padding: 0 14px; font-size: 14px;
    background: color-mix(in srgb, var(--bg) 60%, var(--raise)); color: var(--text);
    border: 1px solid var(--line); border-radius: 11px;
    outline: none; font-family: inherit;
    transition: border-color .16s ease, box-shadow .16s ease;
  }
  input[type=password]:focus { border-color: var(--accent); box-shadow: 0 0 0 3px color-mix(in srgb, var(--accent) 18%, transparent); }
  button {
    width: 100%; height: 42px; margin-top: 18px; cursor: pointer;
    background: linear-gradient(135deg, var(--accent), var(--violet)); color: var(--bg);
    border: 0; border-radius: 11px; font-size: 14px; font-weight: 700; font-family: inherit;
    letter-spacing: 1px;
    transition: filter .16s ease, transform .16s ease;
  }
  button:hover { filter: brightness(1.08); transform: translateY(-1px); }
  .error { margin-top: 14px; color: var(--red); font-size: 12.5px; }
  .foot { margin-top: 20px; color: var(--faint); font-size: 11.5px; }
</style>
</head>
<body>
  <form class="card" method="post" action="/login">
    <div class="brand"><img src="/logo.svg" alt="" /><h1>文枢</h1></div>
    <p class="sub">文档脉络 · 版本有迹 · 人机共读</p>
    <label for="password">访问密码</label>
    <input id="password" name="password" type="password" autofocus autocomplete="current-password" />
    <input type="hidden" name="next" value="{{NEXT}}" />
    <button type="submit">进入文枢</button>
    {{ERROR}}
    <div class="foot">内网服务 · 登录状态保留 7 天</div>
  </form>
</body>
</html>
"""


SHARE_NOTICE_HTML = """<!DOCTYPE html>
<html lang="zh-CN" data-theme="dark">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<meta name="robots" content="noindex" />
<title>{{TITLE}}</title>
<link rel="icon" type="image/svg+xml" href="/favicon.svg" />
<style>
  @font-face { font-family: 'Maple Mono CN'; src: url('/fonts/MapleMono-CN-Regular.woff2') format('woff2'); font-weight: 400; font-display: swap; }
  * { box-sizing: border-box; }
  html { font-synthesis: none; -webkit-font-smoothing: antialiased; }
  :root {
    --bg: #0a0e1a; --raise: #131d33; --line: #2c3d5f; --line-soft: #1b2740;
    --text: #e8edf7; --muted: #8d99b3; --faint: #5d6a86;
    --accent: #6ea8fe; --violet: #a78bfa;
    --font-read: 'PingFang SC', 'Hiragino Sans GB', 'Microsoft YaHei', system-ui, sans-serif;
    --shadow: 0 24px 60px rgba(0,0,0,.45);
  }
  @media (prefers-color-scheme: light) {
    :root {
      --bg: #f6f8fc; --raise: #ffffff; --line: #c9d5e8; --line-soft: #dfe6f2;
      --text: #18202f; --muted: #5d6b85; --faint: #7b8aa3;
      --accent: #2563eb; --violet: #7c3aed;
      --shadow: 0 18px 44px rgba(23, 42, 84, .14);
    }
  }
  body {
    margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center;
    background-color: var(--bg);
    background-image:
      radial-gradient(1100px 620px at 82% -8%, color-mix(in srgb, var(--accent) 16%, transparent), transparent 62%),
      radial-gradient(900px 520px at -8% 102%, color-mix(in srgb, var(--violet) 12%, transparent), transparent 64%);
    background-attachment: fixed;
    color: var(--text);
    font-family: 'Maple Mono CN', Consolas, monospace;
  }
  .card {
    width: min(440px, calc(100% - 40px));
    background: color-mix(in srgb, var(--raise) 78%, transparent);
    -webkit-backdrop-filter: blur(20px) saturate(150%);
    backdrop-filter: blur(20px) saturate(150%);
    border: 1px solid var(--line-soft); border-radius: 20px; padding: 34px 30px 28px;
    box-shadow: var(--shadow);
  }
  h1 { margin: 0 0 10px; font-family: var(--font-read); font-size: 21px; font-weight: 700; letter-spacing: 0; color: var(--accent); }
  p { margin: 0 0 10px; font-family: var(--font-read); font-size: 13.5px; line-height: 1.85; color: color-mix(in srgb, var(--text) 88%, var(--muted)); }
  .muted { color: var(--muted); font-size: 12.5px; }
  .foot { margin-top: 22px; padding-top: 16px; border-top: 1px solid var(--line-soft); }
  a.btn {
    display: inline-block; margin-top: 14px; padding: 9px 18px; border-radius: 11px;
    background: linear-gradient(135deg, var(--accent), var(--violet)); color: var(--bg);
    font-size: 13px; font-weight: 700; text-decoration: none; letter-spacing: 0;
    transition: filter .16s ease, transform .16s ease;
  }
  a.btn:hover { filter: brightness(1.08); transform: translateY(-1px); }
</style>
</head>
<body>
  <div class="card">
    <h1>{{TITLE}}</h1>
    {{BODY}}
    <div class="foot"><span class="muted">{{FOOT}}</span></div>
  </div>
</body>
</html>
"""


class Handler(http.server.SimpleHTTPRequestHandler):
    server_version = "WenShu/1.1"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def log_message(self, fmt, *args):
        try:
            line = fmt % args
        except Exception:
            return
        # 静态资源噪声不落盘，保留页面/接口/分享等有意义的请求
        if '"GET /fonts/' in line or '"GET /_astro/' in line or '"GET /pagefind/' in line:
            return
        log_line(line)

    # ---------- 静态响应：缓存头 + gzip ----------
    def _not_modified(self, etag, mtime):
        """ETag 优先、If-Modified-Since 兜底：命中则 304，省掉整篇正文。"""
        inm = self.headers.get("If-None-Match")
        if inm:
            return etag in [t.strip() for t in inm.split(",")]
        ims = self.headers.get("If-Modified-Since")
        if not ims:
            return False
        try:
            since = email.utils.parsedate_to_datetime(ims)
        except (TypeError, ValueError, OverflowError):
            return False
        if since is None:
            return False
        if since.tzinfo is None:
            since = since.replace(tzinfo=datetime.timezone.utc)
        return datetime.datetime.fromtimestamp(mtime, datetime.timezone.utc).replace(microsecond=0) <= since

    def _gzip_ok(self, path, size):
        if size < GZIP_MIN_BYTES:
            return False
        if pathlib.PurePosixPath(path).suffix.lower() not in COMPRESSIBLE_EXTS:
            return False
        accept = self.headers.get("Accept-Encoding", "")
        return "gzip" in accept.lower()

    def send_head(self):
        """替换标准库实现：补 Cache-Control / ETag / Vary，并对文本资源按需 gzip。

        其余行为（目录 301、index 页、404）与标准库保持一致，避免分叉。
        """
        path = self.translate_path(self.path)
        if os.path.isdir(path):
            parts = urllib.parse.urlsplit(self.path)
            if not parts.path.endswith(("/", "%2f", "%2F")):
                self.send_response(301)
                self.send_header("Location", urllib.parse.urlunsplit(
                    (parts[0], parts[1], parts[2] + "/", parts[3], parts[4])))
                self.send_header("Content-Length", "0")
                self.end_headers()
                return None
            for index in self.index_pages:
                candidate = os.path.join(path, index)
                if os.path.isfile(candidate):
                    path = candidate
                    break
            else:
                return self.list_directory(path)
        ctype = self.guess_type(path)
        if path.endswith("/"):
            self.send_error(404, "File not found")
            return None
        try:
            handle = open(path, "rb")
        except OSError:
            self.send_error(404, "File not found")
            return None
        try:
            stat = os.fstat(handle.fileno())
            etag = 'W/"%x-%x"' % (stat.st_size, int(stat.st_mtime))
            cache = cache_control_for(self.path)
            if self._not_modified(etag, stat.st_mtime):
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", cache)
                self.end_headers()
                handle.close()
                return None
            compressible = pathlib.PurePosixPath(path).suffix.lower() in COMPRESSIBLE_EXTS
            body = None
            if self._gzip_ok(path, stat.st_size):
                body = gzip.compress(handle.read(), 6)
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
                self.send_header("Content-Length", str(len(body)))
            else:
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(stat.st_size))
                if compressible:
                    self.send_header("Vary", "Accept-Encoding")
            self.send_header("Last-Modified", self.date_time_string(stat.st_mtime))
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", cache)
            self.end_headers()
            if body is not None:
                handle.close()
                return io.BytesIO(body)
            return handle
        except Exception:
            handle.close()
            raise

    # ---------- 工具 ----------
    def cookies(self):
        raw = self.headers.get("Cookie", "")
        out = {}
        for part in raw.split(";"):
            if "=" in part:
                k, v = part.strip().split("=", 1)
                out[k] = urllib.parse.unquote(v)
        return out

    def queue_cookie(self, name, value, max_age):
        if not hasattr(self, "_pending_cookies"):
            self._pending_cookies = []
        self._pending_cookies.append(
            f"{name}={urllib.parse.quote(value)}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Lax"
        )

    def send_response(self, code, message=None):
        super().send_response(code, message)
        for cookie in getattr(self, "_pending_cookies", []):
            self.send_header("Set-Cookie", cookie)
        self._pending_cookies = []

    def is_authed(self):
        sid = self.cookies().get("ws_sid")
        return bool(sid and sessions.get(sid, 0) > now_ts())

    def login_throttle_key(self):
        """限速按来源地址聚合；拿不到地址时落到同一个桶，宁可从严。"""
        address = getattr(self, "client_address", None)
        return address[0] if address else "unknown"

    def revoke_session(self):
        """注销必须让已复制的会话 ID 立即失效，而不只是清掉浏览器 Cookie。"""
        sid = self.cookies().get("ws_sid")
        if not sid:
            return
        with lock:
            if sessions.pop(sid, None) is not None:
                save_sessions()

    def share_tokens(self):
        """cookie 里可能同时持有多个分享 token（逗号分隔，向后兼容旧的单值）。"""
        raw = self.cookies().get("ws_share") or ""
        return [t for t in (x.strip() for x in raw.split(",")) if t]

    def remember_share_token(self, token, max_age):
        """把 token 并入 cookie，保留其他仍有效的 token（上限 16 个防无限增长）。"""
        toks = [t for t in self.share_tokens()
                if t != token and share_valid(shares.get(t))]
        toks.append(token)
        self.queue_cookie("ws_share", ",".join(toks[-16:]), max_age)

    def share_grants(self):
        return [shares[t] for t in self.share_tokens() if share_valid(shares.get(t))]

    def grant_denial(self, item, path):
        """返回 None 表示该分享覆盖此路径；否则返回不可访问的原因文案。"""
        if any(path.startswith(p) for p in SHARE_ASSET_PREFIXES):
            return None
        if path.startswith("/files/"):
            token = next((t for t in self.share_tokens() if shares.get(t) is item), "")
            return None if path in share_files(token, item) else "该分享不包含此附件"
        scope = module_scope(item)
        if not scope:
            target = urllib.parse.unquote(item.get("path", "")).rstrip("/")
            if path.rstrip("/") == target or path.rstrip("/").startswith(target + "/"):
                return None
            return "该分享不包含此内容"
        # 模块/项目分享：落地页 + 作用域内的当前版文档
        bare = path.split("?")[0].rstrip("/")
        if scope["kind"] == "topic":
            if bare == "/topics/" + scope["topic"]:
                return None
        else:
            if bare == "/projects/" + scope["project"]:
                return None
        entry = snapshot()["by_url"].get(doc_path_key(path))
        if entry and any(e["id"] == entry["id"] for e in module_entries(item)):
            return None
        return "该分享不包含此内容"

    def share_page_like(self, path):
        """该路径是否是「需要访客模式标志的 HTML 页面」（排除附件/接口/静态资源/入口）。"""
        if path.startswith(("/files/", "/api/", "/pagefind/", "/s/")):
            return False
        if path in ("/login", "/logout"):
            return False
        if any(path.startswith(p) for p in SHARE_ASSET_PREFIXES):
            return False
        if path in PUBLIC_FILES or path.startswith("/favicon"):
            return False
        return not path.endswith((".json", ".js", ".css", ".svg", ".png", ".woff2"))

    def grant_allows(self, path):
        grants = self.share_grants()
        for item in grants:
            if self.grant_denial(item, path) is None:
                return True
        return False

    def redirect(self, location, code=303):
        self.send_response(code)
        # HTTP 头只能是 latin-1：非 ASCII 的跳转目标（如中文文档路径）先按 URL 规则转义，
        # 否则编码头部时会抛异常并直接断连，浏览器拿不到任何响应。
        try:
            location.encode("latin-1")
        except UnicodeEncodeError:
            location = urllib.parse.quote(location, safe="/?&=#%:+~")
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def json_response(self, code, obj):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def login_page(self, error="", code=200, retry_after=None):
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        nxt = safe_next(qs.get("next", ["/"])[0])
        body = LOGIN_HTML.replace("{{ERROR}}", f'<div class="error">{escape(error)}</div>' if error else "")
        body = body.replace("{{NEXT}}", escape(nxt, quote=True))
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        if retry_after is not None:
            self.send_header("Retry-After", str(retry_after))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def notice_page(self, title, lines, foot="文枢 · 分享链接", code=200, link=None, links=None, head=False):
        body = "".join(f"<p>{escape(t)}</p>" for t in lines)
        for text, href in ([link] if link else []) + list(links or []):
            body += f'<a class="btn" href="{escape(href, quote=True)}">{escape(text)}</a>'
        page = (SHARE_NOTICE_HTML.replace("{{TITLE}}", escape(title))
                .replace("{{BODY}}", body)
                .replace("{{FOOT}}", escape(foot)))
        data = page.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        # HEAD 只发头部：写正文会让复用连接上的下一个响应错位。
        if not head and self.command != "HEAD":
            self.wfile.write(data)

    def share_invalid_page(self, token, head=False):
        """分享链接不可用的四种原因，给出可区分的文案。"""
        item = shares.get(token)
        if item is None:
            return self.notice_page(
                "分享链接无效",
                ["这个链接不存在，或已被分享者删除。", "请向分享者索取新的链接。"],
                link=("重新登录站点", "/login"), head=head)
        if item.get("revoked_at"):
            stamp = datetime.datetime.fromtimestamp(float(item["revoked_at"])).strftime("%Y-%m-%d %H:%M")
            return self.notice_page(
                "分享已被撤销",
                ["分享者已主动撤销这份分享，链接即刻失效。", f"撤销时间：{stamp}"],
                link=("重新登录站点", "/login"), head=head)
        if item.get("expires", 0) <= now_ts():
            stamp = datetime.datetime.fromtimestamp(float(item.get("expires", 0))).strftime("%Y-%m-%d %H:%M")
            return self.notice_page(
                "分享已过期",
                [f"这份分享的有效期已于 {stamp} 结束。", "如仍需查看，请向分享者申请延长。"],
                link=("重新登录站点", "/login"), head=head)
        return self.notice_page("分享不可用", ["链接状态异常，请向分享者索取新链接。"], head=head)

    def share_no_token_page(self, head=False):
        """访客带着 ?share=1 直接打开文档深链、但从未经入口拿到凭证。

        跳登录页会让人以为站点要密码（实测中最常见的困惑来源），这里给出可理解的说明。
        """
        return self.notice_page(
            "分享链接未激活",
            ["这份分享的凭证只在分享入口链接首次打开时下发一次。",
             "你打开的是文档地址（地址里只有 ?share=1，它只是访客视图标志，不是凭证）。",
             "请向分享者索取以 /s/ 开头的分享入口链接，从那里进入即可看到全部内容。"],
            link=("重新登录站点", "/login"), head=head)

    def share_denied_page(self, reason, item=None, head=False):
        # 「返回分享首页」应回到这份分享自己的落地页（单篇=文档页，模块=主题页），
        # 并额外给出「以站点密码登录」出口，避免站点主人被卡死在这页。
        home = "/"
        scope = module_scope(item) if item else None
        if scope:
            home = scope_landing(scope)
        elif item and item.get("path"):
            home = item["path"] + ("&" if "?" in item["path"] else "?") + "share=1"
        nxt = "/login?next=" + urllib.parse.quote(self.path)
        return self.notice_page(
            "该分享不包含此内容",
            [reason, "这份分享只覆盖被分享者开放的那部分文档。"],
            links=[("返回分享首页", home), ("以站点密码登录", nxt)], head=head)

    # ---------- 分享 API（凭 ws_share cookie 鉴权） ----------
    def _pick_share(self, qs):
        """按客户端给出的上下文定位它所处的那一份分享（多token 时不会认错作用域）。"""
        grants = self.share_grants()
        if not grants:
            return None, []
        topic = (qs.get("topic", [""])[0] or "").strip()
        project = (qs.get("project", [""])[0] or "").strip()
        dtype = (qs.get("type", [""])[0] or "").strip()
        path = (qs.get("path", [""])[0] or "").strip()
        # A2：项目类型分享没有 topic，必须独立成一条匹配分支
        if project:
            for item in grants:
                sc = module_scope(item)
                if not sc or sc["kind"] != "project" or sc["project"] != project:
                    continue
                if dtype and sc["type"] and sc["type"] != dtype:
                    continue
                return item, grants
        if topic:
            for item in grants:
                sc = module_scope(item)
                if sc and sc["kind"] == "topic" and sc["topic"] == topic and (
                        not project or not sc["projects"] or project in sc["projects"]):
                    return item, grants
        key = doc_path_key(path)
        # 作用域分享的文档页：按文档反查它属于哪个分享（页面本身不知道自己的主题/项目）。
        # 两条约束缺一不可：
        #   1) 必须先于单篇匹配——同一浏览器同时持有「项目分享 + 其中某篇的单篇分享」时，
        #      若先命中单篇会返回 scope=doc，访客从模块侧栏点进来就会丢掉模块视图。
        #   2) 只能匹配该作用域的「当前版」——模块/项目分享只暴露最新链头（含 pending），
        #      历史版与已归档不开放；单篇分享仍可指向任意版本（下面的单篇分支负责）。
        if path:
            entry = snapshot()["by_url"].get(key)
            if entry:
                for item in grants:
                    sc = module_scope(item)
                    if sc and any(e["id"] == entry["id"] for e in scope_entries(sc)):
                        return item, grants
        for item in grants:
            if not module_scope(item) and doc_path_key(item.get("path", "")) == key:
                return item, grants
        return None, grants

    def api_share_ctx(self, qs):
        """访客侧上下文：我是哪个模块的访客 + 该模块当前可见文档清单（驱动侧栏与标题）。"""
        picked, grants = self._pick_share(qs)
        if not picked:
            return self.json_response(404, {"error": "当前浏览器没有覆盖此页面的分享", "grants": len(grants)})
        scope = module_scope(picked)
        entry = snapshot()["by_url"].get(doc_path_key(qs.get("path", [""])[0] or ""))
        if not scope:
            return self.json_response(200, {
                "scope": "doc", "expires": picked.get("expires", 0), "docs": [], "search": True,
                "topic": str(entry["meta"].get("topic", "")) if entry else "",
                "project": str(entry["meta"].get("project", "")) if entry else "",
                "type": str(entry["meta"].get("type", "")) if entry else "",
            })
        entries = module_entries(picked)
        return self.json_response(200, {
            "scope": scope["kind"], "kind": scope["kind"],
            "topic": scope["topic"], "project": scope["project"], "type": scope["type"],
            "label": scope_label(scope),
            "expires": picked.get("expires", 0),
            "projects": sorted(scope["projects"]) if scope["projects"] else [],
            "search": True,
            "docs": [{"id": e["id"], "title": str(e["meta"].get("title", "")),
                      "type": str(e["meta"].get("type", "")), "status": str(e["meta"].get("status", "")),
                      "url": doc_url(e["id"])} for e in entries],
        })

    def api_share_search(self, qs):
        """分享作用域内全文搜索：实时读文档库源文件做朴素子串匹配（中文无需分词）。"""
        term = (qs.get("q", [""])[0] or "").strip()
        if not term:
            return self.json_response(400, {"error": "缺少搜索词"})
        if len(term) > 100:
            return self.json_response(400, {"error": "搜索词过长"})
        picked, grants = self._pick_share(qs)
        if not picked:
            return self.json_response(404, {"error": "当前分享不覆盖此范围", "grants": len(grants)})
        scope = module_scope(picked)
        if scope:
            pool = module_entries(picked)
        else:
            entry = snapshot()["by_url"].get(doc_path_key(qs.get("path", [""])[0] or ""))
            pool = [entry] if entry else []
        results = search_module(pool, term)
        return self.json_response(200, {"scope": scope["topic"] if scope else "doc",
                                        "count": len(results), "results": results})

    # ---------- 分享管理（凭站点登录鉴权） ----------
    def api_shares_list(self):
        out = []
        for token, item in shares.items():
            brief = share_brief(token, item)
            if brief["revoked"]:
                brief["state"] = "revoked"
            elif item.get("expires", 0) <= now_ts():
                brief["state"] = "expired"
            else:
                brief["state"] = "active"
            out.append(brief)
        out.sort(key=lambda x: (-float(x.get("expires") or 0), x.get("created") or 0))
        return self.json_response(200, {"count": len(out), "shares": out})

    def api_module_docs(self, qs):
        """主题或项目（可再按类型）当前版文档清单（分享二次确认用，登录即可访问）。"""
        topic = (qs.get("topic", [""])[0] or "").strip()
        project = (qs.get("project", [""])[0] or "").strip()
        dtype = (qs.get("type", [""])[0] or "").strip()
        snap = snapshot()
        if topic:
            entries = list(snap["modules"].get(topic, []))
        elif project:
            entries = list(snap["by_project"].get(project, []))
            if dtype:
                entries = [e for e in entries
                           if str(e["meta"].get("type") or "other").strip() == dtype]
        else:
            return self.json_response(400, {"error": "topic 或 project 必填"})
        return self.json_response(200, {
            "topic": topic, "project": project, "type": dtype,
            "count": len(entries),
            "docs": [{"id": e["id"], "title": str(e["meta"].get("title", "")),
                      "type": str(e["meta"].get("type", "")),
                      "status": str(e["meta"].get("status", "")),
                      "project": str(e["meta"].get("project", "")), "url": doc_url(e["id"])}
                     for e in entries],
        })

    def api_share_revoke(self, payload):
        token = str(payload.get("token", "")).strip()
        item = shares.get(token)
        if not item:
            return self.json_response(404, {"error": "分享不存在"})
        if item.get("revoked_at"):
            return self.json_response(200, {"token": token, "revoked": True, "unchanged": True})
        with lock:
            item["revoked_at"] = now_ts()
            _SHARE_FILE_CACHE.pop(token, None)
            save_shares()
        return self.json_response(200, {"token": token, "revoked": True,
                                        "scope": scope_label(module_scope(item)) or "doc"})

    # ---------- Admin API ----------
    def api_auth(self):
        """API Key 校验。

        请求头可以携带任意非 ASCII 字节，而 secrets.compare_digest 比较含非 ASCII
        字符的 str 会抛 TypeError；未捕获异常会直接断开连接，连 401 都拿不到。
        因此统一编码成 bytes 再比较：任何输入都走同一条常量时间路径。
        """
        key = self.headers.get("X-API-Key", "")
        if not API_TOKEN:
            return False
        try:
            return secrets.compare_digest(key.encode("utf-8", "surrogateescape"),
                                          API_TOKEN.encode("utf-8", "surrogateescape"))
        except Exception:  # noqa: BLE001
            return False

    def request_body(self):
        """读取请求体：长度必须是非负整数且不超过上限。

        直接 int() 解析畸形长度会抛未捕获异常并断开连接；负数或超大值会让
        rfile.read() 一直等数据，把工作线程占死。两种都改为明确的错误响应。
        """
        raw = self.headers.get("Content-Length", "0")
        try:
            length = int(raw)
        except (TypeError, ValueError):
            raise ApiError(400, "Content-Length 非法")
        if length < 0 or length > MAX_BODY_BYTES:
            raise ApiError(413, "请求体过大或长度非法")
        return self.rfile.read(length) if length else b""

    def read_json_body(self):
        body = self.request_body()
        return json.loads(body.decode("utf-8")) if body else {}

    def entry_brief(self, e):
        m = e["meta"]
        lifecycle = None
        if m.get("retired_at"):
            lifecycle = "retired"
        elif m.get("stale_at"):
            lifecycle = "stale"
        return {
            "id": e["id"], "title": m.get("title", ""), "project": m.get("project", ""),
            "domain": m.get("domain", ""), "topic": m.get("topic", ""), "type": m.get("type", ""),
            "status": m.get("status", ""), "date": m.get("date", ""),
            "version": m.get("version"), "url": doc_url(e["id"]),
            "summary": m.get("summary", ""), "related": m.get("related", []),
            "supersedes": m.get("supersedes"), "superseded_by": m.get("superseded_by"),
            "lifecycle": lifecycle,
        }

    def admin_pending(self):
        entries = read_entries()
        items = [self.entry_brief(e) for e in entries if e["meta"].get("status") == "pending"]
        stale = [i for i in items if i.get("lifecycle") == "stale"]
        active = [i for i in items if not i.get("lifecycle")]
        return self.json_response(200, {"count": len(items), "active": active, "stale": stale})

    # ---------- 语义检索（本地嵌入模型；只读，不改变任何既有行为） ----------

    def _semantic_ready(self):
        """返回 (是否可用, 说明)。任何异常都降级为「不可用」并说明原因。"""
        if embed_index is None:
            return False, f"embed_index 不可用: {_EMBED_ERR}"
        try:
            ok, why = embed_index.health()
            if not ok:
                return False, f"嵌入服务不可用: {why}"
            st = embed_index.stats()
            if not st.get("ready"):
                return False, "索引尚未建立（服务端执行 python3 embed_index.py build）"
            return True, st
        except Exception as exc:                               # noqa: BLE001
            return False, f"{type(exc).__name__}: {exc}"

    def admin_semantic(self, qs):
        """语义检索（只读）：GET /api/admin/semantic?query=…&k=5&project=&topic=&type=

        与 /api/admin/context 的子串匹配互补——这里按语义相似度召回，能命中「换个说法」的文档。
        """
        query = (qs.get("query", [""])[0] or "").strip()
        if not query:
            return self.json_response(400, {"error": "缺少 query"})
        if len(query) > 200:
            return self.json_response(400, {"error": "query 过长（<=200 字）"})
        try:
            k = max(1, min(20, int((qs.get("k", ["5"])[0] or 5))))
        except ValueError:
            return self.json_response(400, {"error": "k 必须是整数"})
        project = (qs.get("project", [""])[0] or "").strip() or None
        topic = (qs.get("topic", [""])[0] or "").strip() or None
        dtype = (qs.get("type", [""])[0] or "").strip() or None
        ready, info = self._semantic_ready()
        if not ready:
            return self.json_response(503, {"error": info})
        t0 = time.monotonic()
        hits = embed_index.search(query, k=k, project=project, topic=topic, dtype=dtype)
        for h in hits:
            h["url"] = doc_url(str(h["id"]))
        log_line(f"semantic query={query[:40]!r} k={k} hits={len(hits)} in {time.monotonic() - t0:.2f}s")
        return self.json_response(200, {"query": query, "count": len(hits),
                                        "model": info.get("model"), "dim": info.get("dim"),
                                        "took_ms": int((time.monotonic() - t0) * 1000),
                                        "results": hits})

    def admin_similar(self, qs):
        """相似文档（只读）：GET /api/admin/similar?id=…&k=5  → related 建议 / 重复内容自查"""
        doc_id = (qs.get("id", [""])[0] or "").strip()
        if not doc_id:
            return self.json_response(400, {"error": "缺少 id"})
        try:
            k = max(1, min(20, int((qs.get("k", ["5"])[0] or 5))))
        except ValueError:
            return self.json_response(400, {"error": "k 必须是整数"})
        ready, info = self._semantic_ready()
        if not ready:
            return self.json_response(503, {"error": info})
        entries = read_entries()
        entry = find_entry(entries, doc_id)
        if not entry:
            return self.json_response(404, {"error": "文档不存在: " + doc_id})
        hits = embed_index.similar(str(entry["id"]), k=k)
        for h in hits:
            h["url"] = doc_url(str(h["id"]))
        own = entry["meta"].get("related") or []
        if isinstance(own, list):
            for h in hits:
                h["already_related"] = any(str(h["id"]).lower() == str(r).lower() for r in own)
        return self.json_response(200, {"id": entry["id"], "url": doc_url(str(entry["id"])),
                                        "count": len(hits), "model": info.get("model"), "results": hits})

    def admin_context(self, qs):
        entries = read_entries()
        project_f = (qs.get("project", [""])[0] or "").strip()
        topic_f = (qs.get("topic", [""])[0] or "").strip()
        query = (qs.get("query", [""])[0] or "").strip().lower()
        tree = {}
        for e in entries:
            m = e["meta"]
            proj = str(m.get("project", "?"))
            topic = str(m.get("topic", "?"))
            if project_f and proj != project_f:
                continue
            if topic_f and topic != topic_f:
                continue
            if query:
                hay = " ".join(str(m.get(k, "")) for k in ("title", "topic", "summary", "project")).lower()
                if query not in hay and query not in e["text"][:3000].lower():
                    continue
            tree.setdefault(proj, {}).setdefault(topic, []).append(e)
        projects = []
        for proj, topics in sorted(tree.items()):
            tlist = []
            for topic, items in sorted(topics.items()):
                tlist.append({
                    "name": topic,
                    "count": len(items),
                    "pending": sum(1 for e in items if e["meta"].get("status") == "pending"),
                    "docs": [self.entry_brief(e) for e in sorted(items, key=lambda x: str(x["meta"].get("date", "")), reverse=True)],
                })
            projects.append({
                "name": proj,
                "count": sum(t["count"] for t in tlist),
                "pending": sum(t["pending"] for t in tlist),
                "topics": tlist,
            })
        pending = [self.entry_brief(e) for e in entries if e["meta"].get("status") == "pending"]
        return self.json_response(200, {"count": len(entries), "pending_count": len(pending),
                                        "projects": projects, "pending": pending})

    def admin_doc(self, qs):
        doc_id = (qs.get("id", [""])[0] or "").strip()
        entries = read_entries()
        e = find_entry(entries, doc_id)
        if not e:
            return self.json_response(404, {"error": "文档不存在: " + doc_id})
        if e["kind"] == "md":
            meta, rest = parse_md(e["text"])
        else:
            meta, rest = parse_sql_meta(e["text"])
        brief = self.entry_brief(e)
        brief["body"] = rest.lstrip("\n")
        brief["meta"] = meta
        return self.json_response(200, brief)

    def admin_write(self, mutate, rebuild=True):
        """写入口：rebuild=False 时只落盘 + 提交，不触发全站构建（状态翻转走这条路）。"""
        t0 = time.monotonic()
        with WRITE_LOCK:
            entries = read_entries()
            # 回滚要能撤销本次新建：先记下改动前的文件与目录集合。
            before_files = {p for p in DOCS.rglob("*") if p.is_file()} if DOCS.exists() else set()
            before_dirs = {p for p in DOCS.rglob("*") if p.is_dir()} if DOCS.exists() else set()
            try:
                info = mutate(entries)
            except ApiError as exc:
                return self.json_response(exc.code, {"error": exc.message})
            except Exception as exc:  # noqa: BLE001
                return self.json_response(500, {"error": f"内部错误: {exc}"})
            tail = ""
            if rebuild:
                ok, tail = run_build()
                if not ok:
                    # 构建失败不能静默丢改动：先把工作区 diff 存成救援补丁，再回滚文档库
                    _, diff, _ = run_git(["diff", "HEAD"])
                    if diff.strip():
                        try:
                            (BASE / "build-failed-rescue.patch").write_text(diff + "\n", encoding="utf-8")
                            log_line(f"write rollback: rescued {len(diff)}B diff -> build-failed-rescue.patch")
                        except OSError:
                            pass
                    run_git(["checkout", "--", "."])
                    # checkout 只还原已跟踪文件；本次新建的未跟踪文件必须显式删除，
                    # 否则「已回滚」是假的，文档库里会留下构建失败的新文档。
                    for created in sorted(p for p in (DOCS.rglob("*") if DOCS.exists() else [])
                                          if p.is_file() and p not in before_files):
                        try:
                            created.unlink()
                        except OSError:
                            pass
                    for created_dir in sorted((p for p in (DOCS.rglob("*") if DOCS.exists() else [])
                                               if p.is_dir() and p not in before_dirs),
                                              key=lambda p: len(p.parts), reverse=True):
                        try:
                            created_dir.rmdir()
                        except OSError:
                            pass
                    log_line(f"write FAILED (build) in {time.monotonic() - t0:.1f}s | " + tail.replace("\n", " ⏎ ")[:600])
                    return self.json_response(500, {"error": "构建失败，已回滚（改动已存入 build-failed-rescue.patch）", "detail": tail})
            # noop（同状态重复切换）没有任何文件改动，此时 git commit 必然报
            # "nothing to commit" 并让接口回 500。这里直接短路返回，语义也更诚实：
            # 没改动就不该产生一次提交。
            if isinstance(info, dict) and info.get("unchanged"):
                invalidate_snapshot()
                info.update({"ok": True, "built": bool(rebuild), "commit": ""})
                log_line(f"write noop in {time.monotonic() - t0:.1f}s"
                         f"{'' if rebuild else ' (no build)'} :: {info.get('id', '')}")
                return self.json_response(200, info)
            msg = info.pop("commit_message", "chore: wenshu api update")
            add_code, _, add_err = run_git(["add", "-A"])
            if add_code != 0:
                # 版本控制失败不能报成功：改动已落盘并构建，但没有提交。
                invalidate_snapshot()
                log_line(f"write FAILED (git add) in {time.monotonic() - t0:.1f}s | "
                         + (add_err or "").replace("\n", " ⏎ ")[:600])
                return self.json_response(500, {
                    "error": "Git add 失败：改动已写入文档库并完成构建，但未提交",
                    "detail": add_err or "git add failed"})
            code, _, commit_err = run_git(["commit", "-m", msg])
            if code != 0:
                # 版本控制失败不能报成功：改动已落盘并构建，但没有提交。
                invalidate_snapshot()
                log_line(f"write FAILED (git commit) in {time.monotonic() - t0:.1f}s | "
                         + (commit_err or "").replace("\n", " ⏎ ")[:600])
                return self.json_response(500, {
                    "error": "Git commit 失败：改动已写入文档库并完成构建，但未提交",
                    "detail": commit_err or "git commit failed"})
            _, commit, _ = run_git(["rev-parse", "--short", "HEAD"])
            invalidate_snapshot()
            global _URL_MAP
            _URL_MAP = build_url_map()
            if isinstance(info, dict) and info.get("id") and "url" in info:
                info["url"] = doc_url(str(info["id"]))
            # 状态翻转（rebuild=False）不改正文，向量来自正文、retired 过滤看 retired_at，
            # 都不受 status 影响；此处若也刷新会让一次切换白白重嵌入整篇文档（实测 4~18s）。
            if rebuild and embed_index is not None and isinstance(info, dict) and info.get("id"):
                try:
                    mode = embed_index.refresh_after_write(read_entries())
                    if info.pop("_suggest", False):
                        sug = embed_index.suggest_related(str(info["id"]))
                        if sug:
                            info["suggest_related"] = [dict(x, url=doc_url(str(x["id"]))) for x in sug]
                    if mode and mode != "clean":
                        log_line(f"semantic index: {mode}")
                except Exception as exc:                       # noqa: BLE001
                    log_line(f"semantic index failed: {type(exc).__name__}: {exc}")
            info.update({"ok": True, "built": bool(rebuild), "commit": commit})
            log_line(f"write ok in {time.monotonic() - t0:.1f}s"
                     f"{'' if rebuild else ' (no build)'} commit={commit or '-'} :: {msg}")
            return self.json_response(200, info)

    def admin_lint(self, qs):
        """规范骨架体检 + 主题治理（只读）。

        除 api/openapi 的骨架缺口外，还按项目统计「只有一篇文档的主题」：
        主题泛滥是慢慢长出来的，靠可见性收敛比靠拦截有效。
        """
        project = (qs.get("project", [""])[0] or "").strip()
        dtype = (qs.get("type", [""])[0] or "").strip()
        doc_id = (qs.get("id", [""])[0] or "").strip()
        entries = read_entries()
        docs, scanned = [], 0
        for e in sorted(entries, key=lambda x: x["id"]):
            t = str(e["meta"].get("type") or "other")
            if t not in ("api", "openapi"):
                continue
            if project and str(e["meta"].get("project") or "") != project:
                continue
            if dtype and t != dtype:
                continue
            if doc_id and e["id"].lower() != doc_id.lower():
                continue
            scanned += 1
            fmt = lint_doc(t, e["text"])
            if not fmt["ok"]:
                docs.append({"id": e["id"], "type": t,
                             "project": str(e["meta"].get("project") or ""),
                             "status": str(e["meta"].get("status") or ""),
                             "url": doc_url(e["id"]),
                             "missing": fmt["missing"], "placeholders": fmt["placeholders"]})
        return self.json_response(200, {"scanned": scanned, "count": len(docs), "docs": docs,
                                        "topics": topic_stats(entries)})

    def admin_create(self, payload):
        def mutate(entries):
            project = str(payload.get("project", "")).strip()
            topic = resolve_topic(str(payload.get("topic", "")).strip())
            dtype = str(payload.get("type", "sql")).strip()
            title = str(payload.get("title", "")).strip()
            content = str(payload.get("content", ""))
            if not project:
                raise ApiError(400, "project 必填")
            if not topic:
                raise ApiError(400, "topic 必填")
            if dtype not in DOC_TYPES:
                raise ApiError(400, "type 必须是: " + "/".join(DOC_TYPES))
            if not title:
                raise ApiError(400, "title 必填")
            if not content.strip():
                raise ApiError(400, "content 必填")
            # 版本号先校验再算路径：放到写入前，才能保证非法值时既不建文件也不报 500。
            version = doc_version(payload["version"]) if payload.get("version") is not None else None
            project = doc_path_segment(project, "project")
            domain = str(payload.get("domain", "")).strip()
            if domain:
                domain = doc_path_segment(domain, "domain")
            status = str(payload.get("status", DEFAULT_STATUS[dtype])).strip()
            if status not in STATUS_SETS[dtype]:
                raise ApiError(400, f"{dtype} 的状态只能是 {STATUS_SETS[dtype]}")
            if status == "archived":
                raise ApiError(400, "新建文档不能直接置为 archived（归档只能来自升版自动归档或后续人工状态操作）")
            related = payload.get("related") or []
            if not isinstance(related, list):
                raise ApiError(400, "related 必须是数组")
            bad = [r for r in related if not resolve_ref(entries, str(r))]
            if bad:
                raise ApiError(400, "related 引用不存在: " + ", ".join(map(str, bad)))
            date = str(payload.get("date") or datetime.date.today().isoformat())
            if dtype in TYPE_SUBDIR:
                parts = [project] + ([domain] if domain else []) + [TYPE_SUBDIR[dtype]]
            elif domain:
                parts = [project, domain]
            else:
                parts = [project, "文档"]
            target_dir = DOCS.joinpath(*parts)
            if dtype == "sql":
                fname = str(payload.get("filename") or "").strip()
                if not fname:
                    slug = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", topic).strip("-") or "migration"
                    fname = f"迁移-{date.replace('-', '')}-{slug}"
                if not fname.endswith(".sql"):
                    fname += ".sql"
            else:
                fname = re.sub(r'[\\/:*?"<>|]', "-", title)
                if not fname.endswith(".md"):
                    fname += ".md"
            fname = doc_path_segment(fname, "filename")
            path = target_dir / fname
            try:
                path.relative_to(DOCS)
            except ValueError:
                raise ApiError(400, "文档路径必须位于文档库内")
            if path.exists():
                raise ApiError(409, "文件已存在: " + path.relative_to(DOCS).as_posix())
            head = {"title": path.stem if dtype == "sql" else title, "project": project}
            if domain:
                head["domain"] = domain
            head.update({"topic": topic, "type": dtype, "status": status})
            if version is not None:
                head["version"] = version
            head["date"] = date
            if related:
                head["related"] = [str(r) for r in related]
            if payload.get("summary"):
                head["summary"] = str(payload["summary"])
            path.parent.mkdir(parents=True, exist_ok=True)
            text = ""
            scaffolded = []
            if dtype == "sql":
                path.write_text(render_sql_meta(head, content.lstrip("\n")), encoding="utf-8")
            else:
                # api/openapi：按《API 文档规范》骨架补齐缺失小节（scaffold=false 可关闭）
                if dtype in ("api", "openapi") and payload.get("scaffold") is not False:
                    if dtype == "openapi":
                        content, scaffolded = scaffold_openapi_md(content)
                    else:
                        content, scaffolded = scaffold_api_md(content)
                text = render_md(head, "\n" + content.lstrip("\n"))
                path.write_text(text, encoding="utf-8")
            rel = path.relative_to(DOCS).as_posix()
            doc_id = rel.rsplit(".", 1)[0]
            out = {"id": doc_id, "url": doc_url(doc_id), "path": rel,
                   "commit_message": f"feat: 新建文档 {doc_id}", "_suggest": True,
                   # 只建议不拒绝：相近主题列出来，由写文档的人决定合并还是新建。
                   "topic_hint": topic_suggestions(topic, entries)}
            if dtype in ("api", "openapi"):
                out["scaffold"] = scaffolded
                out["format"] = lint_doc(dtype, text)
            return out

        return self.admin_write(mutate)

    def admin_version(self, payload):
        def mutate(entries):
            src_id = str(payload.get("id", "")).strip()
            content = str(payload.get("content", ""))
            if not src_id:
                raise ApiError(400, "id 必填")
            if not content.strip():
                raise ApiError(400, "content 必填")
            entry = find_entry(entries, src_id)
            if not entry:
                raise ApiError(404, "文档不存在: " + src_id)
            meta = entry["meta"]
            dtype = str(meta.get("type", "other"))
            status = str(meta.get("status") or "").strip()
            changes = payload.get("changes")
            if dtype == "sql":
                if status != "executed":
                    raise ApiError(400, f"当前 SQL 状态为「{status or '未设置'}」：未执行（pending）的 SQL 请用 wenshu_update 或 wenshu_patch 原地修改，仅已执行（executed）后才出新迁移")
            elif dtype in ("api", "openapi"):
                if status != "implemented":
                    raise ApiError(400, f"当前接口文档状态为「{status or '未设置'}」：未实现（pending/draft）请用 wenshu_update 或 wenshu_patch 原地修改，仅已实现（implemented）且改动较大时才升版")
                if payload.get("major_change") is not True:
                    raise ApiError(400, "升版被拒：需要明确声明 major_change=true（仅当当前版本已实现且改动较大：新增/删除接口、契约实质变化或大范围改写）")
                if not (isinstance(changes, list) and [c for c in changes if str(c).strip()]):
                    raise ApiError(400, "升版被拒：必须填写 changes（一条一个改动点）")
            if isinstance(changes, list) and [c for c in changes if str(c).strip()]:
                content = inject_changelog_sql(content, changes) if dtype == "sql" else inject_changelog_md(content, changes)
            old_version = int(meta.get("version") or 0)
            new_version = (old_version + 1 if payload.get("version") is None
                           else doc_version(payload["version"]))
            date = str(payload.get("date") or datetime.date.today().isoformat())
            if dtype == "sql":
                fname = str(payload.get("filename") or "").strip()
                if not fname:
                    slug = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", str(meta.get("topic", ""))).strip("-") or "migration"
                    fname = f"迁移-{date.replace('-', '')}-{slug}"
                if not fname.endswith(".sql"):
                    fname += ".sql"
                path = entry["path"].parent / fname
                if path.exists():
                    raise ApiError(409, "文件已存在: " + path.name)
                head = {"title": path.stem, "project": meta.get("project", ""), "topic": meta.get("topic", ""),
                        "type": "sql", "status": str(payload.get("status") or "pending"), "date": date}
                if meta.get("domain"):
                    head["domain"] = meta["domain"]
                head["related"] = [str(r) for r in (payload.get("related") or [entry["id"]])]
                path.write_text(render_sql_meta(head, content.lstrip("\n")), encoding="utf-8")
                new_id = path.relative_to(DOCS).as_posix().rsplit(".", 1)[0]
                return {"id": new_id, "url": doc_url(new_id),
                        "path": path.relative_to(DOCS).as_posix(), "related": head["related"],
                        "commit_message": f"feat: 新增迁移 {new_id}", "_suggest": True}
            base = re.sub(r"-v\d+$", "", entry["path"].stem)
            old_title = re.sub(r"[（(]\s*v\d+\s*[)）]\s*$", "", str(meta.get("title", "")))
            old_title = re.sub(r"[- ]v\d+\s*$", "", old_title).strip()
            title = str(payload.get("title") or (old_title + f"（v{new_version}）"))
            path = entry["path"].parent / f"{base}-v{new_version}.md"
            if path.exists():
                raise ApiError(409, "文件已存在: " + path.name)
            head = dict(meta)
            head.pop("superseded_by", None)
            head.pop("revision", None)
            head.pop("updated", None)
            head.update({"title": title, "version": new_version,
                         "status": str(payload.get("status") or "pending"), "date": date,
                         "supersedes": entry["id"]})
            if payload.get("related"):
                head["related"] = [str(r) for r in payload["related"]]
            text = render_md(head, "\n" + content.lstrip("\n"))
            path.write_text(text, encoding="utf-8")
            new_id = path.relative_to(DOCS).as_posix().rsplit(".", 1)[0]
            save_entry_fields(entry, {"superseded_by": new_id, "status": "archived"})
            out = {"id": new_id, "url": doc_url(new_id),
                   "path": path.relative_to(DOCS).as_posix(), "supersedes": entry["id"],
                   "commit_message": f"feat: 版本化 {new_id}", "_suggest": True}
            if dtype in ("api", "openapi"):
                out["format"] = lint_doc(dtype, text)
            return out

        return self.admin_write(mutate)

    def admin_status(self, payload):
        return self.admin_write(lambda entries: _mutate_status(entries, payload))

    def api_status(self, payload):
        """页面用的状态切换入口（session 门禁）。与 admin_status 共用同一 mutate。

        不触发全站构建：状态不再是构建输入，页面通过 /api/status-map 在运行时取最新值。
        构建只由内容变更（新建/版本化/正文修改）触发。
        """
        if not self.is_authed():
            return self.json_response(401, {"error": "未登录"})
        return self.admin_write(lambda entries: _mutate_status(entries, payload), rebuild=False)

    def api_status_map(self):
        """运行时状态映射（session 门禁）：{id: {status, lifecycle, type, project, domain, topic}}。

        静态 HTML 里的状态是构建期快照；页面加载后用它覆盖，因此状态翻转无需重建站点。
        """
        if not self.is_authed():
            return self.json_response(401, {"error": "未登录"})
        docs = {}
        for e in read_entries():
            m = e["meta"]
            lifecycle = ""
            if m.get("retired_at"):
                lifecycle = "retired"
            elif m.get("stale_at"):
                lifecycle = "stale"
            docs[e["id"]] = {
                "status": m.get("status", ""),
                "lifecycle": lifecycle,
                "type": m.get("type", ""),
                "project": m.get("project", ""),
                "domain": m.get("domain", ""),
                "topic": m.get("topic", ""),
            }
        return self.json_response(200, {"docs": docs, "ts": int(now_ts())})

    def api_status_options(self, qs):
        """合法状态集合。页面据此渲染按钮，避免前端硬编码与服务端漂移。"""
        if not self.is_authed():
            return self.json_response(401, {"error": "未登录"})
        dtype = (qs.get("type", ["other"])[0] or "other").strip()
        allowed = STATUS_SETS.get(dtype, STATUS_SETS["other"])
        return self.json_response(200, {"type": dtype, "options": allowed,
                                        "text": {k: STATUS_LABELS.get(k, k) for k in allowed}})

    def admin_meta(self, payload):
        def mutate(entries):
            ids = payload.get("ids")
            if ids is not None:
                if not isinstance(ids, list) or not [str(x).strip() for x in ids]:
                    raise ApiError(400, "ids 必须是非空数组")
                if payload.get("changes") is not None:
                    raise ApiError(400, "changes 不支持批量更新")
                targets = [str(x).strip() for x in ids if str(x).strip()]
            else:
                doc_id = str(payload.get("id", "")).strip()
                if not doc_id:
                    raise ApiError(400, "id 必填")
                targets = [doc_id]
            fields = {}
            for k in ("topic", "domain", "summary", "title", "type"):
                if payload.get(k) is not None:
                    v = str(payload[k]).strip()
                    if not v:
                        raise ApiError(400, f"{k} 不能为空")
                    if k == "topic":
                        v = resolve_topic(v)
                    if k == "type" and v not in DOC_TYPES:
                        raise ApiError(400, "type 必须是: " + "/".join(DOC_TYPES))
                    fields[k] = v
            if payload.get("related") is not None:
                related = payload["related"]
                if not isinstance(related, list):
                    raise ApiError(400, "related 必须是数组")
                bad = [r for r in related if not resolve_ref(entries, str(r))]
                if bad:
                    raise ApiError(400, "related 引用不存在: " + ", ".join(map(str, bad)))
                fields["related"] = [str(r) for r in related]
            changes = payload.get("changes")
            if changes is not None:
                if not isinstance(changes, list) or not [c for c in changes if str(c).strip()]:
                    raise ApiError(400, "changes 必须是非空数组")
            if not fields and changes is None:
                raise ApiError(400, "没有可更新的字段（topic/domain/summary/related/title/type/changes）")
            resolved = []
            for doc_id in targets:
                entry = find_entry(entries, doc_id)
                if not entry:
                    raise ApiError(404, "文档不存在: " + doc_id)
                if str(entry["meta"].get("retired_at") or "").strip():
                    raise ApiError(400, "已淘汰文档只读，请先 restore")
                if fields.get("type"):
                    st = str(entry["meta"].get("status") or "").strip()
                    if st and st not in STATUS_SETS[fields["type"]]:
                        raise ApiError(400, f"{doc_id} 当前状态 {st} 不适用于类型 {fields['type']}，请先切换状态")
                if changes is not None and entry["kind"] != "md":
                    raise ApiError(400, "changes 仅支持 md 文档")
                resolved.append(entry)
            # 全部目标先校验、再落盘：后项无效时前项保持原样。
            done = []
            for entry in resolved:
                if changes is not None:
                    cl = [str(c).strip() for c in changes if str(c).strip()]
                    meta, rest = parse_md(entry["text"])
                    meta.update(fields)
                    rest = inject_changelog_md(rest.lstrip("\n"), cl)
                    text = render_md(meta, "\n" + rest.lstrip("\n"))
                    entry["path"].write_text(text, encoding="utf-8")
                    entry["text"] = text
                    entry["meta"].update(fields)
                else:
                    save_entry_fields(entry, fields)
                _auto_clear_stale(entry)
                done.append(entry["id"])
            updated = dict(fields)
            if changes is not None:
                updated["changes"] = [str(c).strip() for c in changes if str(c).strip()]
            if len(done) == 1:
                return {"id": done[0], "updated": updated, "url": doc_url(done[0]),
                        "commit_message": f"chore: 更新元数据 {done[0]}"}
            return {"ids": done, "count": len(done), "updated": updated,
                    "commit_message": f"chore: 批量更新元数据 {len(done)} 篇"}

        return self.admin_write(mutate)

    def admin_patch(self, payload):
        def mutate(entries):
            doc_id = str(payload.get("id", "")).strip()
            reason = str(payload.get("reason", "")).strip()
            edits = payload.get("edits")
            if not doc_id:
                raise ApiError(400, "id 必填")
            if not reason:
                raise ApiError(400, "reason 必填（一句话说明补丁原因，会写入 git 记录）")
            if len(reason) > 200:
                raise ApiError(400, "reason 不能超过 200 字")
            bulk = bool(payload.get("bulk"))
            max_items, max_one, max_total = (40, 20000, 20000) if bulk else (5, 300, 800)
            if not isinstance(edits, list) or not edits:
                raise ApiError(400, "edits 必须是非空数组（{find, replace} 列表）")
            if len(edits) > max_items:
                raise ApiError(400, f"最多 {max_items} 条替换；超出补丁上限时：未实现版本请分批补丁，已实现版本再考虑升版")
            clean, total = [], 0
            for i, ed in enumerate(edits):
                if not isinstance(ed, dict):
                    raise ApiError(400, f"第 {i + 1} 条必须是 {{find, replace}} 对象")
                find = str(ed.get("find", ""))
                replace = str(ed.get("replace", ""))
                if not find:
                    raise ApiError(400, f"第 {i + 1} 条 find 不能为空")
                if len(find) > max_one or len(replace) > max_one:
                    raise ApiError(400, f"第 {i + 1} 条替换超过 {max_one} 字；超出补丁上限时：未实现版本请分批补丁，已实现版本再考虑升版")
                total += len(find) + len(replace)
                clean.append((find, replace))
            if total > max_total:
                raise ApiError(400, f"替换合计超过 {max_total} 字；超出补丁上限时：未实现版本请分批补丁，已实现版本再考虑升版")
            entry = find_entry(entries, doc_id)
            if not entry:
                raise ApiError(404, "文档不存在: " + doc_id)
            meta = entry["meta"]
            if str(meta.get("superseded_by") or "").strip():
                raise ApiError(400, "该文档已被新版替代（历史版本），请对当前版打补丁或出新版")
            status = str(meta.get("status") or "").strip()
            if status == "archived":
                raise ApiError(400, "归档文档不可修改，请出新版")
            if str(meta.get("retired_at") or "").strip():
                raise ApiError(400, "已淘汰文档只读，请先 restore")
            if entry["kind"] == "sql":
                if status != "pending":
                    raise ApiError(400, "仅未执行（pending）的 SQL 可打补丁；已执行脚本不可就地修改，请出新迁移")
                cur_meta, rest = parse_sql_meta(entry["text"])
                if cur_meta is None:
                    raise ApiError(400, "文档格式异常（缺少 -- @meta）")
            else:
                cur_meta, rest = parse_md(entry["text"])
                if cur_meta is None:
                    raise ApiError(400, "文档格式异常（缺少 frontmatter）")
            for i, (find, replace) in enumerate(clean):
                n = rest.count(find)
                if n != 1:
                    raise ApiError(400, f"第 {i + 1} 条 find 命中 {n} 次（必须恰好 1 次）：{find[:40]}")
                rest = rest.replace(find, replace, 1)
            revision = int(meta.get("revision") or 0) + 1
            updated = datetime.date.today().isoformat()
            meta["revision"] = revision
            meta["updated"] = updated
            text = render_sql_meta(meta, rest) if entry["kind"] == "sql" else render_md(meta, rest)
            entry["path"].write_text(text, encoding="utf-8")
            entry["text"] = text
            entry["meta"].update({"revision": revision, "updated": updated})
            _auto_clear_stale(entry)
            return {"id": entry["id"], "patches": len(clean), "reason": reason,
                    "revision": revision, "updated": updated, "url": doc_url(entry["id"]),
                    "commit_message": f"chore: 补丁 {entry['id']} — {reason}（不升版）"}

        return self.admin_write(mutate)

    def admin_update(self, payload):
        def mutate(entries):
            doc_id = str(payload.get("id", "")).strip()
            content = str(payload.get("content", ""))
            reason = str(payload.get("reason", "")).strip()
            if not doc_id:
                raise ApiError(400, "id 必填")
            if not content.strip():
                raise ApiError(400, "content 必填")
            if not reason:
                raise ApiError(400, "reason 必填（一句话说明本次更新，会写入 git 记录）")
            if len(reason) > 200:
                raise ApiError(400, "reason 不能超过 200 字")
            entry = find_entry(entries, doc_id)
            if not entry:
                raise ApiError(404, "文档不存在: " + doc_id)
            meta = entry["meta"]
            status = str(meta.get("status") or "").strip()
            if str(meta.get("superseded_by") or "").strip():
                raise ApiError(400, "该文档已被新版替代（历史版本），不可原地更新")
            if status == "archived":
                raise ApiError(400, "归档文档不可修改，请出新版")
            if status not in ("pending", "draft"):
                raise ApiError(400, f"仅未实现/未定稿（pending/draft）的文档可原地完整更新；当前状态「{status or '未设置'}」，小改动请用 wenshu_patch，已实现且改动较大请升版")
            if str(meta.get("retired_at") or "").strip():
                raise ApiError(400, "已淘汰文档只读，请先 restore")
            exp = payload.get("expected_revision")
            cur_rev = int(meta.get("revision") or 0)
            if exp is not None and int(exp) != cur_rev:
                raise ApiError(409, f"revision 不匹配（当前 {cur_rev}，传入 {int(exp)}）：文档可能已被更新，请重新读取后再提交")
            changes = payload.get("changes")
            if changes is not None:
                if not isinstance(changes, list) or not [c for c in changes if str(c).strip()]:
                    raise ApiError(400, "changes 必须是非空数组")
                changes = [str(c).strip() for c in changes if str(c).strip()]
            revision = cur_rev + 1
            updated = datetime.date.today().isoformat()
            meta["revision"] = revision
            meta["updated"] = updated
            body = content.lstrip("\n")
            if entry["kind"] == "sql":
                if changes is not None:
                    body = inject_changelog_sql(body, changes)
                text = render_sql_meta(meta, body)
            else:
                if changes is not None:
                    body = inject_changelog_md(body, changes)
                text = render_md(meta, "\n" + body.lstrip("\n"))
            entry["path"].write_text(text, encoding="utf-8")
            entry["text"] = text
            entry["meta"].update({"revision": revision, "updated": updated})
            _auto_clear_stale(entry)
            return {"id": entry["id"], "mode": "updated", "revision": revision, "updated": updated,
                    "url": doc_url(entry["id"]), "status": status,
                    "commit_message": f"chore: 原地更新 {entry['id']} — {reason}（不升版）"}

        return self.admin_write(mutate)

    def admin_delete(self, payload):
        def mutate(entries):
            doc_id = str(payload.get("id", "")).strip()
            if not doc_id:
                raise ApiError(400, "id 必填")
            entry = find_entry(entries, doc_id)
            if not entry:
                raise ApiError(404, "文档不存在: " + doc_id)
            meta = entry["meta"]
            if str(meta.get("superseded_by") or "").strip() and not payload.get("force"):
                raise ApiError(400, "该文档是已被新版替代的历史版本；确认要删除请传 force=true")
            # 使指向该文档的单篇分享立即失效（模块分享按作用域动态跟随，不整体作废）
            target = doc_path_key(doc_url(entry["id"]))
            dead = [k for k, v in shares.items()
                    if not module_scope(v) and doc_path_key(v.get("path", "")) == target]
            for k in dead:
                del shares[k]
            if dead:
                save_shares()
            rel = entry["path"].relative_to(DOCS).as_posix()
            entry["path"].unlink()
            # 清引用
            for other in entries:
                if other is entry:
                    continue
                m = other["meta"]
                changed = None
                if isinstance(m.get("related"), list) and entry["id"] in m["related"]:
                    m["related"] = [x for x in m["related"] if x != entry["id"]]
                    changed = {"related": m["related"]}
                if changed is None and m.get("supersedes") == entry["id"]:
                    changed = {"supersedes": ""}
                if changed is None and m.get("superseded_by") == entry["id"]:
                    changed = {"superseded_by": ""}
                if changed is not None:
                    save_entry_fields(other, changed)
            # 清 file_keys.json 失效条目
            keys_path = BASE / "scripts" / "file_keys.json"
            if keys_path.exists():
                try:
                    keys = json.loads(keys_path.read_text(encoding="utf-8"))
                    if rel in keys:
                        keys.pop(rel, None)
                        keys_path.write_text(json.dumps(keys, ensure_ascii=False, indent=2), encoding="utf-8")
                except Exception:
                    pass
            # 删空目录
            d = entry["path"].parent
            while d != DOCS and d.exists():
                try:
                    if not any(d.iterdir()):
                        d.rmdir()
                        d = d.parent
                    else:
                        break
                except OSError:
                    break
            return {"id": entry["id"], "deleted": rel, "url": "/",
                    "commit_message": f"chore: 删除文档 {entry['id']}"}

        return self.admin_write(mutate)

    def admin_review(self, qs):
        entries = read_entries()
        overrides = None
        ov = qs.get("overrides", [""])[0] if qs.get("overrides") else ""
        if ov:
            try:
                overrides = json.loads(ov)
            except Exception:
                return self.json_response(400, {"error": "overrides 必须是 JSON 对象"})
        cands = review_entries(entries, overrides)
        return self.json_response(200, {
            "generated_at": datetime.date.today().isoformat(),
            "thresholds": load_retention(),
            "count": len(cands),
            "candidates": cands,
            "recent_deletions": recent_deletions(),
        })

    def admin_retire(self, payload):
        def mutate(entries):
            doc_id = str(payload.get("id", "")).strip()
            action = str(payload.get("action", "")).strip()
            force = bool(payload.get("force"))
            reason = str(payload.get("reason", "")).strip()
            if not doc_id:
                raise ApiError(400, "id 必填")
            if action not in ("stale", "retired", "restore"):
                raise ApiError(400, "action 必须是 stale / retired / restore")
            entry = find_entry(entries, doc_id)
            if not entry:
                raise ApiError(404, "文档不存在: " + doc_id)
            meta = entry["meta"]
            status = str(meta.get("status") or "").strip()
            if status == "archived":
                raise ApiError(400, "归档文档不可修改，请出新版")
            today = datetime.date.today().isoformat()
            if action == "restore":
                if not meta.get("stale_at") and not meta.get("retired_at"):
                    return {"id": entry["id"], "action": "restore", "message": "无需恢复（无淘汰标记）", "unchanged": True,
                            "url": doc_url(entry["id"]), "commit_message": "chore: noop retire"}
                remove_entry_fields(entry, ["stale_at", "retired_at"])
                return {"id": entry["id"], "action": "restore", "message": "已恢复（清除淘汰标记）",
                        "url": doc_url(entry["id"]), "commit_message": f"chore: 淘汰 {entry['id']} — restore"}
            if action == "stale":
                if meta.get("stale_at"):
                    return {"id": entry["id"], "action": "stale", "message": "已标记过期", "unchanged": True,
                            "stale_at": meta["stale_at"], "url": doc_url(entry["id"]),
                            "commit_message": "chore: noop retire"}
                if not force:
                    cands = review_entries(entries)
                    if not any(c["id"] == entry["id"] for c in cands):
                        raise ApiError(400, "该文档不在候选清单中（需 force=true + reason 才能标记）")
                if not reason:
                    raise ApiError(400, "force 标记需要 reason")
                save_entry_fields(entry, {"stale_at": today})
                return {"id": entry["id"], "action": "stale", "stale_at": today,
                        "message": f"已标记过期，{load_retention()['GRACE_STALE_RETIRED']} 天后可淘汰",
                        "url": doc_url(entry["id"]), "commit_message": f"chore: 淘汰 {entry['id']} — stale（{reason}）"}
            # action == "retired"
            if meta.get("retired_at"):
                return {"id": entry["id"], "action": "retired", "message": "已淘汰", "unchanged": True,
                        "retired_at": meta["retired_at"], "url": doc_url(entry["id"]),
                        "commit_message": "chore: noop retire"}
            stale_at = meta.get("stale_at")
            if not stale_at:
                raise ApiError(400, "需先标记过期（stale）才能淘汰")
            th = load_retention()
            try:
                d0 = datetime.date.fromisoformat(str(stale_at)[:10])
                if (datetime.date.today() - d0).days < th["GRACE_STALE_RETIRED"] and not force:
                    raise ApiError(400, f"冷静期未满（需 {th['GRACE_STALE_RETIRED']} 天，或 force=true + reason）")
            except ValueError:
                pass
            if not reason:
                raise ApiError(400, "force 淘汰需要 reason")
            save_entry_fields(entry, {"retired_at": today})
            return {"id": entry["id"], "action": "retired", "retired_at": today,
                    "message": f"已淘汰隐藏，{th['GRACE_RETIRED_DELETE']} 天后可删除",
                    "url": doc_url(entry["id"]), "commit_message": f"chore: 淘汰 {entry['id']} — retired（{reason}）"}

        return self.admin_write(mutate)

    # ---------- GET ----------
    def do_GET(self):
        purge_expired()
        parsed = urllib.parse.urlparse(self.path)
        path = urllib.parse.unquote(parsed.path)
        qs = urllib.parse.parse_qs(parsed.query)
        if self.route_dynamic(path, qs):
            return
        # 授权与静态读取使用同一套解码、路径归一化和平台路径段过滤。
        if not self.static_gate(qs):
            return
        return super().do_GET()

    def route_dynamic(self, path, qs):
        """GET 与 HEAD 共用的动态路由表；返回 True 表示已由本方法应答。

        HEAD 必须走同一张表：否则动态接口会掉进静态门禁，未登录被重定向到
        登录页、已登录则因找不到同名文件变成 404，与 GET 的状态码分叉。
        """
        if path == "/login":
            self.login_page()
        elif path == "/logout":
            self.revoke_session()
            self.queue_cookie("ws_sid", "", 0)
            self.queue_cookie("ws_share", "", 0)
            self.redirect("/login")
        elif path.startswith("/s/"):
            self.consume_share(path[3:])
        elif path == "/api/share/ctx":
            self.api_share_ctx(qs)
        elif path == "/api/share/search":
            self.api_share_search(qs)
        elif path == "/api/shares":
            if not self.is_authed():
                self.json_response(401, {"error": "未登录"})
            else:
                self.api_shares_list()
        elif path == "/api/module-docs":
            if not self.is_authed():
                self.json_response(401, {"error": "未登录"})
            else:
                self.api_module_docs(qs)
        elif path.startswith("/api/admin/"):
            if not self.api_auth():
                self.json_response(401, {"error": "API Key 无效"})
            elif path == "/api/admin/pending":
                self.admin_pending()
            elif path == "/api/admin/context":
                self.admin_context(qs)
            elif path == "/api/admin/semantic":
                self.admin_semantic(qs)
            elif path == "/api/admin/similar":
                self.admin_similar(qs)
            elif path == "/api/admin/doc":
                self.admin_doc(qs)
            elif path == "/api/admin/review":
                self.admin_review(qs)
            elif path == "/api/admin/lint":
                self.admin_lint(qs)
            else:
                self.json_response(404, {"error": "unknown admin endpoint"})
        elif path == "/api/status-options":
            self.api_status_options(qs)
        elif path == "/api/status-map":
            self.api_status_map()
        elif path == "/api/review":
            if not self.is_authed():
                self.json_response(401, {"error": "未登录"})
            else:
                self.admin_review(qs)
        else:
            return False
        return True

    def static_gate(self, qs, head=False):
        """GET 与 HEAD 共用的一道静态授权门禁。

        返回 True 表示请求已获准交给静态文件处理器；False 表示本方法已自行应答。
        HEAD 复用同一套判定与同一批页面，只是不写正文，避免两条路径的判断分叉。
        """
        path, in_scope = self.static_scope()
        if not in_scope:
            # 词法在站点内、真实路径却跑出站点根（目录联接/符号链接）：不服务。
            self.send_error(404)
            return False
        if self.is_authed() or path in PUBLIC_FILES or any(path.startswith(p) for p in PUBLIC_PREFIXES):
            return True
        grants = self.share_grants()
        if grants:
            reasons = [self.grant_denial(g, path) for g in grants]
            if any(r is None for r in reasons):
                # 访客模式以 ?share=1 为标志，但站内链接（模块清单、相关文档、搜索结果跳转）
                # 常常不带这个参数；一旦丢失，访客会掉出分享模式、看到完整站点（全站导航与项目树）。
                # 由服务端补齐：仅对访客（未登录）、仅对分享覆盖的页面、且确实缺失时才重定向。
                if self.share_page_like(path) and qs.get("share", [""])[0] != "1":
                    # 顺带清掉畸形/重复的 share 参数（曾出现 ?share=1?share=1 这类拼接）
                    sp = urllib.parse.urlsplit(self.path)
                    pairs = [(k, v) for k, v in
                             urllib.parse.parse_qsl(sp.query, keep_blank_values=True)
                             if k != "share"]
                    pairs.append(("share", "1"))
                    self.redirect(sp.path + "?" + urllib.parse.urlencode(pairs))
                    return False
                return True
            # 站点外壳页（根目录、主题、看板等）不属于任何分享，但站点主人日常要访问：
            # 回退到登录跳转而不是「无权页」，否则打开站点根会像坏掉一样。
            # 注意：无法区分「纯访客」与「曾登录但 session 过期的站点主人」，两者都带 ws_share
            # cookie，所以这里一律跳登录；访客点不到越界入口的问题由前端消除入口来解决。
            if not (path.startswith("/docs/") or path.startswith("/files/")):
                self.redirect("/login?next=" + urllib.parse.quote(self.path))
                return False
            denied_item = next((g for g in grants if g is not None), grants[0])
            self.share_denied_page(reasons[0], denied_item, head=head)
            return False
        # 曾经持有分享但现已全部失效（过期/撤销）→ 给失效说明页，而不是让人误以为需要密码
        for token in self.share_tokens():
            if token in shares:
                self.share_invalid_page(token, head=head)
                return False
        # 从未拿到凭证的访客深链（?share=1 只是访客视图标志，不是凭证）→ 说明页而非登录页
        if qs.get("share", [""])[0] == "1":
            self.share_no_token_page(head=head)
            return False
        self.redirect("/login?next=" + urllib.parse.quote(self.path))
        return False

    def static_scope(self):
        """把请求映射成站点内路径；真实路径越出站点根时 in_scope 为 False。"""
        translated_path = self.translate_path(self.path)
        root = pathlib.Path(self.directory).resolve()
        if not pathlib.Path(os.path.realpath(translated_path)).is_relative_to(root):
            return None, False
        relative_path = pathlib.Path(translated_path).relative_to(self.directory).as_posix()
        path = "/" if relative_path == "." else "/" + relative_path
        if translated_path.endswith("/") and not path.endswith("/"):
            path += "/"
        return path, True

    def do_HEAD(self):
        """HEAD 是 GET 的投影：同一张路由表、同一道门禁、同一套状态码，只是不写正文。"""
        purge_expired()
        parsed = urllib.parse.urlparse(self.path)
        path = urllib.parse.unquote(parsed.path)
        qs = urllib.parse.parse_qs(parsed.query)
        if self.route_dynamic(path, qs):
            return
        if not self.static_gate(qs, head=True):
            return
        return super().do_HEAD()

    def consume_share(self, token):
        item = shares.get(token)
        if not share_valid(item):
            return self.share_invalid_page(token)
        remain = int(item["expires"] - now_ts())
        self.remember_share_token(token, max(remain, 60))
        scope = module_scope(item)
        if scope:
            # 落地页不带 token：凭证只在入口出现一次，之后靠 cookie 判定
            return self.redirect(scope_landing(scope))
        target = item["path"]
        if "?" not in target:
            target += "?share=1"
        return self.redirect(target)

    # ---------- POST ----------
    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        try:
            body = self.request_body()
        except ApiError as exc:
            # 请求体没读完就应答，连接不能复用，否则后续请求会错位。
            self.close_connection = True
            return self.json_response(exc.code, {"error": exc.message})
        if parsed.path == "/login":
            form = urllib.parse.parse_qs(body.decode("utf-8", "replace"))
            password = form.get("password", [""])[0]
            nxt = safe_next(form.get("next", ["/"])[0])
            key = self.login_throttle_key()
            blocked, retry_after = login_throttle_state(key)
            if blocked:
                return self.login_page(error="尝试次数过多，请稍后再试",
                                       code=429, retry_after=retry_after)
            if PASSWORD and password == PASSWORD:
                clear_login_failures(key)
                sid = secrets.token_urlsafe(24)
                with lock:
                    sessions[sid] = now_ts() + SESSION_TTL
                    save_sessions()
                self.queue_cookie("ws_sid", sid, SESSION_TTL)
                return self.redirect(nxt)
            note_login_failure(key)
            return self.login_page(error="密码不正确，请重试")
        if parsed.path == "/api/status":
            try:
                payload = json.loads(body.decode("utf-8"))
            except Exception:
                return self.json_response(400, {"error": "请求格式错误"})
            return self.api_status(payload)
        if parsed.path == "/api/retire":
            if not self.is_authed():
                return self.json_response(401, {"error": "未登录"})
            try:
                payload = json.loads(body.decode("utf-8"))
            except Exception:
                return self.json_response(400, {"error": "请求格式错误"})
            return self.admin_retire(payload)
        if parsed.path == "/api/review-delete":
            if not self.is_authed():
                return self.json_response(401, {"error": "未登录"})
            try:
                payload = json.loads(body.decode("utf-8"))
            except Exception:
                return self.json_response(400, {"error": "请求格式错误"})
            return self.admin_delete(payload)
        if parsed.path == "/api/share":
            if not self.is_authed():
                return self.json_response(401, {"error": "未登录"})
            try:
                payload = json.loads(body.decode("utf-8"))
            except Exception:
                return self.json_response(400, {"error": "请求格式错误"})
            try:
                exp_ts = datetime.datetime.fromisoformat(str(payload.get("expires", ""))).timestamp()
            except Exception:
                return self.json_response(400, {"error": "到期时间格式错误"})
            if exp_ts <= now_ts():
                return self.json_response(400, {"error": "到期时间必须晚于现在"})
            scope_kind = str(payload.get("scope") or "doc")
            token = secrets.token_urlsafe(16)
            host = self.headers.get("Host", f"127.0.0.1:{PORT}")
            # 注意：快照解析放在加锁之外（snapshot 内部会取 lock）
            snap = snapshot()
            if scope_kind == "module":
                topic = str(payload.get("topic", "")).strip()
                project = str(payload.get("project", "")).strip()
                dtype = str(payload.get("type", "")).strip()
                # Q10 白名单：topic 与 project 互斥；type 必须与 project 同时出现
                if topic and project:
                    return self.json_response(400, {"error": "topic 与 project 不能同时指定"})
                if dtype and not project:
                    return self.json_response(400, {"error": "指定 type 时必须同时指定 project"})
                if topic:
                    projects = payload.get("projects")
                    if isinstance(projects, str):
                        projects = [projects]
                    projects = sorted({str(p).strip() for p in (projects or []) if str(p).strip()})
                    covered = [e for e in snap["modules"].get(topic, [])
                               if not projects or str(e["meta"].get("project") or "").strip() in projects]
                    if not covered:
                        return self.json_response(400, {"error": f"主题「{topic}」下没有可分享的当前版文档"})
                    record = {"scope": "module", "topic": topic, "projects": projects,
                              "expires": exp_ts, "created": now_ts(), "files": []}
                elif project:
                    if dtype and dtype not in STATUS_SETS:
                        return self.json_response(400, {"error": f"未知类型: {dtype}"})
                    covered = snap["by_project"].get(project, [])
                    if dtype:
                        covered = [e for e in covered
                                   if str(e["meta"].get("type") or "other").strip() == dtype]
                    if not covered:
                        what = f"项目「{project}」"
                        if dtype:
                            what += f" 的 {dtype} 类型"
                        return self.json_response(400, {"error": f"{what}下没有可分享的当前版文档"})
                    record = {"scope": "module", "topic": "", "projects": [],
                              "project": project, "type": dtype,
                              "expires": exp_ts, "created": now_ts(), "files": []}
                else:
                    return self.json_response(400, {"error": "模块分享需要 topic 或 project"})
            else:
                target = payload.get("path", "")
                if not isinstance(target, str) or not target.startswith("/docs/"):
                    return self.json_response(400, {"error": "单篇分享只能分享文档页"})
                target = urllib.parse.quote(urllib.parse.unquote(target), safe="/")
                if not snap["by_url"].get(doc_path_key(target)):
                    return self.json_response(400, {"error": "文档不存在或未构建"})
                record = {"scope": "doc", "path": target, "expires": exp_ts,
                          "created": now_ts(), "files": extract_doc_files(target)}
            with lock:
                shares[token] = record
                save_shares()
            return self.json_response(200, {
                "url": f"http://{host}/s/{token}", "expires": payload.get("expires"),
                "scope": record["scope"], "token": token,
                "topic": record.get("topic", ""),
                "project": record.get("project", ""),
                "type": record.get("type", ""),
                "doc_count": len(covered) if scope_kind == "module" else 1,
            })
        if parsed.path == "/api/shares/revoke":
            if not self.is_authed():
                return self.json_response(401, {"error": "未登录"})
            try:
                payload = json.loads(body.decode("utf-8")) if body else {}
            except Exception:
                return self.json_response(400, {"error": "JSON 格式错误"})
            return self.api_share_revoke(payload)
        if parsed.path.startswith("/api/admin/"):
            if not self.api_auth():
                return self.json_response(401, {"error": "API Key 无效"})
            try:
                payload = json.loads(body.decode("utf-8")) if body else {}
            except Exception:
                return self.json_response(400, {"error": "JSON 格式错误"})
            if parsed.path == "/api/admin/create":
                return self.admin_create(payload)
            if parsed.path == "/api/admin/version":
                return self.admin_version(payload)
            if parsed.path == "/api/admin/status":
                return self.admin_status(payload)
            if parsed.path == "/api/admin/meta":
                return self.admin_meta(payload)
            if parsed.path == "/api/admin/patch":
                return self.admin_patch(payload)
            if parsed.path == "/api/admin/update":
                return self.admin_update(payload)
            if parsed.path == "/api/admin/retire":
                return self.admin_retire(payload)
            if parsed.path == "/api/admin/delete":
                return self.admin_delete(payload)
            return self.json_response(404, {"error": "unknown admin endpoint"})
        return self.json_response(404, {"error": "not found"})


def main():
    load_shares()
    load_sessions()
    with http.server.ThreadingHTTPServer(("0.0.0.0", PORT), Handler) as httpd:
        print(f"文枢服务已启动: http://0.0.0.0:{PORT}  (密码在 server_config.json)")
        httpd.serve_forever()


if __name__ == "__main__":
    main()
