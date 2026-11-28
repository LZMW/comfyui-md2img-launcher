#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
md2img_launcher.py —— 提示词文件（.md/.txt）→ Qwen-Image 2.1 出图 · 小白启动器

设计目标：双击 bat 就能用，不需要懂 ComfyUI。
  1. 指定一个文件夹 → 自动检索里面的 .md / .markdown / .txt 提示词文件
  2. 选一个文件（或全部）→ 文件内容当作提示词
  3. 选分辨率 → 可挂参考图（路径输入）→ 抽几张
  4. 后端没开就自动拉起，出完图问是否关掉释放资源

关键实现约定（都是本机踩过坑之后定下来的，改之前先看这里）：
  * 参考图输入是 Autogrow，API 键名必须写成扁平路径 "images.image_1"，
    写成嵌套 dict 会「提交成功但参考图静默失效」。
  * 有参考图时仍然用 EmptySD3LatentImage 按用户选的宽高出图（Qwen 是 16 通道 latent，
    不要用 4 通道的 EmptyLatentImage）；不跟随参考图尺寸，否则分辨率选项失效。
  * cfg 固定 1.0，此时负面提示无效。
  * POST /prompt 必须用 http.client —— 本机实测 urllib 对这个 POST 会挂死。
  * Turing 卡：UNET/TE 必须 int8_convrot（bf16 的 TE 17.5GB 会爆显存，fp8 出马赛克）。

命令行用法（bat 会替你调，也可以手动跑）：
  python md2img_launcher.py                          # 全交互
  python md2img_launcher.py --list "D:\提示词"        # 只列文件
  python md2img_launcher.py -y --dir "D:\提示词" --file 001.md --width 1536 --height 2048
  python md2img_launcher.py -y --dir ... --all --ref "D:\a.jpg" --ref "D:\b.png" --batch 2
  python md2img_launcher.py --dry-run --dir ... --file 001.md   # 只打印工作流
"""

import argparse
import ctypes
import http.client
import json
import os
import random
import re
import shutil
import socket
import subprocess
import sys
import time
import uuid

# ─────────────────────────────── 环境常量
# 三个根路径支持环境变量覆盖（换机器/换部署位置时用），默认值就是本机路径。
HOST = "127.0.0.1"
PORT = 8188
SHARED_ROOT = os.environ.get("MD2IMG_SHARED_ROOT", r"L:\Comfy-Desktop\ComfyUI-Shared")
INPUT_DIR = os.path.join(SHARED_ROOT, "input")
OUTPUT_DIR = os.path.join(SHARED_ROOT, "output")
LOG_DIR = os.path.join(SHARED_ROOT, "logs")
BACKEND_LOG = os.path.join(LOG_DIR, "launcher_backend.log")

# 资源预检阈值：ComfyUI + Qwen2.1 光是装进内存就要 ~20GB RAM + ~7GB 显存，出图时更高。
PRE_MIN_FREE_RAM_GB = 30.0
PRE_MIN_FREE_VRAM_MIB = 12_000
# 本机常驻的本地推理引擎端口（探到就是「有人在抢内存和显存」的提示，判定本身只看数字）。
INFERENCE_PORTS = ((8080, "Strata 推理引擎"), (17871, "llama-server"))

COMFY_ROOT = os.environ.get("MD2IMG_COMFY_ROOT",
                            r"L:\Comfy-Desktop\ComfyUI-Installs\ComfyUI\ComfyUI")
COMFY_PY = os.environ.get("MD2IMG_PYTHON") or os.path.join(
    COMFY_ROOT, ".venv", "Scripts", "python.exe")

UNET_NAME = "qwen_image_2.1_int8_convrot.safetensors"
TE_NAME = "qwen3vl_8b_int8_convrot.safetensors"
VAE_NAME = "qwen_image_2.1_vae_bf16.safetensors"
UNCENSORED_LORA = "qwen-image-2.1-uncensored-lora.safetensors"

PROMPT_EXTS = (".md", ".markdown", ".txt")   # 认这些后缀；只想要 md 就把后两个删掉
STEPS = 25
CFG = 1.0
SAMPLER = "euler"
SCHEDULER = "simple"
REF_RES = 1024          # 参考图缩放面积（TextEncodeQwenImage21.resolution）
MAX_CHARS = 4000        # 提示词过长截断阈值

# 速度模型（2026-11-27 本机复测，单实例、无人抢卡）：
#   1024×1024 / 25 步 = 67~70 秒；1536×2048 = 428 秒。
# 耗时随像素量超线性（注意力是二次的），指数 1.7 是这两点的拟合值。
BASE_SEC_1MP = 68.0
SIZE_EXPONENT = 1.7
LOAD_OVERHEAD = 20      # 冷启动后第一张的额外开销
REF_OVERHEAD = 32       # 每张参考图的视觉编码开销（768² + 2 张实测多 ~90s）

RES_PRESETS = [
    (1024, 1024, "方图 · 抽卡首选"),
    (1536, 896, "横版 16:9"),
    (896, 1536, "竖版 9:16"),
    (1536, 2048, "竖版高清 · 手部最稳"),
    (2048, 1536, "横版高清"),
    (2048, 2048, "超方图 · 很慢"),
]


# ─────────────────────────────── 终端小工具
def setup_console():
    """把标准流切成 UTF-8 并设置窗口标题，避免中文乱码。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    try:
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.kernel32.SetConsoleTitleW("ComfyUI 提示词出图启动器")
        except Exception:
            pass


def hr(char="─", width=64):
    print(char * width)


# ─────────────────────────────── 机器可读输出（给 DSH 插件等外部调用方）
# --json-events 时：stdout 只走 JSON Lines 事件，人看的输出整体改到 stderr。
_EVENTS_OUT = {"stream": None}


def emit(event, **data):
    """输出一行 JSON 事件；没开 --json-events 时是空操作。"""
    if _EVENTS_OUT["stream"] is None:
        return
    payload = {"event": event}
    payload.update(data)
    print(json.dumps(payload, ensure_ascii=False), file=_EVENTS_OUT["stream"], flush=True)


def enable_json_events():
    """把 stdout 让给事件流，人类可读输出改走 stderr。"""
    _EVENTS_OUT["stream"] = sys.stdout
    sys.stdout = sys.stderr


def title(text):
    print()
    hr("═")
    print("  " + text)
    hr("═")


def step(n, total, text):
    print()
    print("[%d/%d] %s" % (n, total, text))
    hr()


def info(text):
    print("  " + text)


def ok(text):
    print("  [完成] " + text)


def warn(text):
    print("  [!] " + text)


def err(text):
    print("  [错误] " + text)


_EOF = {"seen": False}

# 管道/网页复制常带不可见字符（BOM、零宽空格、不换行空格），一律先清掉
_INVISIBLE_DROP = dict.fromkeys(map(ord, "\ufeff\u200b\u200c\u200d\u200e\u200f"), None)
_INVISIBLE_SPACE = {ord("\u00a0"): " ", ord("\u3000"): " "}


def clean_input(text):
    if text is None:
        return ""
    return text.translate(_INVISIBLE_DROP).translate(_INVISIBLE_SPACE).strip()


def eof():
    """标准输入是不是已经读到头了。循环里必须查它，否则会死循环刷提示。"""
    return _EOF["seen"]


def ask(prompt, default=""):
    """读一行；空行用默认值。stdin 读到头时记下 EOF 标记，交给调用方决定退出。"""
    try:
        raw = input(prompt)
    except EOFError:
        _EOF["seen"] = True
        print()
        return default
    raw = clean_input(raw)
    return raw if raw else default


def ask_yes(prompt, default=False):
    hint = "[Y/n]" if default else "[y/N]"
    raw = ask("%s %s " % (prompt, hint)).lower()
    if not raw:
        return default
    return raw in ("y", "yes", "是", "好", "1")


def die(text, code=1):
    print()
    err(text)
    print()
    raise SystemExit(code)


class Cancel(Exception):
    """用户主动取消（不是错误）—— 主菜单里接住它并回到菜单。"""


def cancel(text="已取消，没有提交任何任务。"):
    print()
    info(text)
    raise Cancel(text)


# ─────────────────────────────── 提示词扫描与清洗
def scan_prompts(folder):
    """递归检索文件夹里的提示词文件，返回 [{path, rel, size, head, meta, badge}]。"""
    found = []
    for root, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for name in sorted(files):
            if os.path.splitext(name)[1].lower() not in PROMPT_EXTS:
                continue
            path = os.path.join(root, name)
            rel = os.path.relpath(path, folder)
            try:
                size = os.path.getsize(path)
            except OSError:
                size = 0
            try:
                text, raw_body, meta, _ = read_prompt_parts(path)
            except OSError:
                text, raw_body, meta = "", "", {}
            head = (text.split("\n", 1)[0] if text else "").strip()[:38]
            found.append({"path": path, "rel": rel, "size": size, "head": head,
                          "meta": meta, "badge": meta_badge(meta),
                          "text": text, "raw": raw_body})
    found.sort(key=lambda x: x["rel"].lower())
    return found


def peek_title(path):
    """取第一条能当标题用的行，给列表显示。"""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for _ in range(12):
                line = fh.readline()
                if not line:
                    break
                s = clean_markdown(line).strip()
                if s:
                    return s[:38]
    except OSError:
        pass
    return ""


def clean_markdown(text, drop_first_h1=False):
    """把 markdown 语法去掉，只留可读文字（直接喂给模型更好用）。

    drop_first_h1=True 时丢掉开头的 H1 行 —— 文档标题是给人看的标签，
    不是提示词内容（正文里的 H2/H3 小节标题保留，它们通常有意义）。
    """
    text = re.sub(r"\A\s*---\s*\n.*?\n---\s*\n", "", text, flags=re.S)   # frontmatter
    if drop_first_h1:
        text = re.sub(r"\A\s*#[^#\n][^\n]*\n?", "", text)
    text = re.sub(r"```.*?```", "", text, flags=re.S)                     # 代码块
    text = re.sub(r"~~~.*?~~~", "", text, flags=re.S)
    text = re.sub(r"`([^`\n]*)`", r"\1", text)                            # 行内代码
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)                      # 图片
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)                  # 链接
    text = re.sub(r"^\s{0,3}#{1,6}\s*", "", text, flags=re.M)             # 标题
    text = re.sub(r"^\s{0,3}[-*+]\s+", "", text, flags=re.M)              # 列表
    text = re.sub(r"^\s{0,3}\d+[.)]\s+", "", text, flags=re.M)            # 有序列表
    text = re.sub(r"^\s{0,3}>\s?", "", text, flags=re.M)                  # 引用
    text = re.sub(r"^\s*\|?[\s:|-]{6,}\|?\s*$", "", text, flags=re.M)     # 表格分隔行
    text = text.replace("|", " ")                                         # 表格竖线
    text = re.sub(r"\*\*|__|~~|\*", "", text)                             # 强调
    text = re.sub(r"^\s*[-=*_]{3,}\s*$", "", text, flags=re.M)            # 分割线
    text = re.sub(r"<[^>\n]{1,40}>", "", text)                            # html 标签
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{2,}", "\n", text)
    return text.strip()


def load_prompt(path, clean=True):
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        raw = fh.read()
    text = clean_markdown(raw, drop_first_h1=True) if clean else raw.strip()
    return text, len(raw), len(text)


# ─────────────────────────────── YAML 头部（md 自带设定）
MODE_T2I = "t2i"
MODE_EDIT = "edit"

# 字段别名：中文英文都认，键名不区分大小写
META_ALIASES = {
    "mode":       ("模式", "mode", "类型", "生成方式", "方式"),
    "size":       ("尺寸", "size"),
    "width":      ("宽", "width"),
    "height":     ("高", "height"),
    "refs":       ("参考图", "refs", "reference", "references", "images", "参考图片"),
    "batch":      ("批量", "batch", "张数", "抽几张"),
    "seed":       ("种子", "seed"),
    "uncensored": ("去审查", "uncensored", "去审查lora"),
    "prefix":     ("前缀", "prefix", "文件名", "输出前缀"),
    "steps":      ("步数", "steps"),
    "ref_res":    ("参考图分辨率", "ref_res", "resolution"),
    "negative":   ("负面", "negative", "反向", "负面提示词"),
}
META_LOOKUP = {alias.lower(): field for field, aliases in META_ALIASES.items() for alias in aliases}


def strip_comment(text):
    """去掉行尾 # 注释，但不动引号内和路径里的 #。"""
    out, quote = [], None
    for i, ch in enumerate(text):
        if quote:
            if ch == quote:
                quote = None
            out.append(ch)
        elif ch in "\"'":
            quote = ch
            out.append(ch)
        elif ch == "#" and (i == 0 or text[i - 1] in " \t"):
            break
        else:
            out.append(ch)
    return "".join(out)


def parse_scalar(text):
    text = (text or "").strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    low = text.lower()
    if low in ("true", "yes", "on", "是", "开", "要", "用"):
        return True
    if low in ("false", "no", "off", "否", "关", "不", "不要", "不用"):
        return False
    if low in ("null", "none", "~", ""):
        return None
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    if re.fullmatch(r"-?\d*\.\d+", text):
        return float(text)
    return text


def parse_frontmatter(raw):
    """解析文件开头的 --- YAML 头部，返回 (字典, 正文)。

    只支持这里用得到的语法：key: value、key: 后跟 - 列表、[a, b] 行内列表、# 注释。
    """
    text = raw.lstrip("\ufeff")
    m = re.match(r"\A\s*---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", text, re.S)
    if not m:
        return {}, text
    block, body = m.group(1), text[m.end():]
    data, key = {}, None
    for line in block.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        item = re.match(r"^\s*-\s*(.+)$", line)
        if item and key:
            if not isinstance(data.get(key), list):
                data[key] = []
            data[key].append(parse_scalar(strip_comment(item.group(1))))
            continue
        kv = re.match(r"^\s*([^:#]+?)\s*:\s*(.*)$", line)
        if not kv:
            continue
        key = kv.group(1).strip()
        val = strip_comment(kv.group(2)).strip()
        if not val:
            data[key] = []          # 后面可能跟 - 列表
        elif val.startswith("[") and val.endswith("]"):
            inner = val[1:-1].strip()
            data[key] = [parse_scalar(x) for x in inner.split(",")] if inner else []
        else:
            data[key] = parse_scalar(val)
    return data, body


def parse_mode(value):
    s = str(value or "").strip().lower()
    if s in ("生图", "文生图", "生成", "t2i", "txt2img", "text2img", "text-to-image"):
        return MODE_T2I
    if s in ("编辑图", "编辑", "改图", "图生图", "i2i", "img2img", "edit", "image-edit"):
        return MODE_EDIT
    return None


def normalize_meta(raw_meta):
    """把头部原始键值整理成脚本内部字段；认不出的键收进 unknown 供提示。"""
    meta = {"mode": None, "width": None, "height": None, "refs": None,
            "batch": None, "seed": None, "uncensored": None, "prefix": None,
            "steps": None, "ref_res": None, "negative": None, "unknown": []}
    for key, val in (raw_meta or {}).items():
        field = META_LOOKUP.get(str(key).strip().lower())
        if not field:
            meta["unknown"].append(str(key))
            continue
        if field == "size":
            m = re.match(r"^\s*(\d{2,5})\s*[x×*,\s]\s*(\d{2,5})\s*$", str(val))
            if m:
                meta["width"], meta["height"] = int(m.group(1)), int(m.group(2))
            continue
        if field == "mode":
            meta["mode"] = parse_mode(val)
            continue
        if field == "refs":
            values = val if isinstance(val, list) else [val]
            out = []
            for item in values:
                if item is None:
                    continue
                s = str(item).strip()
                if not s:
                    continue
                # 允许用分号把多张写在一行
                out.extend(parse_paths(s) if (";" in s or "；" in s) else [s])
            meta["refs"] = out
            continue
        if field in ("width", "height", "batch", "seed", "steps", "ref_res"):
            try:
                meta[field] = int(val)
            except (TypeError, ValueError):
                pass
            continue
        if field == "uncensored":
            if val is None:
                continue
            if isinstance(val, bool):
                meta["uncensored"] = val
            else:
                meta["uncensored"] = str(val).strip().lower() in ("1", "是", "开", "要", "true", "on")
            continue
        if field in ("prefix", "negative"):
            meta[field] = None if val is None else str(val)
            continue
    return meta


def meta_badge(meta):
    """一行摘要，给文件列表和确认页用。"""
    if not meta:
        return ""
    bits = []
    if meta.get("mode") == MODE_EDIT:
        bits.append("编辑图")
    elif meta.get("mode") == MODE_T2I:
        bits.append("生图")
    if meta.get("width") and meta.get("height"):
        bits.append("%d×%d" % (meta["width"], meta["height"]))
    refs = meta.get("refs")
    if refs:
        bits.append("参考图×%d" % len(refs))
    elif refs == []:
        bits.append("无参考图")
    if meta.get("batch") and meta["batch"] > 1:
        bits.append("批量×%d" % meta["batch"])
    if meta.get("uncensored"):
        bits.append("去审查")
    return " · ".join(bits)


META_FIELDS = ("mode", "width", "height", "refs", "batch", "seed",
               "uncensored", "prefix", "steps", "ref_res", "negative")


def meta_has_any(meta):
    """头部里有没有任何一项有效设定（refs=[] 也算，它明确表示「不要参考图」）。"""
    return bool(meta) and any(meta.get(k) is not None for k in META_FIELDS)


def read_prompt_file(path, clean=True):
    """读提示词文件，拆出 (正文, 头部设定, 原始字数, 返回字数)。

    clean=False 时返回未经 markdown 清洗的正文（面板编辑用，写回才能无损）。
    """
    cleaned, raw_body, meta, raw_len = read_prompt_parts(path)
    text = cleaned if clean else raw_body
    return text, meta, raw_len, len(text)


def read_prompt_parts(path):
    """返回 (清洗后正文, 原始正文, 头部设定, 原文字数)。

    「原始正文」= 去掉 frontmatter 之后一个字符都没动的正文，供面板就地编辑并
    写回文件：清洗过的文本丢了 markdown 符号与 H1，存回去等于破坏原稿。
    """
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        raw = fh.read()
    raw_meta, body = parse_frontmatter(raw)
    meta = normalize_meta(raw_meta)
    return clean_markdown(body, drop_first_h1=True), body.strip(), meta, len(raw)


def safe_prefix(path):
    """文件名 → 输出前缀：去掉非法字符，保留中文。"""
    stem = os.path.splitext(os.path.basename(path))[0]
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", stem).strip(" ._")
    return (stem or "md")[:40]


# ─────────────────────────────── 路径与分辨率
def parse_paths(line):
    """解析用户输入的路径：支持拖拽（带引号）、分号分隔、单个路径。"""
    line = line.strip().strip('"')
    if not line:
        return []
    quoted = re.findall(r'"([^"]+)"', line)
    if quoted:
        rest = re.sub(r'"[^"]+"', " ", line)
        parts = quoted + [p for p in re.split(r"[;；]", rest)]
    else:
        parts = re.split(r"[;；]", line)
    out = []
    for p in parts:
        p = p.strip().strip('"').strip("'").strip()
        if p:
            out.append(p)
    return out


def estimate_seconds(w, h, first=False, refs=0):
    px = max(1, w * h)
    sec = BASE_SEC_1MP * (px / 1_048_576.0) ** SIZE_EXPONENT
    sec += REF_OVERHEAD * max(0, refs)
    return sec + (LOAD_OVERHEAD if first else 0)


def estimate_minutes(w, h, first=False, refs=0):
    return max(1, int(round(estimate_seconds(w, h, first, refs) / 60.0)))


def normalize_size(w, h):
    """宽高取 16 的倍数（VAE 要求 8 的倍数，16 更保险）。"""
    return max(256, (w // 16) * 16), max(256, (h // 16) * 16)


def choose_resolution():
    print("  选分辨率：（时间按本机 2080Ti 实测估算）")
    for i, (w, h, note) in enumerate(RES_PRESETS, start=1):
        print("    %d) %4d × %4d   %-22s 约 %d 分钟" % (i, w, h, note, estimate_minutes(w, h)))
    print("    %d) 自定义宽 × 高" % (len(RES_PRESETS) + 1))
    hr()
    raw = ask("  输入序号（直接回车 = 1，最快）: ", "1")
    if raw.isdigit() and 1 <= int(raw) <= len(RES_PRESETS):
        w, h, _ = RES_PRESETS[int(raw) - 1]
        return normalize_size(w, h)
    if raw.isdigit() and int(raw) == len(RES_PRESETS) + 1:
        while True:
            s = ask("  输入宽 × 高（例 1536x2048，回车取消）: ")
            if eof():
                die("输入结束了，已退出。", 0)
            if not s:
                w, h, _ = RES_PRESETS[0]
                return normalize_size(w, h)
            m = re.match(r"^\s*(\d{3,5})\s*[x×*,\s]\s*(\d{3,5})\s*$", s, re.I)
            if m:
                w, h = normalize_size(int(m.group(1)), int(m.group(2)))
                if w * h > 4_200_000:
                    warn("面积偏大（%d 万像素），会很慢且可能掉提示词遵循；Qwen 官方支持到 2K" % (w * h // 10000))
                if not ask_yes("  确认 %d × %d（约 %d 分钟）？" % (w, h, estimate_minutes(w, h)), True):
                    continue
                return w, h
            warn("格式看不懂，试 1536x2048 这样的写法")
    warn("序号无效，用默认 1024 × 1024")
    return normalize_size(1024, 1024)


# ─────────────────────────────── HTTP / 后端进程
def _request(method, path, body=None, timeout=30):
    conn = http.client.HTTPConnection(HOST, PORT, timeout=timeout)
    try:
        headers, payload = {}, None
        if body is not None:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        return resp.status, resp.read().decode("utf-8", errors="replace")
    finally:
        conn.close()


def server_ok(timeout=3):
    try:
        status, _ = _request("GET", "/system_stats", timeout=timeout)
        return status == 200
    except Exception:
        return False


def comfy_version():
    try:
        status, raw = _request("GET", "/system_stats", timeout=5)
        if status == 200:
            return json.loads(raw).get("system", {}).get("comfyui_version")
    except Exception:
        pass
    return None


def listening_pids():
    pids = set()
    try:
        out = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True,
                             text=True, timeout=20,
                             encoding="mbcs", errors="replace").stdout
    except Exception:
        return pids
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[1].endswith(":%d" % PORT) and parts[3].upper() == "LISTENING":
            if parts[4].isdigit():
                pids.add(parts[4])
    return pids


def _free_ram_gb():
    """返回 (可用, 总量) 物理内存 GB（GiB）；取不到返回 None。"""
    try:
        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        st = MEMORYSTATUSEX()
        st.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
            return None
        return st.ullAvailPhys / 1024 ** 3, st.ullTotalPhys / 1024 ** 3
    except Exception:
        return None


def _gpu_free_mib():
    """nvidia-smi 读每张卡的 (空闲, 总量) MiB；读不到（无卡/无命令）返回 None，按放行处理。"""
    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.total,memory.used",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=8)
        rows = []
        for line in (proc.stdout or "").strip().splitlines():
            total, used = [float(x) for x in line.split(",")]
            rows.append((total - used, total))
        return rows or None
    except Exception:
        return None


def _ports_busy():
    """探本地推理端口，返回「Strata 推理引擎 @ 127.0.0.1:8080」这样的说明串列表。"""
    notes = []
    for port, name in INFERENCE_PORTS:
        try:
            with socket.create_connection((HOST, port), timeout=0.3):
                notes.append("%s @ %s:%d" % (name, HOST, port))
        except OSError:
            pass
    return notes


def _preflight_problems():
    """采集资源实况并算出不满足项。返回 (problems, facts, ram, gpus, busy)。"""
    ram = _free_ram_gb()
    gpus = _gpu_free_mib()
    busy = _ports_busy()
    problems = []
    facts = {"inference": busy}
    if ram:
        facts["ram_free_gb"] = round(ram[0], 1)
        if ram[0] < PRE_MIN_FREE_RAM_GB:
            problems.append("可用内存只剩 %.1f GB（ComfyUI + Qwen 2.1 光装载就要 ≥20 GB，阈值 %.0f GB）"
                            % (ram[0], PRE_MIN_FREE_RAM_GB))
    if gpus:
        best_free = max(f for f, _t in gpus)
        facts["vram_free_gb"] = round(best_free / 1024, 1)
        if best_free < PRE_MIN_FREE_VRAM_MIB:
            problems.append("空闲显存只剩 %.1f GB（ComfyUI 装载和出图需要 ~7 GB，阈值 %.0f GB）"
                            % (best_free / 1024, PRE_MIN_FREE_VRAM_MIB / 1024))
    return problems, facts, ram, gpus, busy


def _print_preflight():
    """--status 在后端没起时附一屏预检实况，给人和 agent 决策用。"""
    problems, _facts, ram, gpus, busy = _preflight_problems()
    if ram:
        info("内存：可用 %.1f GB / 共 %.1f GB" % (ram[0], ram[1]))
    for free, total in (gpus or []):
        info("显存：可用 %.1f GB / 共 %.1f GB（nvidia-smi）" % (free / 1024, total / 1024))
    if busy:
        info("本地推理在线：%s" % "、".join(busy))
    if problems:
        warn("资源预检：不足以启动 ComfyUI")
        for msg in problems:
            info("    %s" % msg)
    else:
        ok("资源预检：可以启动 ComfyUI。")


def preflight_backend(force=False):
    """起后端前的资源预检。本机常态是本地推理占着几十 GB 内存和几乎全部显存，
    这时候硬起 ComfyUI = 装载挂死 + 整机交换卡死，所以默认**阻断**而不是 warn。"""
    problems, facts, _ram, _gpus, busy = _preflight_problems()
    emit("preflight", ok=not problems, force=bool(force), **facts)
    if not problems:
        return True
    if force:
        warn("资源预检不通过，按 --force-start 强行继续：")
        for msg in problems:
            info("    %s" % msg)
        return True
    err("资源预检不通过，不启动 ComfyUI：")
    for msg in problems:
        info("    %s" % msg)
    if busy:
        info("在抢资源的本地推理：%s" % "、".join(busy))
        info("最干净的解法：先关掉本地推理，再起 ComfyUI。")
    info("确实要硬起就加 --force-start。")
    return False


def start_backend():
    """后台拉起 ComfyUI 后端（无窗口，日志写文件）。返回 True 表示是本次启动的。"""
    if not os.path.isfile(COMFY_PY):
        die("找不到 ComfyUI 的 Python：\n    %s\n  请确认 Comfy Desktop 装在这里：%s" % (COMFY_PY, COMFY_ROOT))
    for d in (INPUT_DIR, OUTPUT_DIR, LOG_DIR):
        os.makedirs(d, exist_ok=True)
    cmd = [COMFY_PY, "main.py", "--dont-print-server", "--disable-auto-launch",
           "--input-directory", INPUT_DIR, "--output-directory", OUTPUT_DIR]
    creationflags = 0
    if os.name == "nt":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    logf = open(BACKEND_LOG, "w", encoding="utf-8", errors="replace")
    try:
        subprocess.Popen(cmd, cwd=COMFY_ROOT, stdout=logf, stderr=subprocess.STDOUT,
                         creationflags=creationflags)
    except Exception as exc:
        die("启动 ComfyUI 后端失败：%s" % exc)
    finally:
        logf.close()
    return True


def tail_backend_log(lines=25):
    if not os.path.isfile(BACKEND_LOG):
        return ""
    try:
        with open(BACKEND_LOG, "r", encoding="utf-8", errors="replace") as fh:
            return "".join(fh.readlines()[-lines:])
    except OSError:
        return ""


def wait_ready(timeout=420):
    t0 = time.time()
    last = 0
    while time.time() - t0 < timeout:
        if server_ok(timeout=3):
            ok("ComfyUI 已就绪（%.0f 秒）" % (time.time() - t0))
            emit("backend_ready", seconds=round(time.time() - t0, 1))
            return True
        elapsed = int(time.time() - t0)
        if elapsed // 10 != last:
            last = elapsed // 10
            print("  [%ss] 等待后端加载…" % elapsed, flush=True)
            emit("backend_wait", elapsed=elapsed)
        time.sleep(2)
    warn("等了 %d 秒后端还没就绪，最近的日志：" % timeout)
    emit("backend_failed", elapsed=timeout, tail=tail_backend_log(20)[-2000:])
    tail = tail_backend_log()
    if tail:
        hr()
        print(tail)
        hr()
    return False


def stop_backend():
    pids = listening_pids()
    if not pids:
        info("后端本来就没在跑。")
        emit("backend_stopped", already=True)
        return True
    for pid in pids:
        subprocess.run(["taskkill", "/PID", pid, "/T", "/F"], capture_output=True,
                       text=True, encoding="mbcs", errors="replace")
    time.sleep(2)
    if listening_pids():
        warn("端口 %d 还没释放，可能有别的进程占着。" % PORT)
        return False
    ok("ComfyUI 已关闭，端口 %d 已释放。" % PORT)
    emit("backend_stopped")
    return True


# ─────────────────────────────── 工作流
def build_workflow(prompt, width, height, seed, prefix, refs=None, uncensored=False,
                   loras=None, mode=MODE_T2I, steps=None, ref_res=None, negative=""):
    """refs 为 input 目录内的文件名列表（顺序即 image_1、image_2 …）。

    mode=生图(t2i)：用 EmptySD3LatentImage 按指定宽高出图。
    mode=编辑图(edit)：用 TextEncodeQwenImage21 的 latent 输出（第一张参考图的尺寸），
      即「照参考图的构图/尺寸重绘」，此时宽高参数不生效。
    """
    edit = (mode == MODE_EDIT and bool(refs))
    wf = {
        "1": {"class_type": "UNETLoader",
              "inputs": {"unet_name": UNET_NAME, "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader",
              "inputs": {"clip_name": TE_NAME, "type": "qwen_image", "device": "default"}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": VAE_NAME}},
        "4": {"class_type": "TextEncodeQwenImage21",
              "inputs": {"clip": ["2", 0], "prompt": prompt, "negative_prompt": negative or "",
                         "vae": ["3", 0],
                         "resolution": int(ref_res or REF_RES)}},
        "7": {"class_type": "VAEDecode", "inputs": {"samples": ["6", 0], "vae": ["3", 0]}},
        "8": {"class_type": "SaveImage", "inputs": {"images": ["7", 0], "filename_prefix": prefix}},
    }
    latent_src = ["4", 2] if edit else ["5", 0]
    if not edit:
        wf["5"] = {"class_type": "EmptySD3LatentImage",
                   "inputs": {"width": width, "height": height, "batch_size": 1}}

    # 模型链 + 可选 LoRA
    model_src, nid, chain = ["1", 0], 20, []
    if uncensored:
        chain.append((UNCENSORED_LORA, 1.0))
    for item in (loras or []):
        chain.append((item, 1.0) if isinstance(item, str) else (item[0], float(item[1])))
    for lora_name, strength in chain:
        key = str(nid)
        wf[key] = {"class_type": "LoraLoaderModelOnly",
                   "inputs": {"model": model_src, "lora_name": lora_name,
                              "strength_model": strength}}
        model_src = [key, 0]
        nid += 1

    wf["6"] = {"class_type": "KSampler",
               "inputs": {"model": model_src, "positive": ["4", 0], "negative": ["4", 1],
                          "latent_image": latent_src, "seed": seed,
                          "steps": int(steps or STEPS), "cfg": CFG,
                          "sampler_name": SAMPLER, "scheduler": SCHEDULER, "denoise": 1.0}}

    # 参考图：Autogrow 必须扁平键 images.image_N
    if refs:
        for i, ref_name in enumerate(refs, start=1):
            load_id = str(100 + i)
            wf[load_id] = {"class_type": "LoadImage", "inputs": {"image": ref_name}}
            wf["4"]["inputs"]["images.image_%d" % i] = [load_id, 0]
    return wf


_REF_CACHE = {}


def prepare_refs(paths):
    """把参考图拷进 ComfyUI 的 input 目录，返回文件名列表（同路径只拷一次）。"""
    names = []
    for ref in paths:
        ref = os.path.expandvars(os.path.expanduser(str(ref).strip().strip('"')))
        if ref.lower() in _REF_CACHE:
            names.append(_REF_CACHE[ref.lower()])
            continue
        if not os.path.isabs(ref):
            in_input = os.path.join(INPUT_DIR, ref)
            if os.path.isfile(in_input):
                _REF_CACHE[ref.lower()] = ref
                names.append(ref)
                continue
            ref = os.path.abspath(ref)
        if not os.path.isfile(ref):
            die("参考图不存在：%s" % ref)
        if os.path.dirname(os.path.abspath(ref)).lower() == os.path.abspath(INPUT_DIR).lower():
            base = os.path.basename(ref)
        else:
            os.makedirs(INPUT_DIR, exist_ok=True)
            dest = os.path.join(INPUT_DIR, os.path.basename(ref))
            if os.path.abspath(ref).lower() != os.path.abspath(dest).lower():
                shutil.copy2(ref, dest)
            base = os.path.basename(dest)
        _REF_CACHE[ref.lower()] = base
        names.append(base)
    return names


def image_size(path):
    """读参考图尺寸（只给耗时估算用，失败返回 None）。"""
    try:
        from PIL import Image
        with Image.open(path) as im:
            return im.size
    except Exception:
        return None


def submit(workflow):
    status, raw = _request("POST", "/prompt",
                           body={"prompt": workflow, "client_id": str(uuid.uuid4())}, timeout=60)
    if status != 200:
        die("提交失败 HTTP %s：%s" % (status, raw[:600]))
    data = json.loads(raw)
    if "prompt_id" not in data:
        die("提交后没拿到 prompt_id：%s" % raw[:600])
    return data["prompt_id"]


def wait_for(prompt_id, timeout, expect_sec=None):
    """轮询到结束，返回 (状态, 文件列表, 错误详情)。"""
    started = time.time()
    last_tick = -1
    while time.time() - started < timeout:
        try:
            status, raw = _request("GET", "/history/%s" % prompt_id, timeout=15)
        except Exception:
            time.sleep(3)
            continue
        if status == 200:
            item = json.loads(raw).get(prompt_id)
            if item:
                st = item.get("status", {})
                if st.get("completed"):
                    files = []
                    for out in (item.get("outputs") or {}).values():
                        for img in (out.get("images") or []):
                            sub = img.get("subfolder") or ""
                            files.append(os.path.join(OUTPUT_DIR, sub, img.get("filename", "")))
                    status_str = st.get("status_str", "unknown")
                    detail = ""
                    if status_str != "success":
                        msgs = [(m.get("data") or {}).get("text", "") for m in (st.get("messages") or [])]
                        detail = " | ".join([m for m in msgs if m])[:600]
                    return status_str, files, detail
        if len(listening_pids()) == 0:
            return "error", [], "后端进程没了（可能崩了或被关掉）"
        elapsed = int(time.time() - started)
        if elapsed // 15 != last_tick:
            last_tick = elapsed // 15
            if expect_sec:
                print("  [%ds / 预计 %ds] 生成中…" % (elapsed, expect_sec), flush=True)
                emit("shot_progress", elapsed=elapsed, expect=expect_sec)
            else:
                print("  [%ds] 生成中…" % elapsed, flush=True)
            emit("shot_progress", elapsed=elapsed, expect=expect_sec)
        time.sleep(3)
    return "timeout", [], "等待超时（%ds）" % timeout


# ─────────────────────────────── 交互流程
def interactive(args):
    cfg = {
        "files": [], "width": 0, "height": 0, "refs": [],
        "batch": 1, "uncensored": False, "loras": [], "use_meta": False,
        "mode": None, "steps": None, "ref_res": None,
    }
    total = 5
    title("提示词文件 → Qwen-Image 2.1 出图")
    print("  一个文件夹，里面放 .md 或 .txt 提示词文件，脚本读内容直接出图。")
    print("  （提示词就是给模型的一段中文描述，越具体越好）")

    # ── 1. 文件夹 / 文件
    step(1, total, "指定提示词文件夹")
    while True:
        raw = ask("  把文件夹拖进来（或粘贴路径）: ")
        if eof():
            die("输入结束了（窗口或管道被关掉），已退出。没有提交任何任务。", 0)
        target = raw.strip().strip('"')
        if not target:
            warn("没输入。可以把文件夹从资源管理器拖到这个窗口里，会自动填路径。")
            continue
        target = os.path.expandvars(os.path.expanduser(target))
        if os.path.isfile(target):
            if os.path.splitext(target)[1].lower() in PROMPT_EXTS:
                text, meta, _, _ = read_prompt_file(target)
                cfg["files"] = [{"path": target, "rel": os.path.basename(target),
                                 "size": os.path.getsize(target),
                                 "head": (text.split("\n", 1)[0] if text else "")[:38],
                                 "meta": meta, "badge": meta_badge(meta), "text": text}]
                ok("直接用这个文件：%s" % os.path.basename(target))
                break
            warn("这不是提示词文件（要 .md / .txt）。")
            continue
        if not os.path.isdir(target):
            warn("路径不存在：%s" % target)
            continue
        found = scan_prompts(target)
        if not found:
            warn("这个文件夹里没找到 %s 文件。" % " / ".join(PROMPT_EXTS))
            warn("可以把单个文件拖进来，或换一个文件夹。")
            continue
        ok("找到 %d 个提示词文件（含子文件夹）：" % len(found))
        print()
        for i, f in enumerate(found, start=1):
            print("   %2d) %-38s %6.1f KB  %s" % (i, f["rel"][:38], f["size"] / 1024, f["head"]))
            if f.get("badge"):
                print("       └ 头部设定：%s" % f["badge"])
        print()
        print("   输入序号选一个；输入 all（或 a）跑全部；输入 0 换文件夹")
        sel = ask("  选择: ")
        if eof():
            die("输入结束了，已退出。", 0)
        if sel in ("0", ""):
            continue
        if sel.lower() in ("all", "a", "全部"):
            cfg["files"] = found
            ok("已选全部 %d 个文件，会按顺序逐个出图。" % len(found))
            break
        if sel.isdigit() and 1 <= int(sel) <= len(found):
            cfg["files"] = [found[int(sel) - 1]]
            ok("已选：%s" % found[int(sel) - 1]["rel"])
            break
        if re.match(r"^[\d,\s]+$", sel):
            picks = [int(x) for x in re.split(r"[,\s]+", sel) if x.isdigit()]
            picked = [found[i - 1] for i in picks if 1 <= i <= len(found)]
            if picked:
                cfg["files"] = picked
                ok("已选 %d 个文件：%s" % (len(picked), "、".join(p["rel"] for p in picked)))
                break
        warn("看不懂这个选择，再试一次。")

    # ── 1b. 文件自带的 YAML 头部
    metas = [f.get("meta") or {} for f in cfg["files"]]
    cfg["use_meta"] = False
    if any(meta_has_any(m) for m in metas):
        print()
        print("  这些文件自带 YAML 头部设定：")
        for f, m in zip(cfg["files"], metas):
            print("    %-36s %s" % (f["rel"][:36], meta_badge(m) or "（只有认不出的键）"))
            if m.get("unknown"):
                warn("    ↑ 有认不出的键：%s（已忽略）" % "、".join(m["unknown"]))
        cfg["use_meta"] = ask_yes("  按头部设定跑？", True)
        if not cfg["use_meta"]:
            info("头部忽略，下面手动指定（对所有文件生效）。")

    use_meta = cfg["use_meta"]

    # ── 2. 分辨率
    step(2, total, "选分辨率")
    if use_meta and all((m.get("width") and m.get("height")) or m.get("mode") == MODE_EDIT
                        for m in metas):
        info("已按文件头部设定，跳过。")
        for f, m in zip(cfg["files"], metas):
            if m.get("mode") == MODE_EDIT:
                info("  %s → 编辑图，尺寸跟随参考图" % f["rel"][:36])
            else:
                info("  %s → %d × %d" % (f["rel"][:36], m["width"], m["height"]))
    else:
        cfg["width"], cfg["height"] = choose_resolution()
        ok("默认出图尺寸：%d × %d（约 %d 分钟/张；头部有尺寸的文件以头部为准）"
           % (cfg["width"], cfg["height"], estimate_minutes(cfg["width"], cfg["height"])))

    # ── 3. 参考图
    step(3, total, "参考图（可以不要，直接回车跳过）")
    if use_meta and all(m.get("refs") is not None for m in metas):
        info("已按文件头部设定，跳过。")
        for f, m in zip(cfg["files"], metas):
            names = "、".join(os.path.basename(str(r)) for r in (m.get("refs") or []))
            info("  %s → %s" % (f["rel"][:36], names or "无参考图"))
    else:
        print("  参考图 = 让模型照着这张图的角色/风格/构图去画。多张用英文分号隔开；")
        print("  直接从资源管理器把图片拖进来也行。")
        raw = ask("  参考图路径（回车 = 不要）: ")
        if raw.strip():
            paths = parse_paths(raw)
            bad = [p for p in paths if not os.path.isfile(os.path.expandvars(os.path.expanduser(p)))]
            if bad:
                warn("这几张找不到，先忽略：%s" % "；".join(bad))
            cfg["refs"] = [p for p in paths if p not in bad]
            if cfg["refs"]:
                ok("参考图 %d 张（顺序即 image_1、image_2 …）" % len(cfg["refs"]))
            else:
                warn("没有可用的参考图，按纯文生图跑。")

    # ── 4. 张数与高级项
    step(4, total, "张数与高级选项")
    if use_meta and all(m.get("batch") for m in metas):
        info("批量已按文件头部设定，跳过。")
    else:
        raw = ask("  每个文件出几张（回车 = 1）: ", "1")
        cfg["batch"] = int(raw) if raw.isdigit() and 1 <= int(raw) <= 20 else 1
    if use_meta and all(m.get("uncensored") is not None for m in metas):
        info("去审查 LoRA 已按文件头部设定，跳过。")
    else:
        print("  去审查 LoRA：挂了会把敏感内容画得放得开（内容合不合适你自己把关）")
        cfg["uncensored"] = ask_yes("  要挂吗？", False)

    # ── 5. 确认
    step(5, total, "确认后开始出图")
    jobs = build_jobs(cfg["files"], cfg, args)
    if not jobs:
        cancel("没有可用的提示词内容。")
    total_shots = sum(j["batch"] for j in jobs)
    est = sum(estimate_minutes(j["width"], j["height"], refs=len(j["ref_paths"])) * j["batch"]
              for j in jobs)
    print("  任务 %d 个（合计 %d 张）：" % (len(jobs), total_shots))
    for j in jobs:
        bits = ["编辑图" if j["mode"] == MODE_EDIT else "生图",
                "%d×%d" % (j["width"], j["height"]),
                "参考图%d张" % len(j["ref_paths"]) if j["ref_paths"] else "无参考图"]
        if j["batch"] > 1:
            bits.append("×%d" % j["batch"])
        if j["uncensored"]:
            bits.append("去审查")
        print("    - %-34s %s" % (j["rel"][:34], " · ".join(bits)))
    print("  预计耗时   : 约 %d 分钟（首张含模型加载，会稍慢）" % est)

    # 先给提示词预览，再让用户拍板
    text = jobs[0]["text"]
    if len(text) > MAX_CHARS:
        warn("提示词 %d 字，超过 %d 字会被截断（Qwen 太长的提示词会掉细节）" % (len(text), MAX_CHARS))
        if not ask_yes("  截断到 %d 字继续？" % MAX_CHARS, True):
            cfg["no_truncate"] = True
    print()
    print("  提示词预览（%s）：" % jobs[0]["rel"])
    hr()
    print(text[:300] + ("…" if len(text) > 300 else ""))
    hr()
    go = ask_yes("  开始？", True)
    if eof():
        die("输入结束了，没有提交任何任务。", 0)
    if not go:
        cancel()
    cfg["jobs"] = jobs
    return cfg


# ─────────────────────────────── 任务参数解析
def _load_prompt_overrides(path):
    """读取面板传来的正文覆盖表（{rel: text}）；读不到就当没有，绝不因此让任务失败。"""
    if not path:
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            warn("--prompts-json 顶层不是对象，忽略")
            return {}
        return {str(k): str(v) for k, v in data.items() if isinstance(v, str) and v.strip()}
    except FileNotFoundError:
        warn("--prompts-json 文件不存在：%s" % path)
        return {}
    except Exception as exc:
        warn("--prompts-json 解析失败（%s），按文件原文处理" % exc)
        return {}


def build_jobs(files, cfg, args):
    """把「文件 + YAML 头部 + 命令行 + 交互回答」合成每个任务的最终参数。

    优先级：命令行显式参数 > 文件头部 > 交互里选的默认值。
    """
    jobs = []
    use_meta = cfg.get("use_meta", True)
    # 面板里改过的正文：{rel: text} 优先于文件内容（不写回用户的 md）
    overrides = _load_prompt_overrides(getattr(args, "prompts_json", None))
    for f in files:
        meta = (f.get("meta") or {}) if use_meta else {}
        edited = f["rel"] in overrides
        text = overrides.get(f["rel"])
        if edited:
            # 面板编辑的是「原始正文」（保留 markdown），这里按文件的同一套规则清洗
            if not getattr(args, "raw_md", False):
                text = clean_markdown(text, drop_first_h1=True)
            info("%s 使用面板里改过的提示词（%d 字）" % (f["rel"], len(text)))
        else:
            text = f.get("text")
        if text is None or (getattr(args, "raw_md", False) and not edited):
            text, meta2, raw_len, clean_len = read_prompt_file(
                f["path"], clean=not getattr(args, "raw_md", False))
            if not meta:
                meta = meta2
        if not text:
            warn("%s 是空文件，跳过。" % f["rel"])
            continue
        max_chars = getattr(args, "max_chars", MAX_CHARS)
        if len(text) > max_chars and not (getattr(args, "no_truncate", False)
                                         or cfg.get("no_truncate")):
            warn("%s 提示词 %d 字 → 截断到 %d 字" % (f["rel"], len(text), max_chars))
            text = text[:max_chars]

        # 模式
        mode = meta.get("mode") or cfg.get("mode") or MODE_T2I
        if getattr(args, "mode", None):
            mode = parse_mode(args.mode) or mode

        # 尺寸
        width = getattr(args, "width", None) or meta.get("width") or cfg.get("width") or 1024
        height = getattr(args, "height", None) or meta.get("height") or cfg.get("height") or 1024
        width, height = normalize_size(int(width), int(height))

        # 参考图
        if getattr(args, "ref", None):
            ref_paths = list(args.ref)
        elif meta.get("refs") is not None:
            ref_paths = [str(r) for r in meta["refs"]]
        else:
            ref_paths = list(cfg.get("refs") or [])

        if mode == MODE_EDIT and not ref_paths:
            warn("%s 声明了编辑图但没给参考图 → 按生图跑。" % f["rel"])
            mode = MODE_T2I
        if mode == MODE_EDIT:
            size = image_size(os.path.expandvars(os.path.expanduser(ref_paths[0])))
            if size:
                width, height = normalize_size(*size)

        batch = getattr(args, "batch", None) or meta.get("batch") or cfg.get("batch") or 1
        batch = max(1, min(50, int(batch)))
        seed = args.seed if getattr(args, "seed", None) is not None else meta.get("seed")
        if getattr(args, "uncensored", False):
            uncensored = True
        elif meta.get("uncensored") is not None:
            uncensored = bool(meta["uncensored"])
        else:
            uncensored = bool(cfg.get("uncensored"))

        jobs.append({
            "rel": f["rel"], "path": f["path"], "text": text,
            "mode": mode, "width": width, "height": height,
            "ref_paths": ref_paths, "refs": [],          # refs 在提交前才落盘
            "batch": batch, "seed": seed, "uncensored": uncensored,
            "prefix": getattr(args, "prefix", None) or meta.get("prefix") or safe_prefix(f["path"]),
            "steps": int(meta.get("steps") or cfg.get("steps") or STEPS),
            "ref_res": int(meta.get("ref_res") or cfg.get("ref_res") or REF_RES),
            "negative": meta.get("negative") or "",
        })
    return jobs


# ─────────────────────────────── 主流程
def run(cfg, args):
    files = cfg["files"]
    if not files:
        die("没有选中任何提示词文件。")

    jobs = cfg.get("jobs") or build_jobs(files, cfg, args)
    if not jobs:
        die("没有可用的提示词内容。")

    # 后端
    started_by_us = False
    if args.dry_run:
        info("--dry-run：只打印工作流，不启动后端、不提交。")
    elif not server_ok():
        if not preflight_backend(getattr(args, "force_start", False)):
            die("没起后端（资源预检拦下）。先关本地推理，或加 --force-start。")
        info("ComfyUI 没在跑，正在后台启动…（首次加载约 1 分钟）")
        started_by_us = start_backend()
        if not wait_ready():
            die("ComfyUI 起不来。手动双击 Comfy Desktop 试试，或看日志：%s" % BACKEND_LOG)
    else:
        ok("ComfyUI 已在运行（版本 %s），直接复用。" % (comfy_version() or "未知"))

    total_shots = sum(j["batch"] for j in jobs)
    print()
    hr("═")
    edit_n = sum(1 for j in jobs if j["mode"] == MODE_EDIT)
    print("  开始出图：%d 个任务 / %d 张%s" % (
        len(jobs), total_shots, "（其中 %d 个编辑图任务）" % edit_n if edit_n else ""))
    hr("═")

    emit("job_start", total=total_shots, jobs=[
        {"rel": j["rel"], "mode": j["mode"], "width": j["width"], "height": j["height"],
         "batch": j["batch"], "refs": len(j["ref_paths"]), "uncensored": j["uncensored"]}
        for j in jobs])

    results = []
    first = True
    aborted = False
    done_shots = 0
    for idx, job in enumerate(jobs, start=1):
        if aborted:
            break
        w, h = job["width"], job["height"]
        expect = int(estimate_seconds(w, h, refs=len(job["ref_paths"])))
        if job["ref_paths"]:
            job["refs"] = prepare_refs(job["ref_paths"])
            info("参考图：%s" % "、".join(job["refs"]))
        for n in range(1, job["batch"] + 1):
            done_shots += 1
            # 指定种子时按张数递增（batch=1 时就是原值，可复现）；否则随机
            if job["seed"] is not None:
                seed = (int(job["seed"]) + n - 1) % (2 ** 31)
            else:
                seed = random.randrange(2 ** 31)
            tag = job["rel"] if job["batch"] == 1 else "%s (%d/%d)" % (job["rel"], n, job["batch"])
            print()
            print("  ── [%d/%d] %s   seed=%s%s" % (
                done_shots, total_shots, tag, seed,
                "   编辑图 · 尺寸跟随参考图" if job["mode"] == MODE_EDIT else ""))
            emit("shot_start", index=done_shots, total=total_shots, rel=job["rel"],
                 seed=seed, mode=job["mode"], width=w, height=h,
                 batch=job["batch"], refs=len(job["refs"]))
            wf = build_workflow(job["text"], w, h, seed, job["prefix"],
                                refs=job["refs"], uncensored=job["uncensored"],
                                loras=cfg.get("loras"), mode=job["mode"],
                                steps=job["steps"], ref_res=job["ref_res"],
                                negative=job["negative"])
            if args.dry_run:
                print(json.dumps(wf, ensure_ascii=False, indent=2))
                results.append({"file": job["rel"], "seed": seed, "status": "dry-run", "files": []})
                continue
            t0 = time.time()
            try:
                pid = submit(wf)
            except SystemExit:
                raise
            except Exception as exc:
                err("提交失败（后端可能已退出）：%s" % exc)
                results.append({"file": job["rel"], "seed": seed,
                                "status": "submit-error", "files": []})
                aborted = True
                break
            info("prompt_id = %s" % pid)
            status, out_files, detail = wait_for(pid, timeout=args.timeout,
                                                 expect_sec=expect + (LOAD_OVERHEAD if first else 0))
            first = False
            dur = time.time() - t0
            emit("shot_done", index=done_shots, total=total_shots, rel=job["rel"],
                 status=status, seconds=round(dur, 1), files=out_files,
                 detail=(detail or "")[:400])
            if status == "success":
                sizes = []
                for f in out_files:
                    mb = os.path.getsize(f) / 1024 / 1024 if os.path.isfile(f) else 0
                    sizes.append("%s (%.1f MB)" % (os.path.basename(f), mb))
                ok("%.0f 秒，输出 %s" % (dur, "、".join(sizes) or "(没找到文件)"))
                results.append({"file": job["rel"], "seed": seed, "status": "ok",
                                "seconds": round(dur), "files": out_files})
            else:
                err("%s 失败（%s）%s" % (job["rel"], status, ("：" + detail) if detail else ""))
                results.append({"file": job["rel"], "seed": seed, "status": status,
                                "detail": detail, "files": out_files or []})
                if not listening_pids():
                    warn("后端进程已经不在了，剩下的任务没法继续。")
                    aborted = True
                    break

    # ── 汇总
    print()
    hr("═")
    print("  全部完成")
    hr("═")
    good = [r for r in results if r["status"] == "ok"]
    all_files = [f for r in good for f in r["files"]]
    for r in results:
        mark = "OK  " if r["status"] == "ok" else "FAIL"
        extra = "%.0f 秒" % r["seconds"] if r.get("seconds") else r["status"]
        print("   [%s] %-40s %s" % (mark, r["file"][:40], extra))
    if all_files:
        print()
        ok("成功 %d 张，文件在：%s" % (len(all_files), OUTPUT_DIR))
        for f in all_files:
            print("      " + os.path.basename(f))
    emit("job_end", total=total_shots, ok=len(good), failed=len(results) - len(good),
         files=[{"name": os.path.basename(f), "path": f} for f in all_files],
         output_dir=OUTPUT_DIR)
    if args.dry_run:
        return

    # ── 收尾
    if args.keep_open:
        return
    if args.yes:
        # 全自动模式（-y）：不问话，关不关只看 --close-backend
        if args.close_backend:
            stop_backend()
        return
    if started_by_us or args.close_backend:
        print()
        if ask_yes("  要不要关掉 ComfyUI 释放显卡和内存？", True):
            stop_backend()
        else:
            info("ComfyUI 保持运行，下次出图会更快（模型已在内存里）。")
    elif ask_yes("  顺手关掉 ComfyUI 释放资源？", False):
        stop_backend()

    if all_files and ask_yes("  要打开输出文件夹吗？", True) and not eof():
        try:
            subprocess.Popen(["explorer", OUTPUT_DIR])
        except Exception:
            pass


def print_status(detail=True):
    """打印后端状态；返回是否在运行。"""
    up = server_ok()
    if up:
        info("后端：运行中（v%s）  http://%s:%d" % (comfy_version() or "未知", HOST, PORT))
    else:
        info("后端：未启动")
    if not up and detail:
        _print_preflight()
    if not detail:
        return up
    if up:
        try:
            status, raw = _request("GET", "/system_stats", timeout=5)
            data = json.loads(raw)
            dev = (data.get("devices") or [{}])[0]
            total = float(dev.get("vram_total") or 0)
            free = float(dev.get("vram_free") or 0)
            if total:
                info("显存：已用 %.1f GB / 共 %.1f GB" % ((total - free) / 1024 ** 3, total / 1024 ** 3))
            sysinfo = data.get("system") or {}
            ram_free = float(sysinfo.get("ram_free") or 0)
            ram_total = float(sysinfo.get("ram_total") or 0)
            if ram_total:
                info("内存：可用 %.1f GB / 共 %.1f GB" % (ram_free / 1024 ** 3, ram_total / 1024 ** 3))
        except Exception as exc:
            warn("读不到显存信息：%s" % exc)
    pids = listening_pids()
    info("进程 PID：%s" % (", ".join(sorted(pids)) if pids else "无"))
    info("输出目录：%s" % OUTPUT_DIR)
    info("后端日志：%s" % BACKEND_LOG)
    return up


def cmd_start(force=False):
    """菜单用：启动后端并等到就绪。"""
    if server_ok():
        ok("ComfyUI 已经在跑了（v%s），不用重复启动。" % (comfy_version() or "未知"))
        return True
    if not preflight_backend(force):
        return False
    info("正在后台启动 ComfyUI…（首次加载约 1 分钟，不弹窗）")
    try:
        start_backend()
    except SystemExit:
        raise
    if not wait_ready():
        err("启动失败。日志最后几行：")
        tail = tail_backend_log(20)
        if tail:
            hr()
            print(tail)
            hr()
        return False
    print()
    print_status(detail=False)
    return True


def cmd_stop():
    """菜单用：关闭后端。"""
    if not server_ok() and not listening_pids():
        info("ComfyUI 本来就没在跑，不用关。")
        return True
    if not server_ok():
        warn("端口上有进程但接口不响应，直接按进程关掉。")
    info("正在关闭 ComfyUI…")
    return stop_backend()


def open_webui():
    """菜单用：打开 ComfyUI 网页界面。"""
    if not server_ok():
        warn("ComfyUI 没在跑，先选 2 启动再打开网页。")
        return
    url = "http://%s:%d" % (HOST, PORT)
    try:
        import webbrowser
        webbrowser.open(url)
        ok("已在浏览器打开：%s" % url)
    except Exception:
        info("浏览器没打开，手动访问：%s" % url)


def open_output():
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    try:
        subprocess.Popen(["explorer", OUTPUT_DIR])
        ok("已打开：%s" % OUTPUT_DIR)
    except Exception as exc:
        info("打不开资源管理器（%s），路径：%s" % (exc, OUTPUT_DIR))


MENU_ITEMS = [
    ("1", "出图 —— 选文件夹 → 读 md 提示词 → 出图"),
    ("2", "启动 ComfyUI"),
    ("3", "关闭 ComfyUI（释放显卡和内存）"),
    ("4", "查看状态"),
    ("5", "打开 ComfyUI 网页界面"),
    ("6", "打开输出文件夹"),
    ("0", "退出"),
]


def run_generation(args):
    """菜单里的「出图」：走一遍交互流程再执行。"""
    cfg = interactive(args)
    if args.ref:
        cfg["refs"] = list(args.ref) + cfg["refs"]
    if args.width and args.height:
        cfg["width"], cfg["height"] = normalize_size(args.width, args.height)
    run(cfg, args)


def main_menu(args):
    """主菜单：启动/关闭后端和出图都做成显式选项，反复可操作。"""
    args.keep_open = True          # 关不关后端由菜单决定，run() 不要再问
    while True:
        up = server_ok()
        print()
        hr("═")
        print("  ComfyUI 提示词出图启动器 · Qwen-Image 2.1")
        if up:
            print("  后端：运行中（v%s）" % (comfy_version() or "未知"))
        else:
            print("  后端：未启动      出图会自动拉起（起前做资源预检，本地推理占着内存显存会拦下；非要起就输 2f）")
        hr("═")
        for key, text in MENU_ITEMS:
            print("   %s) %s" % (key, text))
        hr()
        sel = ask("  选择（直接回车 = 1 出图）: ", "1").strip().lower()
        if eof():
            print("  输入结束，退出。")
            return

        if sel in ("0", "q", "quit", "exit", "退出"):
            if server_ok() and ask_yes("  ComfyUI 还在运行，关掉再退出吗？", True):
                cmd_stop()
            print()
            print("  再见。")
            return
        if sel in ("1", "出图", "g"):
            try:
                run_generation(args)
            except Cancel:
                pass                      # cancel() 已经打印过提示了
            except KeyboardInterrupt:
                print()
                info("本次出图中断，回到菜单（后端没动）。")
            continue
        if sel in ("2", "2f"):
            print()
            cmd_start(force=(sel == "2f"))
        elif sel == "3":
            print()
            cmd_stop()
        elif sel == "4":
            print()
            print_status()
        elif sel == "5":
            print()
            open_webui()
        elif sel == "6":
            print()
            open_output()
        else:
            warn("看不懂这个选择，输 0~6 之间的数字。")


def main():
    setup_console()
    ap = argparse.ArgumentParser(description="提示词文件 → Qwen-Image 2.1 出图（小白启动器）")
    ap.add_argument("--dir", help="提示词文件夹")
    ap.add_argument("--file", action="append",
                    help="直接指定提示词文件（相对 --dir 或绝对路径）；可重复，顺序即出图顺序")
    ap.add_argument("--all", action="store_true", help="跑文件夹里所有提示词文件")
    ap.add_argument("--width", type=int, help="输出宽")
    ap.add_argument("--height", type=int, help="输出高")
    ap.add_argument("--ref", action="append", default=[], help="参考图路径，可多次")
    ap.add_argument("--batch", type=int, default=None, help="每个文件出几张")
    ap.add_argument("--steps", type=int, default=None, help="采样步数（默认 25）")
    ap.add_argument("--ref-res", type=int, default=None, help="参考图缩放面积（默认 1024）")
    ap.add_argument("--mode", default=None, help="生图 / 编辑图（编辑图会用参考图尺寸重绘）")
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--prefix", default=None, help="输出文件名前缀")
    ap.add_argument("--uncensored", action="store_true", help="挂去审查 LoRA")
    ap.add_argument("--raw-md", action="store_true", help="保留 markdown 符号原样提交")
    ap.add_argument("--max-chars", type=int, default=MAX_CHARS)
    ap.add_argument("--no-truncate", action="store_true")
    ap.add_argument("--timeout", type=int, default=3600, help="单张等待上限（秒）")
    ap.add_argument("--list", action="store_true", help="只列出文件夹里的提示词文件")
    ap.add_argument("--scan-json", action="store_true",
                    help="只把目录扫描结果按 JSON 打印后退出（给 DSH 插件等调用方用）")
    ap.add_argument("--prompts-json", default=None,
                    help="正文覆盖表：JSON 文件 {相对路径: 提示词文本}；给在面板里改过提示词的调用方用，"
                         "不写回原 md 文件")
    ap.add_argument("--json-events", action="store_true",
                    help="stdout 只输出 JSON Lines 事件，人可读输出改走 stderr")
    ap.add_argument("--dry-run", action="store_true", help="只打印工作流，不提交")
    ap.add_argument("--keep-open", action="store_true", help="结束时不问关不关 ComfyUI")
    ap.add_argument("--close-backend", action="store_true", help="结束时默认关掉 ComfyUI")
    ap.add_argument("--start", action="store_true", help="只启动 ComfyUI 后端，然后退出")
    ap.add_argument("--force-start", action="store_true",
                    help="跳过资源预检，强行启动 ComfyUI（本地推理还开着时用，两边会抢内存）")
    ap.add_argument("--stop", action="store_true", help="只关闭 ComfyUI 后端，然后退出")
    ap.add_argument("--status", action="store_true", help="只打印后端状态，然后退出")
    ap.add_argument("-y", "--yes", action="store_true", help="跳过确认（命令行批量用）")
    args = ap.parse_args()

    # 开了事件流就把 stdout 让出去（后面所有 print 走 stderr）
    if args.json_events or args.scan_json:
        enable_json_events()

    # --scan-json：只扫描目录，机器可读结果给调用方
    if args.scan_json:
        if not args.dir:
            emit("error", message="--scan-json 需要配合 --dir")
            return 2
        if not os.path.isdir(args.dir):
            emit("error", message="文件夹不存在：%s" % args.dir)
            return 2
        found = scan_prompts(args.dir)
        emit("scan", dir=args.dir, count=len(found), files=[
            {"path": f["path"], "rel": f["rel"], "size": f["size"], "head": f["head"],
             "badge": f["badge"], "meta": f["meta"], "text": f["text"],
             "raw": f.get("raw", "")} for f in found])
        return 0

    # ── 后端开关（给 bat / 快捷方式直接调）
    if args.status:
        return 0 if print_status() else 1
    if args.start:
        return 0 if cmd_start(args.force_start) else 1
    if args.stop:
        return 0 if cmd_stop() else 1

    # 什么都不给 → 主菜单
    if not (args.dir or args.file or args.all or args.list):
        return main_menu(args)

    # --list 模式
    if args.list:
        if not args.dir:
            die("--list 需要配合 --dir 用")
        found = scan_prompts(args.dir)
        if not found:
            die("没找到提示词文件：%s" % args.dir, 0)
        for i, f in enumerate(found, start=1):
            print("%3d) %-46s %7.1f KB  %s" % (i, f["rel"], f["size"] / 1024, f["head"]))
            if f.get("badge"):
                print("     └ 头部设定：%s" % f["badge"])
        print("\n共 %d 个" % len(found))
        return 0

    # 命令行 / 半交互
    if args.dir and (args.file or args.all):
        base = args.dir
        if not os.path.isdir(base):
            die("文件夹不存在：%s" % base)
        if args.file:
            # --file 可重复，顺序即出图顺序（面板的队列靠这个兑现顺序与子集）
            files = []
            seen = set()
            for name in args.file:
                path = name if os.path.isabs(name) else os.path.join(base, name)
                if not os.path.isfile(path):
                    found = scan_prompts(base)
                    hit = [f for f in found if os.path.basename(f["path"]) == name
                           or f["rel"].lower() == name.lower()]
                    if not hit:
                        die("找不到这个文件：%s" % name)
                    path = hit[0]["path"]
                rel = os.path.relpath(path, base)
                if rel in seen:
                    continue
                seen.add(rel)
                text, raw_body, meta, _ = read_prompt_parts(path)
                files.append({"path": path, "rel": rel,
                              "size": os.path.getsize(path),
                              "head": (text.split("\n", 1)[0] if text else "")[:38],
                              "meta": meta, "badge": meta_badge(meta),
                              "text": text, "raw": raw_body})
        else:
            files = scan_prompts(base)
            if not files:
                die("文件夹里没找到提示词文件：%s" % base)
        cfg = {"files": files, "refs": list(args.ref), "batch": args.batch or 1,
               "uncensored": args.uncensored, "loras": [], "use_meta": True,
               "mode": parse_mode(args.mode) if args.mode else None,
               "steps": args.steps, "ref_res": args.ref_res,
               "width": 0, "height": 0}
        if args.width and args.height:
            cfg["width"], cfg["height"] = normalize_size(args.width, args.height)
        elif args.yes:
            # 全自动：优先用头部尺寸，没写就按 1536×2048
            cfg["width"], cfg["height"] = normalize_size(1536, 2048)
        elif all(((f.get("meta") or {}).get("width") and (f.get("meta") or {}).get("height"))
                 for f in files):
            cfg["width"], cfg["height"] = normalize_size(1536, 2048)
            info("尺寸按文件头部设定。")
        else:
            cfg["width"], cfg["height"] = choose_resolution()
    else:
        cfg = interactive(args)
        if args.ref:
            cfg["refs"] = list(args.ref) + cfg["refs"]
        if args.width and args.height:
            cfg["width"], cfg["height"] = normalize_size(args.width, args.height)

    run(cfg, args)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main() or 0)
    except KeyboardInterrupt:
        print()
        print("  已中断。")
        sys.exit(130)
