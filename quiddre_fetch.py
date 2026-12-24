# -*- coding: utf-8 -*-
"""
Quiddre Fetch 1.0.0 —— 存储卡数据取回工具
════════════════════════════════════════════════════════════════
按原方案把四块功能合成一个程序：

  1. 制作存储卡镜像   只读克隆整张卡到 .img，卡再坏也不动原卡
  2. 从镜像扫描恢复 JPG   裸扫镜像里的 JPEG 数据（含视频帧）
  3. 从镜像提取 AVI       按 RIFF/AVI 结构整段取回视频
  4. 照片筛选         严格 / 放宽 两套标准，把能用的照片挑出来

铁律：
  * 只读。不往卡里写一个字节，所有输出都落在电脑硬盘。
  * 同一时间只跑一个任务，其余按钮锁住，避免并发读写。
  * 随时可停，已生成的文件和进度保留。

注：照片筛选的严格标准 = 宽≥1600 且 高≥1200，或 文件≥1MB
    放宽标准 = 宽≥1024 且 高≥768，或 文件≥300KB
════════════════════════════════════════════════════════════════
"""

import os
import sys
import time
import json
import mmap
import struct
import shutil
import ctypes
import datetime
import threading
import queue

import hashlib

import tkinter as tk
from tkinter import ttk, filedialog, messagebox

import qf_recover as RC

APP = "Quiddre Fetch"
VER = "1.1.0"
TAGLINE = "存储卡数据取回工具"

# 筛选标准（对应原方案两套阈值）
PRESETS = {
    "strict": {"name": "严格标准（原版）", "w": 1600, "h": 1200, "size": 1024 * 1024,
               "desc": "宽≥1600、高≥1200，或文件≥1MB"},
    "loose": {"name": "放宽标准（重筛）", "w": 1024, "h": 768, "size": 300 * 1024,
              "desc": "宽≥1024、高≥768，或文件≥300KB"},
}

READ_CHUNK = 4 * 1024 * 1024          # 镜像读写块 4MB


# ══════════════════════════════════════════════════════════
#  小工具
# ══════════════════════════════════════════════════════════

def human(n):
    if n is None:
        return "—"
    n = float(n)
    if n < 1024:
        return f"{n:.0f} B"
    if n < 1024 ** 2:
        return f"{n / 1024:.1f} KB"
    if n < 1024 ** 3:
        return f"{n / 1024 ** 2:.1f} MB"
    return f"{n / 1024 ** 3:.2f} GB"


def is_admin():
    try:
        return ctypes.windll.shell32.IsUserAnAdmin() != 0
    except Exception:
        return False


def cfg_path():
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    d = os.path.join(base, "QuiddreFetch")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "config.json")


def load_cfg():
    try:
        with open(cfg_path(), "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_cfg(cfg):
    try:
        with open(cfg_path(), "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False)
    except Exception:
        pass


# ══════════════════════════════════════════════════════════
#  盘符：列出可移动盘（读卡器里的卡）
# ══════════════════════════════════════════════════════════

DRIVE_REMOVABLE = 2
DRIVE_FIXED = 3


def volume_info(letter):
    """返回 (标签, 文件系统, 总字节)"""
    root = letter + ":\\"
    label = ctypes.create_unicode_buffer(261)
    fs = ctypes.create_unicode_buffer(261)
    serial = ctypes.c_ulong()
    maxlen = ctypes.c_ulong()
    flags = ctypes.c_ulong()
    ok = ctypes.windll.kernel32.GetVolumeInformationW(
        ctypes.c_wchar_p(root), label, 261, ctypes.byref(serial),
        ctypes.byref(maxlen), ctypes.byref(flags), fs, 261)
    free = ctypes.c_ulonglong()
    total = ctypes.c_ulonglong()
    ctypes.windll.kernel32.GetDiskFreeSpaceExW(
        ctypes.c_wchar_p(root), ctypes.byref(free), ctypes.byref(total), None)
    return (label.value if ok else ""), (fs.value if ok else ""), total.value


def list_removable_drives():
    out = []
    for letter in "DEFGHIJKLMNOPQRSTUVWXYZ":
        root = letter + ":\\"
        if not os.path.exists(root):
            continue
        try:
            t = ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(root))
        except Exception:
            continue
        if t != DRIVE_REMOVABLE:
            continue
        label, fs, total = volume_info(letter)
        out.append({"letter": letter, "label": label, "fs": fs, "total": total})
    return out


# ══════════════════════════════════════════════════════════
#  模块一：制作镜像（只读克隆）
# ══════════════════════════════════════════════════════════

def sidecar_of(path):
    return path + ".qfetch.json"


def make_image(letter, out_path, log, set_progress, stop):
    """
    把整张卡读到 .img。只读打开，绝不写卡。
    断点续传：写 size 一致的进度文件，中途停了下次接着做，不用从头再来。
    """
    dev = f"\\\\.\\{letter}:"
    _, _, total = volume_info(letter)
    if total <= 0:
        log("读不到卡容量，可能没插好或卡已损坏。")
        return False
    log(f"开始制作镜像：{letter}: → {out_path}（{human(total)}）")

    # 空间预检：别跑到 90% 才发现硬盘装不下
    try:
        free = shutil.disk_usage(os.path.dirname(out_path) or ".").free
    except OSError:
        free = None
    start_at = 0
    sc = sidecar_of(out_path)
    if os.path.exists(sc) and os.path.exists(out_path):
        try:
            with open(sc, "r", encoding="utf-8") as f:
                meta = json.load(f)
            done = int(meta.get("done", 0))
            if (meta.get("letter") == letter and int(meta.get("total", 0)) == total
                    and 0 < done < total and os.path.getsize(out_path) == done):
                start_at = done
        except Exception:
            start_at = 0
    if free is not None and free < (total - start_at) + 64 * 1024 * 1024:
        log(f"目标盘只剩 {human(free)}，装不下 {human(total - start_at)} 的镜像，先换盘或清空间。")
        return False
    if not is_admin():
        log("提示：当前不是管理员权限，读物理盘可能被拒绝。建议右键以管理员身份运行。")

    read_total = start_at
    err = 0
    t0 = time.time()
    try:
        src = open(dev, "rb", buffering=0)
    except PermissionError:
        log("打不开物理盘（权限不足）。请用管理员身份重新运行程序。")
        return False
    except OSError as e:
        log(f"打不开物理盘：{e}")
        return False

    if start_at:
        log(f"找到上次没做完的镜像，从 {human(start_at)} 处接着写。")
        try:
            src.seek(start_at)
        except OSError as e:
            log(f"定位到断点失败（{e}），改为从头做。")
            start_at = 0
            err = 0

    mode = "ab" if start_at else "wb"
    try:
        with src, open(out_path, mode) as dst:
            if start_at:
                dst.seek(start_at)
            while read_total < total:
                if stop.is_set():
                    _save_sidecar(sc, letter, total, read_total)
                    log("已停止，镜像不完整，已写部分保留；下次打开会自动接着做。")
                    return False
                n = min(READ_CHUNK, total - read_total)
                try:
                    buf = src.read(n)
                except OSError as e:
                    err += 1
                    log(f"读取出错（第 {err} 次）：{e}")
                    buf = b"\x00" * n          # 坏块用 0 填，保证偏移对齐
                if not buf:
                    break
                dst.write(buf)
                read_total += len(buf)
                set_progress(read_total, total)
                if read_total % (128 * 1024 * 1024) < READ_CHUNK:
                    _save_sidecar(sc, letter, total, read_total)
                if read_total % (64 * 1024 * 1024) < READ_CHUNK:
                    sp = (read_total - start_at) / max(0.001, (time.time() - t0))
                    log(f"已读 {human(read_total)} / {human(total)}　"
                        f"{read_total * 100 // total}%　{human(sp)}/s")
        dst.flush()
        os.fsync(dst.fileno())
    except Exception as e:
        _save_sidecar(sc, letter, total, read_total)
        log(f"制作中断：{e}（已写部分保留，可续做）")
        return False

    try:
        os.remove(sc)
    except OSError:
        pass
    size = os.path.getsize(out_path)
    log(f"镜像完成：{out_path}　大小 {human(size)}　读错误 {err} 次")
    return True


def _save_sidecar(path, letter, total, done):
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"letter": letter, "total": total, "done": done,
                       "ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}, f)
    except OSError:
        pass


# ══════════════════════════════════════════════════════════
#  JPEG 结构解析（不依赖第三方库，纯看字节）
# ══════════════════════════════════════════════════════════

def u16(b, i):
    return (b[i] << 8) | b[i + 1]


def jpeg_dims(mm, start, hard_end):
    """
    从 SOI 开始走段，取出宽高。
    只走到 SOS 之前（后面是压缩数据，不再解析），返回 (w, h) 或 None。
    """
    i = start + 2
    w = h = 0
    segs = 0
    while i + 4 <= hard_end and segs < 64:
        if mm[i] != 0xFF:
            return None
        m = mm[i + 1]
        if m == 0xD9:
            break
        if m == 0x01 or 0xD0 <= m <= 0xD8:
            i += 2
            continue
        ln = u16(mm, i + 2)
        if ln < 2 or i + 2 + ln > hard_end:
            return None
        if 0xC0 <= m <= 0xCF and m not in (0xC4, 0xC8, 0xCC):
            if i + 9 > hard_end:
                return None
            h = u16(mm, i + 5)
            w = u16(mm, i + 7)
        if m == 0xDA:          # 进了压缩数据，宽高拿到了就够了
            break
        i += 2 + ln
        segs += 1
    if w <= 0 or h <= 0:
        return None
    return w, h


def jpeg_quality_ok(w, h):
    """太小的碎片不要（视频帧、缩略图、坏块）"""
    return w >= 320 and h >= 240 and w * h >= 100000


def scan_jpegs(mm, size, out_dir, log, set_progress, stop, min_w=320, min_h=240,
               skip_known=None):
    """
    裸扫镜像：找 SOI，配 EOI，验结构，导出 .jpg。
    skip_known 给一个已恢复目录，长度相同的就视为同一张，不重复落盘。
    返回 (导出数, 总字节, 起点列表)
    """
    pos = 0
    n = 0
    skipped = 0
    total_bytes = 0
    skip_len = set()
    if skip_known:
        for dirpath, _dn, fns in os.walk(skip_known):
            for fn in fns:
                try:
                    skip_len.add(os.path.getsize(os.path.join(dirpath, fn)))
                except OSError:
                    pass
        if skip_len:
            log(f"目录里已经取回 {len(skip_len)} 个不同大小，残片扫描会自动避开它们。")
    soi = b"\xff\xd8\xff"
    eoi = b"\xff\xd9"
    last_log = time.time()
    while pos < size - 4:
        if stop.is_set():
            break
        p = mm.find(soi, pos)
        if p < 0:
            break
        e = mm.find(eoi, p + 3)
        if e < 0:
            break
        end = e + 2
        dims = jpeg_dims(mm, p, end)
        if dims and dims[0] >= min_w and dims[1] >= min_h and jpeg_quality_ok(*dims):
            data = mm[p:end]
            if len(data) in skip_len:
                skipped += 1
                pos = end
                set_progress(pos, size)
                continue
            name = os.path.join(out_dir, f"IMG_{n + 1:06d}.jpg")
            with open(name, "wb") as f:
                f.write(data)
            n += 1
            total_bytes += len(data)
            pos = end
        else:
            pos = p + 3
        set_progress(pos, size)
        if time.time() - last_log > 2:
            last_log = time.time()
            log(f"已扫描 {human(pos)} / {human(size)}（{pos * 100 // max(1, size)}%）"
                f"　已取回 {n} 张")
    log(f"扫描结束：取回 {n} 张 JPG，共 {human(total_bytes)}"
        + (f"，与目录重复跳过 {skipped} 张" if skipped else ""))
    return n, total_bytes


# ══════════════════════════════════════════════════════════
#  AVI 结构解析 + 整段取回
# ══════════════════════════════════════════════════════════

def avi_is_intact(mm, p, total):
    """看这段 RIFF 里有没有 movi 列表和至少一个数据块"""
    hdr_end = min(p + total, p + 8 * 1024 * 1024)
    movi = mm.find(b"movi", p + 12, hdr_end)
    if movi < 0:
        return False
    for tag in (b"00dc", b"01dc", b"00db", b"01db"):
        if mm.find(tag, movi, min(p + total, movi + 16 * 1024 * 1024)) >= 0:
            return True
    return False


def scan_avis(mm, size, out_dir, log, set_progress, stop, min_size=64 * 1024):
    """裸扫镜像：按 RIFF/AVI 头部的长度字段整段取回，返回 (数量, 字节)"""
    pos = 0
    n = 0
    total_bytes = 0
    last_log = time.time()
    while pos < size - 12:
        if stop.is_set():
            break
        p = mm.find(b"RIFF", pos)
        if p < 0:
            break
        if p + 12 > size or mm[p + 8:p + 12] != b"AVI ":
            pos = p + 4
            continue
        declared = struct.unpack("<I", mm[p + 4:p + 8])[0]
        total = declared + 8
        if total < min_size or p + total > size:
            pos = p + 4
            continue
        if not avi_is_intact(mm, p, total):
            pos = p + 4
            continue
        data = mm[p:p + total]
        name = os.path.join(out_dir, f"VID_{n + 1:05d}.avi")
        with open(name, "wb") as f:
            f.write(data)
        n += 1
        total_bytes += len(data)
        pos = p + total
        set_progress(pos, size)
        if time.time() - last_log > 2:
            last_log = time.time()
            log(f"已扫描 {human(pos)} / {human(size)}　已取回 {n} 个视频")
    log(f"扫描结束：取回 {n} 个 AVI，共 {human(total_bytes)}")
    return n, total_bytes


# ══════════════════════════════════════════════════════════
#  模块四：照片筛选（两套标准）
# ══════════════════════════════════════════════════════════

def read_jpg_dims(path):
    """读文件头拿宽高，读不到返回 (0, 0)"""
    try:
        with open(path, "rb") as f:
            head = f.read(65536)
    except OSError:
        return 0, 0
    if head[:2] != b"\xff\xd8":
        return 0, 0
    i = 2
    segs = 0
    while i + 4 <= len(head) and segs < 64:
        if head[i] != 0xFF:
            return 0, 0
        m = head[i + 1]
        if m == 0x01 or 0xD0 <= m <= 0xD8:
            i += 2
            continue
        if m == 0xD9:
            return 0, 0
        ln = (head[i + 2] << 8) | head[i + 3]
        if ln < 2:
            return 0, 0
        if 0xC0 <= m <= 0xCF and m not in (0xC4, 0xC8, 0xCC) and i + 9 <= len(head):
            h = (head[i + 5] << 8) | head[i + 6]
            w = (head[i + 7] << 8) | head[i + 8]
            return w, h
        if m == 0xDA:
            return 0, 0
        i += 2 + ln
        segs += 1
    return 0, 0


def filter_photos(src_dir, out_dir, preset_key, log, set_progress, stop, deep=False):
    """
    按标准挑照片并复制到 out_dir（不动源文件）。
    返回 (挑出数量, 挑出字节, 检查数量)
    """
    p = PRESETS[preset_key]
    files = []
    for dirpath, dirnames, filenames in os.walk(src_dir):
        for fn in filenames:
            if os.path.splitext(fn)[1].lower() in (".jpg", ".jpeg"):
                files.append(os.path.join(dirpath, fn))
    files.sort()
    total = len(files)
    log(f"筛选开始：待检查 {total} 张，标准「{p['name']}」{p['desc']}")

    kept = 0
    kept_bytes = 0
    checked = 0
    t0 = time.time()
    for i, path in enumerate(files, 1):
        if stop.is_set():
            log("已停止筛选，已复制的文件保留。")
            break
        checked += 1
        try:
            size = os.path.getsize(path)
        except OSError:
            continue
        w, h = read_jpg_dims(path)
        ok = (w >= p["w"] and h >= p["h"]) or size >= p["size"]
        if ok and deep:
            ok = pil_ok(path)
        if ok:
            name = os.path.basename(path)
            dst = os.path.join(out_dir, name)
            if os.path.exists(dst):
                base, ext = os.path.splitext(name)
                dst = os.path.join(out_dir, f"{base}_{kept + 1}{ext}")
            try:
                shutil.copy2(path, dst)
                kept += 1
                kept_bytes += size
            except OSError as e:
                log(f"复制失败：{name}（{e}）")
        set_progress(i, total)
        if time.time() - t0 > 4000:  # 只用来防止时间戳漂移，无实义
            t0 = time.time()
        if i % 200 == 0:
            log(f"已检查 {i}/{total}　挑出 {kept} 张")

    log(f"筛选结束：检查 {checked} 张，挑出 {kept} 张，共 {human(kept_bytes)}")
    return kept, kept_bytes, checked


def pil_ok(path):
    """深度校验：真的解码一遍（有 Pillow 才做）"""
    import warnings
    warnings.filterwarnings("ignore")
    try:
        from PIL import Image, ImageFile
    except Exception:
        return True
    try:
        ImageFile.LOAD_TRUNCATED_IMAGES = False
        with Image.open(path) as im:
            im.verify()
        with Image.open(path) as im:
            im.load()
        return True
    except Exception:
        return False


def has_pil():
    try:
        import PIL  # noqa: F401
        return True
    except Exception:
        return False


HAS_PIL = has_pil()


def count_jpg(folder):
    n = 0
    for dirpath, _dn, fns in os.walk(folder):
        for fn in fns:
            if os.path.splitext(fn)[1].lower() in (".jpg", ".jpeg", ".jpe", ".jfif"):
                n += 1
    return n


# ══════════════════════════════════════════════════════════
#  任务调度（线程 + 队列）
# ══════════════════════════════════════════════════════════

class Job:
    def __init__(self, name):
        self.name = name
        self.stop = threading.Event()
        self.thread = None


def open_mm(path):
    f = open(path, "rb")
    mm = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
    return f, mm


# ══════════════════════════════════════════════════════════
#  界面
# ══════════════════════════════════════════════════════════


# ══════════════════════════════════════════════════════════
#  主题（步骤条布局，深浅两套）
# ══════════════════════════════════════════════════════════

THEMES = {
    "dark": dict(
        bg="#0a0d12", panel="#0f141b", card="#141a22", card2="#182028",
        line="#1f2833", line2="#2b3745", track="#22303f",
        txt="#eaf1f8", sub="#8894a4", dim="#596674",
        acc="#3fb0ff", acc_txt="#04121d", acc_dim="#5f9dc4",
        ok="#2fd39b", warn="#ffb454", bad="#ff7070",
        stop_bg="#241418", stop_fg="#c98d99",
    ),
    "light": dict(
        bg="#eef1f5", panel="#f7f9fb", card="#ffffff", card2="#f7f9fb",
        line="#dde3ea", line2="#c9d3de", track="#dfe6ef",
        txt="#1b2430", sub="#5d6a7a", dim="#8492a1",
        acc="#1f6feb", acc_txt="#ffffff", acc_dim="#1f6feb",
        ok="#0f9d58", warn="#c77700", bad="#d92d20",
        stop_bg="#fdf3f2", stop_fg="#b3261e",
    ),
}

STEP_ORDER = ("mirror", "jpg", "avi", "filter", "browse")

STEP_LABELS = {"mirror": "镜像", "jpg": "扫描", "avi": "视频",
               "filter": "筛选", "browse": "浏览"}

STEPS = {
    "mirror": dict(
        k="01 / IMAGE", t="制作存储卡镜像",
        d="按扇区只读克隆整张卡。开始前会抽样读一遍看这卡还有没有得救，中途停了下次接着做。",
        btn="体检并开始镜像", hint="中途停下会自动记住进度",
        sl="来源", dl="输出",
    ),
    "jpg": dict(
        k="02 / SCAN", t="恢复照片（目录 + 裸扫）",
        d="先按 FAT 目录取回，保住原文件名 DSC_0421 和拍摄日期；再裸扫没进目录的残片。",
        btn="开始恢复照片", hint="两个目录都会生成，按月份分组",
        sl="镜像", dl="输出",
    ),
    "avi": dict(
        k="03 / VIDEO", t="恢复视频（AVI + MP4）",
        d="AVI 按 RIFF 长度整段取回；MP4/MOV 顺 box 走，带上 moov 索引，取回就能播。",
        btn="开始恢复视频", hint="无索引的老视频用 VLC 播",
        sl="镜像", dl="输出",
    ),
    "filter": dict(
        k="04 / FILTER", t="照片筛选",
        d="按两套阈值挑出能用的照片，复制到新目录，源文件不动。",
        btn="按严格标准筛选", hint="严格 1600×1200 或 1MB 起",
        sl="图片", dl="输出",
    ),
    "browse": dict(
        k="05 / PICK", t="浏览与勾选",
        d="缩略图铺开，重复的自动标出来，点一下取消不要的，只把勾上的导出去。",
        btn="打开浏览窗口", hint="一页 40 张，翻页看",
        sl="图片", dl="导出到",
    ),
}


class App:
    def __init__(self, root):
        self.root = root
        self.cfg = load_cfg()
        self.job = None
        self.q = queue.Queue()
        self.step = "mirror"
        self.done_steps = set()
        self.stats = {"cap": "—", "jpg": "0", "avi": "0", "filter": "0"}
        self.history = []          # (文本, tag) 日志历史，切主题后回填
        self.pval = 0.0
        self.sel = {"mirror_src": None, "mirror_dst": "", "jpg_src": "", "jpg_dst": "",
                    "avi_src": "", "avi_dst": "", "filter_src": "", "filter_dst": "",
                    "browse_src": "", "browse_dst": ""}
        th = self.cfg.get("theme", "dark")
        self.theme = th if th in THEMES else "dark"
        self.T = THEMES[self.theme]
        self.BG, self.PANEL, self.TEXT, self.ACC = (self.T["bg"], self.T["panel"],
                                                    self.T["txt"], self.T["acc"])

        root.title(f"{APP} — {TAGLINE}")
        root.geometry("820x620")
        root.minsize(760, 580)
        try:
            ico = os.path.join(getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__))),
                               "quiddre_fetch.ico")
            if os.path.exists(ico):
                root.iconbitmap(ico)
        except Exception:
            pass

        self.build()
        self.root.after(120, self.poll)

    # ── 主题与重建 ──
    def apply_theme(self):
        self.T = THEMES[self.theme]
        self.BG, self.PANEL, self.TEXT, self.ACC = (self.T["bg"], self.T["panel"],
                                                    self.T["txt"], self.T["acc"])

    def rebuild(self):
        self.apply_theme()
        for w in self.root.winfo_children():
            w.destroy()
        self.build()

    def toggle_theme(self):
        if self.job:
            messagebox.showinfo(APP, "任务跑着的时候别换皮肤，等它结束。")
            return
        self.theme = "light" if self.theme == "dark" else "dark"
        self.cfg["theme"] = self.theme
        save_cfg(self.cfg)
        self.rebuild()

    # ── 界面 ──
    def build(self):
        T = self.T
        self.root.configure(bg=T["bg"])
        F = ("Microsoft YaHei UI", 9)
        FB = ("Microsoft YaHei UI", 9, "bold")
        self.lock_widgets = []

        # 顶栏
        head = tk.Frame(self.root, bg=T["bg"], height=50)
        head.pack(fill="x", padx=14)
        head.pack_propagate(False)
        self.img_brand = None
        png = os.path.join(getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__))),
                           "quiddre_fetch_48.png")
        if os.path.exists(png):
            try:
                self.img_brand = tk.PhotoImage(file=png)
                tk.Label(head, image=self.img_brand, bg=T["bg"]).pack(side="left", pady=12)
            except Exception:
                pass
        tk.Label(head, text=APP, bg=T["bg"], fg=T["txt"],
                 font=("Segoe UI", 13, "bold")).pack(side="left", padx=(9, 6))
        tk.Label(head, text="存储卡数据取回", bg=T["bg"], fg=T["dim"],
                 font=("Microsoft YaHei UI", 8)).pack(side="left", pady=(4, 0))

        b_about = tk.Button(head, text="关于", font=F, bg=T["bg"], fg=T["sub"],
                            bd=0, activebackground=T["panel"], activeforeground=T["txt"],
                            highlightthickness=0, cursor="hand2", command=self.about)
        b_about.pack(side="right", padx=(6, 0), pady=12)
        self.lock_widgets.append(b_about)
        b_theme = tk.Button(head, text=("浅色" if self.theme == "dark" else "深色"), font=F,
                            bg=T["bg"], fg=T["sub"], bd=0, activebackground=T["panel"],
                            activeforeground=T["txt"], highlightthickness=0, cursor="hand2",
                            command=self.toggle_theme)
        b_theme.pack(side="right", padx=(6, 0), pady=12)
        self.lock_widgets.append(b_theme)
        b_chain = tk.Button(head, text="连跑四步", font=F, bg=T["bg"], fg=T["acc"],
                            bd=0, activebackground=T["panel"], activeforeground=T["acc"],
                            highlightthickness=0, cursor="hand2", command=self.run_chain)
        b_chain.pack(side="right", padx=(10, 0), pady=12)
        self.lock_widgets.append(b_chain)
        # 只读徽标
        ro = tk.Frame(head, bg=T["panel"], highlightthickness=1, highlightbackground=T["line"])
        ro.pack(side="right", padx=(0, 6), pady=13)
        tk.Label(ro, text="只读 · 不写卡", bg=T["panel"], fg=T["acc"],
                 font=("Microsoft YaHei UI", 8)).pack(padx=8, pady=1)

        # 步骤条
        self.cv = tk.Canvas(self.root, height=62, bg=T["bg"], highlightthickness=0, bd=0)
        self.cv.pack(fill="x", padx=14)
        self.cv.bind("<Configure>", lambda e: self.draw_steps())
        self.cv.bind("<Button-1>", self.on_canvas_click)
        self.step_xs = []

        # 主区
        main = tk.Frame(self.root, bg=T["bg"])
        main.pack(fill="x", padx=14, pady=(6, 0))
        main.columnconfigure(0, weight=132, uniform="c")
        main.columnconfigure(1, weight=100, uniform="c")
        main.rowconfigure(0, weight=1)

        left = tk.Frame(main, bg=T["card"], highlightthickness=1, highlightbackground=T["line"])
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 5))
        right = tk.Frame(main, bg=T["bg"])
        right.grid(row=0, column=1, sticky="nsew", padx=(5, 0))

        # 左：当前任务面板
        box = tk.Frame(left, bg=T["card"])
        box.pack(fill="both", expand=True, padx=15, pady=13)
        inner = tk.Frame(box, bg=T["card"])
        inner.pack(fill="x", expand=True)
        self.lb_k = tk.Label(inner, text="", bg=T["card"], fg=T["dim"],
                             font=("Consolas", 8), anchor="w")
        self.lb_k.pack(fill="x")
        self.lb_t = tk.Label(inner, text="", bg=T["card"], fg=T["txt"],
                             font=("Microsoft YaHei UI", 13, "bold"), anchor="w")
        self.lb_t.pack(fill="x", pady=(4, 3))
        self.lb_d = tk.Label(inner, text="", bg=T["card"], fg=T["sub"], font=F,
                             anchor="w", justify="left", wraplength=430)
        self.lb_d.pack(fill="x")

        # 参数两行
        self.prow = []
        for i in range(2):
            r = tk.Frame(inner, bg=T["card"])
            r.pack(fill="x", pady=(9 if i == 0 else 6, 0))
            lab = tk.Label(r, text="", bg=T["card"], fg=T["dim"], font=F, width=6, anchor="w")
            lab.pack(side="left")
            val = tk.Label(r, text="", bg=T["panel"], fg=T["txt"], font=("Consolas", 8),
                           anchor="w", padx=7, pady=4, highlightthickness=1,
                           highlightbackground=T["line"])
            val.pack(side="left", fill="x", expand=True, padx=(0, 6))
            btn = tk.Button(r, text="选择", font=("Microsoft YaHei UI", 8),
                            bg=T["panel"], fg=T["sub"], bd=0, padx=8, pady=2,
                            activebackground=T["card2"], activeforeground=T["acc"],
                            highlightthickness=0, cursor="hand2",
                            command=lambda i=i: self.pick("src" if i == 0 else "dst"))
            btn.pack(side="left")
            self.lock_widgets.append(btn)
            self.prow.append((lab, val))

        # 主按钮 + 提示
        self.b_go = tk.Button(inner, text="", font=("Microsoft YaHei UI", 10, "bold"),
                              bg=T["acc"], fg=T["acc_txt"], bd=0, pady=6,
                              activebackground=T["acc"], activeforeground=T["acc_txt"],
                              highlightthickness=0, cursor="hand2", command=self.start)
        self.b_go.pack(fill="x", pady=(12, 5))
        self.lock_widgets.append(self.b_go)
        self.lb_hint = tk.Label(inner, text="", bg=T["card"], fg=T["dim"],
                                font=("Microsoft YaHei UI", 8), anchor="w")
        self.lb_hint.pack(fill="x")

        # 右：统计 + 进度
        right.rowconfigure(0, weight=1)
        right.rowconfigure(1, weight=1)
        right.columnconfigure(0, weight=1)
        right.columnconfigure(1, weight=1)
        self.lb_stat = {}
        cells = [("cap", "整卡容量", "GB"), ("jpg", "取回照片", "张"),
                 ("avi", "取回视频", "个"), ("filter", "已筛选", "张")]
        for i, (key, name, unit) in enumerate(cells):
            r, c = divmod(i, 2)
            cell = tk.Frame(right, bg=T["card"], highlightthickness=1,
                            highlightbackground=T["line"])
            cell.grid(row=r, column=c, sticky="nsew", padx=(0 if c == 0 else 4, 4 if c == 0 else 0),
                      pady=(0 if r == 0 else 4, 4 if r == 0 else 0))
            inner = tk.Frame(cell, bg=T["card"])
            inner.pack(fill="both", expand=True, padx=10, pady=7)
            tk.Label(inner, text=name, bg=T["card"], fg=T["dim"],
                     font=("Microsoft YaHei UI", 8), anchor="w").pack(fill="x")
            row = tk.Frame(inner, bg=T["card"])
            row.pack(fill="x", pady=(1, 0))
            big = tk.Label(row, text=self.stats[key], bg=T["card"], fg=T["txt"],
                           font=("Consolas", 15, "bold"))
            big.pack(side="left")
            tk.Label(row, text=unit, bg=T["card"], fg=T["dim"],
                     font=("Microsoft YaHei UI", 8)).pack(side="left", padx=(3, 0), pady=(4, 0))
            self.lb_stat[key] = big

        pbox = tk.Frame(right, bg=T["card"], highlightthickness=1, highlightbackground=T["line"])
        pbox.grid(row=2, column=0, columnspan=2, sticky="nsew", padx=0, pady=(4, 0))
        right.rowconfigure(2, weight=1, minsize=58)
        pin = tk.Frame(pbox, bg=T["card"])
        pin.pack(fill="both", expand=True, padx=10, pady=7)
        top = tk.Frame(pin, bg=T["card"])
        top.pack(fill="x")
        tk.Label(top, text="进度", bg=T["card"], fg=T["dim"],
                 font=("Microsoft YaHei UI", 8)).pack(side="left")
        self.lb_pct = tk.Label(top, text="0%", bg=T["card"], fg=T["acc"],
                               font=("Consolas", 9, "bold"))
        self.lb_pct.pack(side="right")
        self.lb_pname = tk.Label(pin, text="未开始", bg=T["card"], fg=T["dim"],
                                 font=("Microsoft YaHei UI", 8), anchor="w")
        self.lb_pname.pack(fill="x", pady=(3, 4))
        self.pbc = tk.Canvas(pin, height=8, bg=T["track"], highlightthickness=0, bd=0)
        self.pbc.pack(fill="x")
        self.pbc.bind("<Configure>", lambda e: self.draw_pb())

        # 日志
        lw = tk.Frame(self.root, bg=T["panel"], highlightthickness=1, highlightbackground=T["line"])
        lw.pack(fill="both", expand=True, padx=14, pady=(8, 0))
        lhead = tk.Frame(lw, bg=T["panel"])
        lhead.pack(fill="x", padx=10, pady=(5, 0))
        tk.Label(lhead, text="运行日志", bg=T["panel"], fg=T["dim"],
                 font=("Microsoft YaHei UI", 8)).pack(side="left")
        tk.Label(lhead, text="只读 · 不回写原卡", bg=T["panel"], fg=T["dim"],
                 font=("Consolas", 7)).pack(side="right")
        self.log = tk.Text(lw, height=7, bg=T["panel"], fg=T["sub"], font=("Consolas", 8),
                           bd=0, insertbackground=T["txt"], wrap="none",
                           highlightthickness=0, padx=10, pady=2)
        self.log.pack(fill="both", expand=True, padx=10, pady=(2, 6))
        self.log.tag_configure("time", foreground=T["dim"])
        self.log.tag_configure("warn", foreground=T["warn"])
        self.log.tag_configure("ok", foreground=T["ok"])
        self.log.tag_configure("err", foreground=T["bad"])
        self.log.tag_configure("txt", foreground=T["sub"])
        for text, tag in self.history:
            self._log_put(text, tag)
        if not self.history:
            self.log.insert("end", "就绪 · 只读访问，绝不回写原卡\n", "txt")
        self.log.configure(state="disabled")

        # 底栏
        foot = tk.Frame(self.root, bg=T["bg"], height=30)
        foot.pack(fill="x", padx=14, pady=(4, 0))
        foot.pack_propagate(False)
        self.lb_dot = tk.Label(foot, text="●", bg=T["bg"], fg=T["dim"],
                               font=("Microsoft YaHei UI", 7))
        self.lb_dot.pack(side="left", pady=8)
        self.lb_status = tk.Label(foot, text="空闲", bg=T["bg"], fg=T["sub"],
                                  font=("Microsoft YaHei UI", 9, "bold"))
        self.lb_status.pack(side="left", padx=(3, 8))
        tk.Label(foot, text="恢复结果一律存电脑硬盘", bg=T["bg"], fg=T["dim"],
                 font=("Microsoft YaHei UI", 8)).pack(side="left")
        self.b_stop = tk.Button(foot, text="停止", font=("Microsoft YaHei UI", 8),
                                bg=T["stop_bg"], fg=T["stop_fg"], bd=0, padx=14, pady=1,
                                activebackground=T["stop_bg"], activeforeground=T["stop_fg"],
                                highlightthickness=0, state="disabled", command=self.stop_job)
        self.b_stop.pack(side="right", pady=5)

        self.render_step()
        self.root.after(30, self.draw_steps)

    def draw_steps(self):
        T = self.T
        c = self.cv
        c.delete("all")
        w = c.winfo_width()
        if w < 100:
            w = 790
        pad = 38
        n = len(STEP_ORDER)
        xs = [pad + i * (w - 2 * pad) / (n - 1) for i in range(n)]
        self.step_xs = xs
        y = 18
        cur = STEP_ORDER.index(self.step)
        for i in range(n - 1):
            col = T["acc"] if i < cur else T["line2"]
            c.create_line(xs[i] + 12, y, xs[i + 1] - 12, y, fill=col, width=1)

        for i, key in enumerate(STEP_ORDER):
            st = STEPS[key]
            if i == cur:
                fill, outline, fg, bold = T["acc"], T["acc"], T["acc_txt"], True
                lab_fg = T["txt"]
                txt = str(i + 1)
            elif key in self.done_steps:
                fill, outline, fg, bold = T["card"], T["ok"], T["ok"], False
                lab_fg = T["sub"]
                txt = "✓"
            else:
                fill, outline, fg, bold = T["panel"], T["line2"], T["dim"], False
                lab_fg = T["dim"]
                txt = str(i + 1)
            c.create_oval(xs[i] - 11, y - 11, xs[i] + 11, y + 11,
                          fill=fill, outline=outline, width=1, tags=f"s{i}")
            c.create_text(xs[i], y, text=txt, fill=fg, tags=f"s{i}",
                          font=("Consolas", 9, "bold" if bold else "normal"))
            name = STEP_LABELS[key]
            c.create_text(xs[i], y + 24, text=name, fill=lab_fg, tags=f"s{i}",
                          font=("Microsoft YaHei UI", 8, "bold" if bold else "normal"))

    def on_canvas_click(self, ev):
        if self.job:
            return
        for i, x in enumerate(self.step_xs):
            if abs(ev.x - x) < 42:
                self.go_step(STEP_ORDER[i])
                return

    def go_step(self, key):
        if self.job or key == self.step:
            return
        self.step = key
        self.render_step()
        self.draw_steps()

    def render_step(self):
        T = self.T
        st = STEPS[self.step]
        self.lb_k.config(text=st["k"])
        self.lb_t.config(text=st["t"])
        self.lb_d.config(text=st["d"])
        self.lb_hint.config(text=st["hint"])
        self.b_go.config(text=st["btn"])
        self.prow[0][0].config(text=st["sl"])
        self.prow[1][0].config(text=st["dl"])
        src, dst = self.paths()
        self.prow[0][1].config(text=self.short(src, 46))
        self.prow[1][1].config(text=self.short(dst, 46))

    def paths(self):
        s = self.step
        if s == "mirror":
            d = self.sel["mirror_src"]
            src = f"{d['letter']}:  {d['label'] or '可移动盘'}  {human(d['total'])}  {d['fs'] or 'RAW'}" if d else ""
            return src, self.sel["mirror_dst"]
        if s == "jpg":
            return self.sel["jpg_src"], self.sel["jpg_dst"]
        if s == "avi":
            return self.sel["avi_src"], self.sel["avi_dst"]
        if s == "browse":
            return self.sel["browse_src"], self.sel["browse_dst"]
        return self.sel["filter_src"], self.sel["filter_dst"]

    @staticmethod
    def short(s, n):
        if not s:
            return "未选择 · 点「选择」或直接开始"
        return s if len(s) <= n else "…" + s[-n:]

    # ── 选择路径 ──
    def pick(self, which):
        if self.job:
            return
        s = self.step
        key = f"{s}_{which}"
        if s == "mirror" and which == "src":
            d = self.ask_drive()
            if d:
                self.sel["mirror_src"] = d
        elif which == "src":
            if s in ("jpg", "avi"):
                p = filedialog.askopenfilename(title="选镜像文件（.img）",
                                               initialdir=self.cfg.get("img_dir") or "D:\\",
                                               filetypes=[("镜像文件", "*.img"), ("全部文件", "*.*")])
            elif s == "browse":
                p = filedialog.askdirectory(title="要浏览的图片文件夹",
                                            initialdir=self.sel["filter_dst"]
                                            or self.cfg.get("filter_src") or "D:\\")
            else:
                p = filedialog.askdirectory(title="要筛选的文件夹",
                                            initialdir=self.cfg.get("filter_src") or "D:\\")
            if p:
                self.sel[key] = p
                if s in ("jpg", "avi"):
                    self.cfg["img_dir"] = os.path.dirname(p)
                if s == "filter":
                    self.cfg["filter_src"] = p
                if s == "browse":
                    self.cfg["browse_src"] = p
                save_cfg(self.cfg)
        else:
            if s == "mirror":
                p = filedialog.asksaveasfilename(
                    title="镜像保存到", initialdir=self.cfg.get("img_dir") or "D:\\",
                    initialfile="card.img", defaultextension=".img",
                    filetypes=[("镜像文件", "*.img")])
            else:
                p = filedialog.askdirectory(title="输出文件夹",
                                            initialdir=(self.cfg.get("browse_dst")
                                                        or self.cfg.get("out_dir") or "D:\\"))
            if p:
                self.sel[key] = p
                if s == "mirror":
                    self.cfg["img_dir"] = os.path.dirname(p)
                elif s == "browse":
                    self.cfg["browse_dst"] = p
                else:
                    self.cfg["out_dir"] = p
                save_cfg(self.cfg)
        self.render_step()

    def draw_pb(self):
        c = self.pbc
        c.delete("all")
        w = c.winfo_width() or 300
        h = 8
        c.create_rectangle(0, 0, w, h, fill=self.T["track"], outline="")
        if self.pval > 0:
            c.create_rectangle(0, 0, max(2.0, w * self.pval / 100.0), h,
                               fill=self.T["acc"], outline="")

    # ── 日志与进度（线程安全）──
    @staticmethod
    def _tag_of(text):
        if any(k in text for k in ("出错", "失败", "错误", "Exception")):
            return "err"
        if any(k in text for k in ("坏块", "跳过", "收手", "停止")):
            return "warn"
        if any(k in text for k in ("完成", "下一步", "结束", "就绪")):
            return "ok"
        return "txt"

    def _log_put(self, text, tag="txt"):
        self.log.configure(state="normal")
        self.log.insert("end", f"[{datetime.datetime.now():%H:%M:%S}] ", "time")
        self.log.insert("end", text + "\n", tag)
        self.log.see("end")
        self.log.configure(state="disabled")

    def logln(self, text):
        self.q.put(("log", text))

    def set_progress(self, cur, total):
        self.q.put(("progress", cur, total))

    def set_status(self, text):
        self.q.put(("status", text))

    def set_stat(self, key, text):
        self.q.put(("stat", key, text))

    def poll(self):
        try:
            while True:
                msg = self.q.get_nowait()
                if msg[0] == "log":
                    text = msg[1]
                    tag = self._tag_of(text)
                    self._log_put(text, tag)
                    self.history.append((text, tag))
                    if len(self.history) > 400:
                        del self.history[:100]
                elif msg[0] == "progress":
                    cur, total = msg[1], msg[2]
                    if total > 0:
                        self.pval = min(100.0, cur * 100.0 / total)
                        self.lb_pct.config(text=f"{int(self.pval)}%")
                        self.draw_pb()
                elif msg[0] == "status":
                    self.lb_status.config(text=msg[1])
                    self.lb_pname.config(text=msg[1])
                elif msg[0] == "stat":
                    key, val = msg[1], msg[2]
                    self.stats[key] = val
                    if key in self.lb_stat:
                        self.lb_stat[key].config(text=val)
                elif msg[0] == "done":
                    self.job = None
                    for b in self.lock_widgets:
                        try:
                            b.config(state="normal")
                        except Exception:
                            pass
                    self.b_stop.config(state="disabled")
                    self.lb_status.config(text="空闲", fg=self.T["sub"])
                    self.lb_dot.config(fg=self.T["dim"])
                    self.pval = 0.0
                    self.draw_pb()
                    self.lb_pct.config(text="0%")
                    self.draw_steps()
        except queue.Empty:
            pass
        self.root.after(120, self.poll)

    # ── 任务框架 ──
    def run_job(self, name, fn, done_key=None):
        if self.job:
            messagebox.showinfo(APP, "现在有任务在跑，先等它结束或点停止。")
            return None
        self.job = Job(name)
        for b in self.lock_widgets:
            try:
                b.config(state="disabled")
            except Exception:
                pass
        self.b_stop.config(state="normal")
        self.lb_status.config(text=name, fg=self.T["acc"])
        self.lb_dot.config(fg=self.T["acc"])
        self.lb_pname.config(text=name)
        self.pval = 0.0
        self.draw_pb()
        self.lb_pct.config(text="0%")

        def wrapper():
            try:
                fn(self.job)
            except Exception as e:
                self.logln(f"任务出错：{type(e).__name__}: {e}")
            finally:
                if done_key and not self.job.stop.is_set():
                    self.done_steps.add(done_key)
                self.q.put(("done",))

        self.job.thread = threading.Thread(target=wrapper, daemon=True)
        self.job.thread.start()
        return self.job

    def stop_job(self):
        if self.job:
            self.job.stop.set()
            self.logln("收到停止指令，正在收手……")

    def report(self, folder, title, heads, rows=None, tail_lines=None):
        """往输出目录里落一份 txt 报告，给客户留凭据"""
        try:
            os.makedirs(folder, exist_ok=True)
            name = f"Quiddre_Fetch_{title}_{datetime.datetime.now():%Y%m%d_%H%M}.txt"
            p = os.path.join(folder, name)
            ok = RC.write_report(p, f"{APP} {VER} — {title}", heads, rows, tail_lines)
            if ok:
                self.logln(f"报告已存：{name}")
            return p
        except Exception as e:
            self.logln(f"报告没写成：{e}")
            return ""

    def start(self):
        if self.job:
            return
        {"mirror": self.run_mirror, "jpg": self.run_jpg, "avi": self.run_avi,
         "filter": self.run_filter, "browse": self.open_browser}[self.step]()

    # ── ① 制作镜像 ──
    def run_mirror(self):
        if not is_admin():
            if not messagebox.askyesno(APP, "制作镜像要读物理盘，需要管理员权限。\n"
                                            "建议关掉后用「以管理员身份运行」打开本程序。\n\n"
                                            "现在仍要试一下吗？"):
                return
        d = self.sel["mirror_src"]
        if not d:
            d = self.ask_drive()
            if not d:
                return
            self.sel["mirror_src"] = d
            self.render_step()
        letter = d["letter"]
        path = self.sel["mirror_dst"]
        if not path:
            path = filedialog.asksaveasfilename(
                title=f"镜像保存到（{letter}:　{d['fs'] or 'RAW'}　{human(d['total'])}）",
                initialdir=self.cfg.get("img_dir") or "D:\\",
                initialfile=f"card_{letter}.img",
                defaultextension=".img", filetypes=[("镜像文件", "*.img")])
            if not path:
                return
            self.sel["mirror_dst"] = path
            self.render_step()
        if os.path.exists(path):
            if not messagebox.askyesno(APP, "这个文件已存在，覆盖吗？"):
                return
        self.cfg["img_dir"] = os.path.dirname(path)
        save_cfg(self.cfg)
        self.set_stat("cap", f"{d['total'] / 1024 ** 3:.1f}")

        def work(job):
            self.logln(f"先给 {letter}: 做一次抽样体检，20 来段，几十秒。")
            h = RC.health_scan(f"\\\\.\\{letter}:", d["total"], self.logln, job.stop)
            ok = make_image(letter, path, self.logln, self.set_progress, job.stop)
            self.report(os.path.dirname(path), "镜像报告", [
                ("来源", f"{letter}:　{d['label'] or '可移动盘'}　{d['fs'] or 'RAW'}"),
                ("卡容量", human(d["total"])),
                ("镜像文件", path),
                ("镜像大小", human(os.path.getsize(path)) if os.path.exists(path) else "未完成"),
                ("健康抽样", f"读错 {h['bad']} / {h['ok'] + h['bad']} 段"),
                ("抽样速度", f"{human(h['speed'])}/s"),
            ], tail_lines=["镜像只读生成，原卡一个字节都没动。",
                            "恢复出来的东西请一律存在电脑硬盘，别存回原卡。"])
            if ok:
                self.logln("镜像做好了，下一步切到「扫描」，它会先按目录恢复再裸扫。")

        self.run_job(f"镜像 {letter}:", work, "mirror")

    def ask_drive(self):
        """弹个小窗让用户选卡"""
        T = self.T
        self.refresh_drives()
        if not self.drives:
            messagebox.showwarning(APP, "没找到可移动盘。\n"
                                       "把卡插进读卡器，等电脑认出来（资源管理器能看到盘符）再试。")
            return None
        win = tk.Toplevel(self.root)
        win.title("选哪张卡")
        win.geometry("460x260")
        win.configure(bg=T["bg"])
        win.transient(self.root)
        win.grab_set()
        tk.Label(win, text="选要制作镜像的卡（只读克隆，不会动卡里的东西）",
                 bg=T["bg"], fg=T["txt"], font=("Microsoft YaHei UI", 9)).pack(pady=12)
        lb = tk.Listbox(win, font=("Microsoft YaHei UI", 9), height=6, bg=T["panel"],
                        fg=T["txt"], bd=0, selectbackground=T["acc"], activestyle="none")
        lb.pack(fill="both", expand=True, padx=16)
        for d in self.drives:
            name = f"{d['letter']}:　卷标 {d['label'] or '—'}　{d['fs'] or '—'}　{human(d['total'])}"
            lb.insert("end", name)
        if self.drives:
            lb.selection_set(0)
        res = {"v": None}

        def ok():
            sel = lb.curselection()
            if sel:
                res["v"] = self.drives[sel[0]]
            win.destroy()

        tk.Button(win, text="就是这个", font=("Microsoft YaHei UI", 10, "bold"),
                  bg=T["acc"], fg=T["acc_txt"], bd=0, width=12, command=ok).pack(pady=12)
        win.wait_window()
        return res["v"]

    def refresh_drives(self):
        self.drives = list_removable_drives()

    # ── ② 扫描 JPG ──
    def run_jpg(self):
        img = self.sel["jpg_src"]
        if not img:
            img = filedialog.askopenfilename(title="选镜像文件（.img）",
                                             initialdir=self.cfg.get("img_dir") or "D:\\",
                                             filetypes=[("镜像文件", "*.img"), ("全部文件", "*.*")])
            if not img:
                return
            self.sel["jpg_src"] = img
        out = self.sel["jpg_dst"]
        if not out:
            out = filedialog.askdirectory(title="取回的图片存到哪个文件夹",
                                          initialdir=self.cfg.get("out_dir") or "D:\\")
            if not out:
                return
            self.sel["jpg_dst"] = out
        dirname = os.path.join(out, f"Fetch_图片_{datetime.datetime.now():%Y%m%d_%H%M}")
        os.makedirs(dirname, exist_ok=True)
        self.cfg["out_dir"] = out
        self.cfg["img_dir"] = os.path.dirname(img)
        save_cfg(self.cfg)
        self.render_step()

        def work(job):
            size = os.path.getsize(img)
            self.logln(f"打开镜像：{img}（{human(size)}），全程只读")
            f, mm = open_mm(img)
            dir_named = os.path.join(dirname, "按目录_原文件名")
            dir_raw = os.path.join(dirname, "裸扫_残片")
            os.makedirs(dir_named, exist_ok=True)
            os.makedirs(dir_raw, exist_ok=True)
            fs_res = dict(n=0, bytes=0, failed=0, deleted=0, months=0)
            raw_n = raw_b = 0
            try:
                self.logln("—— 第一段：按目录项取回（能保住原文件名和日期）")
                try:
                    fs_res = RC.recover_fat(mm, size, dir_named, self.logln,
                                            self.set_progress, job.stop)
                except Exception as e:
                    self.logln(f"目录取回出错，跳过：{type(e).__name__}: {e}")
                if not job.stop.is_set():
                    self.logln("—— 第二段：裸扫残片（目录里已经没有的那些）")
                    raw_n, raw_b = scan_jpegs(mm, size, dir_raw, self.logln,
                                              self.set_progress, job.stop,
                                              min_w=320, min_h=240,
                                              skip_known=dir_named)
            finally:
                try:
                    mm.close()
                except Exception:
                    pass
                f.close()
            total_n = fs_res["n"] + raw_n
            self.set_stat("jpg", str(total_n))
            self.logln(f"完成。原文件名 {fs_res['n']} 张 + 残片 {raw_n} 张，共 {total_n} 张。")
            self.logln(f"按目录：{dir_named}")
            self.logln(f"残片　：{dir_raw}")
            self.report(dirname, "照片恢复报告", [
                ("镜像", img),
                ("镜像大小", human(size)),
                ("按目录取回", f"{fs_res['n']} 个文件 / {human(fs_res['bytes'])}"),
                ("其中已删", f"{fs_res['deleted']} 个"),
                ("按月份分组", f"{fs_res['months']} 组"),
                ("读不出的目录项", f"{fs_res['failed']} 个"),
                ("裸扫残片", f"{raw_n} 张 / {human(raw_b)}"),
                ("合计", f"{total_n} 张"),
            ], tail_lines=[
                "按目录取回的文件保留原始文件名和拍摄日期，已删的带「已删_」前缀。",
                "裸扫残片只有编号，日期取自文件系统，不代表真实拍摄时间。",
                "下一步可以到「浏览」里勾选，或先跑「筛选」按阈值过一遍。",
            ])

        self.run_job("恢复照片", work, "jpg")

    # ── ③ 提取 AVI ──
    def run_avi(self):
        img = self.sel["avi_src"]
        if not img:
            img = filedialog.askopenfilename(title="选镜像文件（.img）",
                                             initialdir=self.cfg.get("img_dir") or "D:\\",
                                             filetypes=[("镜像文件", "*.img"), ("全部文件", "*.*")])
            if not img:
                return
            self.sel["avi_src"] = img
        out = self.sel["avi_dst"]
        if not out:
            out = filedialog.askdirectory(title="取回的视频存到哪个文件夹",
                                          initialdir=self.cfg.get("out_dir") or "D:\\")
            if not out:
                return
            self.sel["avi_dst"] = out
        dirname = os.path.join(out, f"Fetch_视频_{datetime.datetime.now():%Y%m%d_%H%M}")
        os.makedirs(dirname, exist_ok=True)
        self.cfg["out_dir"] = out
        self.cfg["img_dir"] = os.path.dirname(img)
        save_cfg(self.cfg)
        self.render_step()

        def work(job):
            size = os.path.getsize(img)
            self.logln(f"打开镜像：{img}（{human(size)}），全程只读")
            f, mm = open_mm(img)
            dir_avi = os.path.join(dirname, "AVI")
            dir_mp4 = os.path.join(dirname, "MP4_MOV")
            os.makedirs(dir_avi, exist_ok=True)
            os.makedirs(dir_mp4, exist_ok=True)
            n_avi = b_avi = 0
            n_mp4 = b_mp4 = noidx = 0
            try:
                self.logln("—— 第一段：AVI（RIFF 长度整段取回）")
                n_avi, b_avi = scan_avis(mm, size, dir_avi, self.logln, self.set_progress,
                                         job.stop)
                if not job.stop.is_set():
                    self.logln("—— 第二段：MP4 / MOV（顺 box 走，带 moov 索引）")
                    n_mp4, b_mp4, noidx = RC.scan_mp4s(mm, size, dir_mp4, self.logln,
                                                       self.set_progress, job.stop)
            finally:
                try:
                    mm.close()
                except Exception:
                    pass
                f.close()
            self.set_stat("avi", str(n_avi + n_mp4))
            self.logln(f"完成。AVI {n_avi} 个 + MP4/MOV {n_mp4} 段，共 {n_avi + n_mp4} 个。")
            self.logln(f"AVI　：{dir_avi}")
            self.logln(f"MP4　：{dir_mp4}")
            self.report(dirname, "视频恢复报告", [
                ("镜像", img),
                ("AVI", f"{n_avi} 个 / {human(b_avi)}"),
                ("MP4/MOV", f"{n_mp4} 段 / {human(b_mp4)}"),
                ("其中无索引", f"{noidx} 段（可能播不了）"),
                ("合计", f"{n_avi + n_mp4} 个"),
            ], tail_lines=[
                "AVI 按 RIFF 声明长度整段取回，缺索引的老视频用 VLC 播。",
                "MP4/MOV 保留 moov，取回就能播；带「_无索引」后缀的很可能播不了。",
            ])

        self.run_job("恢复视频", work, "avi")

    # ── ④ 照片筛选 ──
    def run_filter(self):
        src = self.sel["filter_src"]
        if not src:
            src = filedialog.askdirectory(title="要筛选的文件夹（取回的图片目录）",
                                          initialdir=self.cfg.get("filter_src") or "D:\\")
            if not src:
                return
            self.sel["filter_src"] = src
        out = self.sel["filter_dst"]
        if not out:
            out = filedialog.askdirectory(title="挑出来的照片存到哪个文件夹",
                                          initialdir=self.cfg.get("filter_dst") or src)
            if not out:
                return
            self.sel["filter_dst"] = out
        preset = self.ask_preset()
        if not preset:
            return
        deep = bool(HAS_PIL)
        if deep:
            deep = messagebox.askyesno(APP, "要不要顺带逐张解码校验？\n"
                                            "更准，但几千张会慢一些。\n\n"
                                            "选「否」就只看宽高和文件大小，速度快。")
        dirname = os.path.join(out, f"Fetch_筛选_{preset}_{datetime.datetime.now():%Y%m%d_%H%M}")
        os.makedirs(dirname, exist_ok=True)
        self.cfg["filter_src"] = src
        self.cfg["filter_dst"] = out
        save_cfg(self.cfg)
        self.render_step()

        def work(job):
            n, b, checked = filter_photos(src, dirname, preset, self.logln,
                                          self.set_progress, job.stop, deep=deep)
            self.set_stat("filter", str(n))
            self.logln(f"完成。挑出来的照片在：{dirname}")
            self.logln("想再细挑一遍就切到「浏览」，缩略图铺开勾选。")
            self.report(dirname, "照片筛选报告", [
                ("来源", src),
                ("标准", f"{PRESETS[preset]['name']}　{PRESETS[preset]['desc']}"),
                ("逐张解码校验", "开" if deep else "关"),
                ("检查", f"{checked} 张"),
                ("挑出", f"{n} 张 / {human(b)}"),
            ], tail_lines=["筛选只复制，不动源目录里的任何文件。"])

        self.run_job("照片筛选", work, "filter")

    # ── ⑤ 浏览勾选 ──
    def open_browser(self):
        if self.job:
            return
        src = self.sel["browse_src"] or self.sel["filter_dst"] or self.cfg.get("browse_src")
        if not src or not os.path.isdir(src):
            src = filedialog.askdirectory(title="要浏览的图片文件夹",
                                          initialdir=self.cfg.get("filter_dst")
                                          or self.cfg.get("out_dir") or "D:\\")
            if not src:
                return
        self.sel["browse_src"] = src
        if self.cfg.get("browse_src") != src:
            self.cfg["browse_src"] = src
            save_cfg(self.cfg)
        self.render_step()
        BrowseWin(self, src, self.sel["browse_dst"] or self.cfg.get("browse_dst") or src)

    # ── 连跑四步 ──
    def run_chain(self):
        if self.job:
            messagebox.showinfo(APP, "现在有任务在跑，先等它结束或点停止。")
            return
        d = self.ask_drive()
        if not d:
            return
        letter = d["letter"]
        path = filedialog.asksaveasfilename(
            title=f"镜像保存到（{letter}:　{d['fs'] or 'RAW'}　{human(d['total'])}）",
            initialdir=self.cfg.get("img_dir") or "D:\\",
            initialfile=f"card_{letter}.img", defaultextension=".img",
            filetypes=[("镜像文件", "*.img")])
        if not path:
            return
        if os.path.exists(path) and not os.path.exists(sidecar_of(path)):
            if not messagebox.askyesno(APP, "这个镜像已存在且是完整的，覆盖吗？\n"
                                            "选「否」会退出连跑。\n\n"
                                            "（上次没做完的镜像这里不覆盖，会接着做。）"):
                return
        out = filedialog.askdirectory(title="恢复结果存到哪个文件夹",
                                      initialdir=self.cfg.get("out_dir") or "D:\\")
        if not out:
            return
        preset = self.ask_preset()
        if not preset:
            return
        deep = False
        if HAS_PIL:
            deep = messagebox.askyesno(APP, "筛选阶段要不要逐张解码校验？\n"
                                            "更准，但几千张会慢一些。")
        self.cfg["img_dir"] = os.path.dirname(path)
        self.cfg["out_dir"] = out
        save_cfg(self.cfg)
        self.sel["mirror_src"] = d
        self.sel["mirror_dst"] = path
        total = d["total"]

        def work(job):
            stamp = f"{datetime.datetime.now():%Y%m%d_%H%M}"
            self.logln("======== 连跑开始：镜像 → 照片 → 视频 → 筛选 ========")
            self.logln(f"这一趟：{letter}:　{d['fs'] or 'RAW'}　{human(total)}")
            h = RC.health_scan(f"\\\\.\\{letter}:", total, self.logln, job.stop)
            if job.stop.is_set():
                return
            self.set_stat("cap", f"{total / 1024 ** 3:.1f}")
            ok = make_image(letter, path, self.logln, self.set_progress, job.stop)
            if not ok or job.stop.is_set():
                self.logln("镜像没做完，后面几段先不跑。下次点开始会接着做。")
                return
            self.done_steps.add("mirror")
            self.draw_steps()
            size = os.path.getsize(path)

            jpg_dir = os.path.join(out, f"Fetch_图片_{stamp}")
            dir_named = os.path.join(jpg_dir, "按目录_原文件名")
            dir_raw = os.path.join(jpg_dir, "裸扫_残片")
            os.makedirs(dir_named, exist_ok=True)
            os.makedirs(dir_raw, exist_ok=True)
            fs_res = dict(n=0, bytes=0, failed=0, deleted=0, months=0)
            raw_n = raw_b = 0
            f, mm = open_mm(path)
            try:
                fs_res = RC.recover_fat(mm, size, dir_named, self.logln,
                                        self.set_progress, job.stop)
                if not job.stop.is_set():
                    raw_n, raw_b = scan_jpegs(mm, size, dir_raw, self.logln,
                                              self.set_progress, job.stop,
                                              skip_known=dir_named)
                self.set_stat("jpg", str(fs_res["n"] + raw_n))
                self.done_steps.add("jpg")
                self.draw_steps()
                if job.stop.is_set():
                    return
                vid_dir = os.path.join(out, f"Fetch_视频_{stamp}")
                dir_avi = os.path.join(vid_dir, "AVI")
                dir_mp4 = os.path.join(vid_dir, "MP4_MOV")
                os.makedirs(dir_avi, exist_ok=True)
                os.makedirs(dir_mp4, exist_ok=True)
                n_avi, b_avi = scan_avis(mm, size, dir_avi, self.logln,
                                         self.set_progress, job.stop)
                n_mp4 = b_mp4 = noidx = 0
                if not job.stop.is_set():
                    n_mp4, b_mp4, noidx = RC.scan_mp4s(mm, size, dir_mp4, self.logln,
                                                       self.set_progress, job.stop)
                self.set_stat("avi", str(n_avi + n_mp4))
                self.done_steps.add("avi")
                self.draw_steps()
            finally:
                try:
                    mm.close()
                except Exception:
                    pass
                f.close()

            if job.stop.is_set():
                return
            filt_dir = os.path.join(out, f"Fetch_筛选_{preset}_{stamp}")
            os.makedirs(filt_dir, exist_ok=True)
            filt_src = dir_named if count_jpg(dir_named) else dir_raw
            if filt_src == dir_raw:
                self.logln("目录里没取到照片，筛选改用裸扫的残片。")
            n_f, b_f, checked = filter_photos(filt_src, filt_dir, preset, self.logln,
                                              self.set_progress, job.stop, deep=deep)
            self.set_stat("filter", str(n_f))
            self.done_steps.add("filter")
            self.draw_steps()
            self.report(out, "整卡恢复报告", [
                ("来源", f"{letter}:　{d['label'] or '可移动盘'}　{d['fs'] or 'RAW'}"),
                ("卡容量", human(total)),
                ("健康抽样", f"读错 {h['bad']} / {h['ok'] + h['bad']} 段"),
                ("镜像", f"{path}（{human(size)}）"),
                ("按目录取回", f"{fs_res['n']} 个 / {human(fs_res['bytes'])}（已删 {fs_res['deleted']}）"),
                ("裸扫残片", f"{raw_n} 张 / {human(raw_b)}"),
                ("视频", f"AVI {n_avi} + MP4 {n_mp4}（无索引 {noidx}）"),
                ("筛选", f"{PRESETS[preset]['name']}，{n_f} 张 / {human(b_f)}（检查 {checked}）"),
            ], tail_lines=[
                "全程只读，原卡一个字节都没动。",
                f"照片目录：{jpg_dir}",
                f"视频目录：{vid_dir}",
                f"筛选结果：{filt_dir}",
                "要再细挑，切到「浏览」用缩略图勾选。",
            ])
            self.sel["browse_src"] = filt_dir
            self.logln("======== 连跑结束 ========")
            self.logln(f"照片在：{jpg_dir}")
            self.logln(f"视频在：{vid_dir}")
            self.logln(f"筛完的在：{filt_dir}")

        self.run_job("整卡连跑", work, "browse")

    def ask_preset(self):
        T = self.T
        win = tk.Toplevel(self.root)
        win.title("用哪套标准")
        win.geometry("440x230")
        win.configure(bg=T["bg"])
        win.transient(self.root)
        win.grab_set()
        res = {"v": None}
        var = tk.StringVar(value="strict")
        tk.Label(win, text="挑照片的标准", bg=T["bg"], fg=T["txt"],
                 font=("Microsoft YaHei UI", 11, "bold")).pack(pady=(14, 4))
        for k, p in PRESETS.items():
            tk.Radiobutton(win, text=f"{p['name']}　—　{p['desc']}", value=k, variable=var,
                           bg=T["bg"], fg=T["txt"], selectcolor=T["panel"],
                           activebackground=T["bg"], activeforeground=T["acc"],
                           font=("Microsoft YaHei UI", 9), anchor="w").pack(fill="x", padx=20, pady=4)

        def ok():
            res["v"] = var.get()
            win.destroy()

        tk.Button(win, text="就用这套", font=("Microsoft YaHei UI", 10, "bold"),
                  bg=T["acc"], fg=T["acc_txt"], bd=0, width=12, command=ok).pack(pady=12)
        win.wait_window()
        return res["v"]

    def about(self):
        messagebox.showinfo(
            f"{APP} {VER}",
            f"{APP} — {TAGLINE}\n\n"
            "① 镜像：先抽样体检，再只读克隆整张卡；停了能接着做\n"
            "② 照片：先按 FAT 目录取回（保住原文件名和拍摄日期），再裸扫残片\n"
            "③ 视频：AVI 按 RIFF 长度取回，MP4/MOV 顺 box 走带 moov 索引\n"
            "④ 筛选：严格 1600×1200/1MB　放宽 1024×768/300KB\n"
            "⑤ 浏览：缩略图铺开，重复自动标记，勾选后只导出要的\n\n"
            "右上角「连跑四步」：选一次卡和目录，四段自动跑完，出一份报告。\n"
            "全程只读，不往卡里写任何东西。\n"
            f"图像解码校验：{'可用' if HAS_PIL else '不可用（精简版）'}\n"
            f"当前皮肤：{'深色' if self.theme == 'dark' else '浅色'}（右上角可切）\n\n"
            "© 2026 Quiddre (LZM). All Rights Reserved.\n"
            "本软件为 Quiddre 生态系统的一部分，遵循开源协议，30年不闭源。")


# ══════════════════════════════════════════════════════════
#  结果浏览：缩略图勾选
# ══════════════════════════════════════════════════════════

class BrowseWin:
    COLS = 6
    ROWS = 4
    CW = 168
    CH = 140
    PER = COLS * ROWS

    def __init__(self, app, src, out_default):
        self.app = app
        self.T = app.T
        self.src = src
        self.out = out_default or src
        self.items = []
        self.cells = []
        self.photos = []
        self.page = 0
        self.sort_key = "name"
        self.only_big = tk.BooleanVar(value=False)
        self.hide_dup = tk.BooleanVar(value=False)

        self.win = tk.Toplevel(app.root)
        self.win.title(f"{APP} — 浏览与勾选")
        self.win.geometry("1100x780")
        self.win.minsize(900, 620)
        self.win.configure(bg=self.T["bg"])
        self.win.transient(app.root)

        self.load_items()
        self.build()
        self.render_page()

    # ── 读目录 ──
    def load_items(self):
        files = []
        for dirpath, _dn, fns in os.walk(self.src):
            for fn in fns:
                if os.path.splitext(fn)[1].lower() in (".jpg", ".jpeg", ".jpe", ".jfif"):
                    files.append(os.path.join(dirpath, fn))
        seen = {}
        for p in files:
            try:
                size = os.path.getsize(p)
                mt = os.path.getmtime(p)
            except OSError:
                continue
            w, h = read_jpg_dims(p)
            try:
                with open(p, "rb") as f:
                    md5 = hashlib.md5(f.read(32 * 1024)).hexdigest()
            except OSError:
                md5 = ""
            key = (size, md5)
            dup = key in seen
            seen.setdefault(key, p)
            self.items.append(dict(path=p, name=os.path.basename(p), size=size,
                                   mt=mt, w=w, h=h, sel=not dup, dup=dup,
                                   rel=os.path.relpath(os.path.dirname(p), self.src)))

    def build(self):
        T = self.T
        F = ("Microsoft YaHei UI", 9)
        head = tk.Frame(self.win, bg=T["bg"], height=64)
        head.pack(fill="x", padx=16, pady=(10, 0))
        head.pack_propagate(False)
        tk.Label(head, text="勾选要交付的照片", bg=T["bg"], fg=T["txt"],
                 font=("Microsoft YaHei UI", 12, "bold")).pack(side="left")
        self.lb_cnt = tk.Label(head, text="", bg=T["bg"], fg=T["sub"], font=F)
        self.lb_cnt.pack(side="left", padx=(12, 0), pady=(4, 0))

        tk.Label(head, text="排序", bg=T["bg"], fg=T["dim"],
                 font=("Microsoft YaHei UI", 8)).pack(side="left", padx=(18, 4), pady=(4, 0))
        self.cb_sort = ttk.Combobox(head, values=["文件名", "文件大小", "尺寸", "时间"],
                                    width=8, state="readonly", font=F)
        self.cb_sort.current(0)
        self.cb_sort.pack(side="left", pady=(2, 0))
        self.cb_sort.bind("<<ComboboxSelected>>", lambda e: self.reorder())

        for text, var in (("只看大图 ≥1MB", self.only_big), ("隐藏重复", self.hide_dup)):
            tk.Checkbutton(head, text=text, variable=var, bg=T["bg"], fg=T["sub"],
                           selectcolor=T["panel"], activebackground=T["bg"],
                           activeforeground=T["acc"], font=("Microsoft YaHei UI", 8),
                           highlightthickness=0,
                           command=self.reorder).pack(side="left", padx=(10, 0), pady=(2, 0))

        tk.Button(head, text="关闭", font=F, bg=T["bg"], fg=T["sub"], bd=0,
                  activebackground=T["panel"], activeforeground=T["txt"],
                  highlightthickness=0, command=self.win.destroy).pack(side="right", pady=(2, 0))

        body = tk.Frame(self.win, bg=T["bg"])

        foot = tk.Frame(self.win, bg=T["panel"], height=56, highlightthickness=1,
                        highlightbackground=T["line"])
        foot.pack(side="bottom", fill="x", padx=16, pady=(10, 14))
        foot.pack_propagate(False)

        body.pack(fill="both", expand=True, padx=16, pady=(8, 0))

        self.lb_sel = tk.Label(foot, text="", bg=T["panel"], fg=T["acc"],
                               font=("Microsoft YaHei UI", 9, "bold"))
        self.lb_sel.pack(side="left", padx=12)

        tk.Button(foot, text="全选", font=("Microsoft YaHei UI", 8), bg=T["panel"],
                  fg=T["sub"], bd=0, activebackground=T["card2"],
                  activeforeground=T["acc"], highlightthickness=0, padx=10,
                  command=lambda: self.set_all(True)).pack(side="left", padx=(10, 0))
        tk.Button(foot, text="全不选", font=("Microsoft YaHei UI", 8), bg=T["panel"],
                  fg=T["sub"], bd=0, activebackground=T["card2"],
                  activeforeground=T["acc"], highlightthickness=0, padx=10,
                  command=lambda: self.set_all(False)).pack(side="left", padx=(6, 0))
        tk.Button(foot, text="打开源目录", font=("Microsoft YaHei UI", 8), bg=T["panel"],
                  fg=T["sub"], bd=0, activebackground=T["card2"],
                  activeforeground=T["acc"], highlightthickness=0, padx=10,
                  command=lambda: self.open_dir(self.src)).pack(side="left", padx=(6, 0))
        if not HAS_PIL:
            tk.Label(foot, text="精简版不出缩略图，看图请用完整版；勾选照样能用",
                     bg=T["panel"], fg=T["dim"],
                     font=("Microsoft YaHei UI", 8)).pack(side="left", padx=(12, 0))

        tk.Button(foot, text="导出勾选的", font=("Microsoft YaHei UI", 9, "bold"),
                  bg=T["acc"], fg=T["acc_txt"], bd=0, padx=18, pady=2,
                  activebackground=T["acc"], activeforeground=T["acc_txt"],
                  highlightthickness=0, command=self.export).pack(side="right", padx=12)

        pager = tk.Frame(foot, bg=T["panel"])
        pager.pack(side="right", padx=(0, 18))
        tk.Button(pager, text="‹", font=("Consolas", 10), bg=T["panel"], fg=T["sub"],
                  bd=0, padx=8, activebackground=T["card2"], highlightthickness=0,
                  command=lambda: self.turn(-1)).pack(side="left")
        self.lb_page = tk.Label(pager, text="", bg=T["panel"], fg=T["sub"],
                                font=("Consolas", 9), width=10)
        self.lb_page.pack(side="left")
        tk.Button(pager, text="›", font=("Consolas", 10), bg=T["panel"], fg=T["sub"],
                  bd=0, padx=8, activebackground=T["card2"], highlightthickness=0,
                  command=lambda: self.turn(1)).pack(side="left")

        self.body = body

    # ── 排序与筛选 ──
    def visible_items(self):
        idx = self.cb_sort.current()
        items = self.items
        if self.only_big.get():
            items = [it for it in items if it["size"] >= 1024 * 1024]
        if self.hide_dup.get():
            items = [it for it in items if not it["dup"]]
        key = {0: lambda it: it["name"].lower(),
               1: lambda it: -it["size"],
               2: lambda it: -(it["w"] * it["h"]),
               3: lambda it: -it["mt"]}[idx]
        return sorted(items, key=key)

    def reorder(self):
        self.page = 0
        self.render_page()

    def set_all(self, on):
        for it in self.visible_items():
            it["sel"] = on
        self.render_page()

    def turn(self, d):
        total = self.page_count()
        self.page = max(0, min(total - 1, self.page + d))
        self.render_page()

    def page_count(self):
        n = len(self.visible_items())
        return max(1, (n + self.PER - 1) // self.PER)

    # ── 画一页 ──
    def render_page(self):
        T = self.T
        for w in self.body.winfo_children():
            w.destroy()
        self.cells = []
        self.photos = []
        items = self.visible_items()
        total = len(items)
        n = self.page_count()
        self.page = min(self.page, n - 1)
        chunk = items[self.page * self.PER:(self.page + 1) * self.PER]

        for c in range(self.COLS):
            self.body.columnconfigure(c, weight=1, uniform="b")

        for k, it in enumerate(chunk):
            r, c = divmod(k, self.COLS)
            cell = tk.Frame(self.body, bg=T["card"], highlightthickness=1,
                            highlightbackground=T["acc"] if it["sel"] else T["line"],
                            cursor="hand2")
            cell.grid(row=r, column=c, sticky="new",
                      padx=(0 if c == 0 else 4, 4 if c == 0 else 0),
                      pady=(0 if r == 0 else 4, 0))

            pic = tk.Label(cell, bg=T["panel"], bd=0, width=1, height=1)
            pic.pack(fill="x", padx=2, pady=(2, 0))
            nm = tk.Label(cell, text=self.trim(it["name"], 20), bg=T["card"],
                          fg=T["acc"] if it["sel"] else T["sub"],
                          font=("Consolas", 8), anchor="w")
            nm.pack(fill="x", padx=6, pady=(3, 0))
            meta = "重复 · " if it["dup"] else ""
            meta += f"{it['w']}×{it['h']} · {human(it['size'])}"
            mt = tk.Label(cell, text=meta, bg=T["card"], fg=T["dim"],
                          font=("Microsoft YaHei UI", 8), anchor="w")
            mt.pack(fill="x", padx=6, pady=(0, 3))

            for w in (cell, pic, nm, mt):
                w.bind("<Button-1>", lambda e, it=it: self.toggle(it))

            it["_cell"] = cell
            it["_pic"] = pic
            it["_nm"] = nm
            self.cells.append(it)
            self.paint_thumb(it)

        sel_n = sum(1 for it in self.items if it["sel"])
        dup_n = sum(1 for it in self.items if it["dup"])
        self.lb_cnt.config(text=f"共 {len(self.items)} 张　重复 {dup_n} 张　"
                                 f"当前列表 {total} 张" + ("（多文件夹）" if self.multi()
                                                          else ""))
        self.lb_page.config(text=f"{self.page + 1} / {n}")
        self.lb_sel.config(text=f"已勾选 {sel_n} 张")

    def multi(self):
        return len({it["rel"] for it in self.items}) > 1

    @staticmethod
    def trim(s, n):
        return s if len(s) <= n else s[:n - 1] + "…"

    def paint_thumb(self, it):
        ph = None
        if HAS_PIL:
            try:
                from PIL import Image, ImageTk
                with Image.open(it["path"]) as im:
                    im.draft("RGB", (self.CW * 2, 240))
                    if it["dup"]:
                        im = im.convert("L")
                    else:
                        im = im.convert("RGB")
                    im.thumbnail((self.CW - 8, 92))
                    ph = ImageTk.PhotoImage(im)
            except Exception:
                ph = None
        if ph is None:
            try:
                ph = tk.PhotoImage(file=it["path"])
                k = max(1, ph.width() // (self.CW - 8), ph.height() // 92)
                if k > 1:
                    ph = ph.subsample(k, k)
            except Exception:
                ph = None
        if ph is not None:
            self.photos.append(ph)
            it["_pic"].config(image=ph, width=self.CW - 8, height=92)
        else:
            it["_pic"].config(text="无缩略图　" + it["name"][:18], fg=self.T["dim"],
                              font=("Microsoft YaHei UI", 8), height=4, width=1,
                              wraplength=self.CW - 20)

    def toggle(self, it):
        it["sel"] = not it["sel"]
        T = self.T
        it["_cell"].config(highlightbackground=T["acc"] if it["sel"] else T["line"])
        it["_nm"].config(fg=T["acc"] if it["sel"] else T["sub"])
        sel_n = sum(1 for i in self.items if i["sel"])
        self.lb_sel.config(text=f"已勾选 {sel_n} 张")

    # ── 导出 ──
    def export(self):
        picked = [it for it in self.items if it["sel"]]
        if not picked:
            messagebox.showinfo(APP, "一张都没勾。先点缩略图选上，再来导出。")
            return
        out = filedialog.askdirectory(title="勾选的照片复制到哪个文件夹",
                                      initialdir=self.out or self.src)
        if not out:
            return
        self.out = out
        self.app.sel["browse_dst"] = out
        self.app.cfg["browse_dst"] = out
        save_cfg(self.app.cfg)
        n = 0
        nb = 0
        used = {}
        for it in picked:
            name = it["name"]
            if name.lower() in used:
                used[name.lower()] += 1
                stem, dot, sx = name.rpartition(".")
                name = f"{stem}_{used[name.lower()]}{dot}{sx}"
            else:
                used[name.lower()] = 1
            dst = os.path.join(out, name)
            try:
                if os.path.abspath(dst) == os.path.abspath(it["path"]):
                    n += 1
                    nb += it["size"]
                    continue
                shutil.copy2(it["path"], dst)
                n += 1
                nb += it["size"]
            except OSError as e:
                self.app.logln(f"导出失败：{name}（{e}）")
        self.app.logln(f"浏览勾选导出：{n} 张，{human(nb)} → {out}")
        self.app.report(out, "勾选导出报告", [
            ("来源", self.src),
            ("导出到", out),
            ("导出", f"{n} 张 / {human(nb)}"),
            ("未勾选", f"{len(self.items) - n} 张"),
        ], tail_lines=["这里只复制勾上的，源目录一个文件都没动。"])

    def open_dir(self, p):
        try:
            os.startfile(p)
        except Exception:
            pass


def self_test():
    here = os.path.dirname(os.path.abspath(__file__))
    t = os.path.join(here, "__selftest")
    if os.path.isdir(t):
        shutil.rmtree(t, ignore_errors=True)
    os.makedirs(t)
    src_img = os.path.join(t, "fake_card.img")

    # 造一帧像样的 JPEG（800×600 纯色带点纹理）
    def make_jpeg(w=800, h=600, rgb=(180, 60, 40)):
        try:
            from PIL import Image
            import io
            im = Image.new("RGB", (w, h), rgb)
            for x in range(0, w, 40):
                for y in range(0, h, 40):
                    im.putpixel((x, y), (20, 20, 20))
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=90)
            return buf.getvalue()
        except Exception:
            return b""

    jpg = make_jpeg()
    assert jpg, "没有 Pillow，自测造不出样本"

    # 造一个最小 MJPEG AVI：RIFF + hdrl + movi + 两帧
    def make_avi(frames, w=800, h=600):
        frame0 = frames[0]
        movi = b"movi"
        for fr in frames:
            movi += b"00dc" + struct.pack("<I", len(fr)) + fr
        if len(movi) % 2:
            movi += b"\x00"
        lst = b"LIST" + struct.pack("<I", len(movi)) + movi
        avih_body = struct.pack("<IIIIIIIIII", 1000000, 10, 0, 0x10, len(frames),
                                0, w, h, 0, 0)
        avih = b"avih" + struct.pack("<I", len(avih_body)) + avih_body
        hdrl_body = b"hdrl" + avih
        hdrl = b"LIST" + struct.pack("<I", len(hdrl_body)) + hdrl_body
        body = b"AVI " + hdrl + lst
        return b"RIFF" + struct.pack("<I", len(body)) + body

    avi = make_avi([jpg] * 12)

    # 造一张最小 FAT32 卡镜像：根目录 + 一个子目录 + 一个已删文件
    def make_fat_img(path, files):
        bps, total, res, nfats, fatsz, spc = 512, 4096, 32, 2, 64, 8
        cs = bps * spc
        data_off = (res + nfats * fatsz) * bps
        img = bytearray(total * bps)

        bs = bytearray(512)
        bs[0:3] = b"\xeb\x3c\x90"
        struct.pack_into("<H", bs, 11, bps)
        bs[13] = spc
        struct.pack_into("<H", bs, 14, res)
        bs[16] = nfats
        struct.pack_into("<H", bs, 17, 0)
        struct.pack_into("<H", bs, 19, 0)
        bs[21] = 0xF8
        struct.pack_into("<I", bs, 32, total)
        struct.pack_into("<I", bs, 36, fatsz)
        struct.pack_into("<I", bs, 44, 2)          # 根目录在 2 号簇
        bs[510:512] = b"\x55\xaa"
        img[0:512] = bs

        fat = bytearray(fatsz * bps)

        def fat_set(cl, v):
            struct.pack_into("<I", fat, cl * 4, v)

        fat_set(2, 0x0FFFFFFF)
        nxt = [3]

        def alloc(data, contiguous=False):
            cnt = max(1, (len(data) + cs - 1) // cs)
            cl0 = nxt[0]
            nxt[0] += cnt
            for i in range(cnt):
                o = data_off + (cl0 - 2 + i) * cs
                chunk = data[i * cs:(i + 1) * cs]
                img[o:o + cs] = (chunk + b"\x00" * cs)[:cs]
            if not contiguous:
                for i in range(cnt - 1):
                    fat_set(cl0 + i, cl0 + i + 1)
                fat_set(cl0 + cnt - 1, 0x0FFFFFFF)
            return cl0

        ddate = ((2024 - 1980) << 9) | (5 << 5) | 6
        ttime = (12 << 11)

        def dent(n8, ext, attr, cl, size, first=None):
            e = bytearray(32)
            e[0:8] = n8.ljust(8).encode("ascii")
            e[8:11] = ext.ljust(3).encode("ascii")
            e[11] = attr
            struct.pack_into("<H", e, 22, ttime)
            struct.pack_into("<H", e, 24, ddate)
            struct.pack_into("<H", e, 26, cl & 0xFFFF)
            struct.pack_into("<H", e, 20, (cl >> 16) & 0xFFFF)
            struct.pack_into("<I", e, 28, size)
            if first is not None:
                e[0] = first
            return bytes(e)

        d1, d2, d3 = (f[2] for f in files)
        c1 = alloc(d1)
        c2 = alloc(d2, contiguous=True)             # FAT 清零，测连续兜底
        dcim_cl = nxt[0]
        nxt[0] += 1
        c3 = alloc(d3)

        dcim_body = dent("IMG_0003", "JPG", 0x20, c3, len(d3))
        o = data_off + (dcim_cl - 2) * cs
        img[o:o + cs] = (dcim_body + b"\x00" * cs)[:cs]

        root = (dent(files[0][0], files[0][1], 0x20, c1, len(d1))
                + dent(files[1][0], files[1][1], 0x20, c2, len(d2), first=0xE5)
                + dent("DCIM", "", 0x10, dcim_cl, 0))
        o = data_off
        img[o:o + cs] = (root + b"\x00" * cs)[:cs]

        fo = res * bps
        img[fo:fo + len(fat)] = fat
        img[fo + len(fat):fo + 2 * len(fat)] = fat
        with open(path, "wb") as f:
            f.write(bytes(img))

    # 造一个带 moov 索引的最小 MP4
    def make_mp4(payload):
        def box(typ, body):
            return struct.pack(">I", 8 + len(body)) + typ + body

        ftyp = box(b"ftyp", b"isom" + struct.pack(">I", 512) + b"isomiso2mp41")
        stsd = box(b"stsd", b"\x00\x00\x00\x00" + struct.pack(">I", 1))
        stsz = box(b"stsz", b"\x00\x00\x00\x00" + struct.pack(">II", 0, 1))
        stco = box(b"stco", b"\x00\x00\x00\x00" + struct.pack(">II", 1, 0))
        stbl = box(b"stbl", stsd + stsz + stco)
        minf = box(b"minf", stbl)
        mdia = box(b"mdia", minf)
        trak = box(b"trak", mdia)
        moov = box(b"moov", trak)
        return ftyp + moov + box(b"mdat", payload)

    # 再配一张大图（噪声，体积够大，能过筛选阈值）
    def make_noise(w, h):
        from PIL import Image
        import io
        im = Image.frombytes("RGB", (w, h), os.urandom(w * h * 3))
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=92)
        return buf.getvalue()

    big = make_noise(1600, 1200)

    # 拼镜像：垃圾数据 + 若干 JPG + 一张大图 + 一个 AVI + 缩略图（应被过滤）
    blob = bytearray()
    blob += os.urandom(3 * 1024 * 1024)
    for i in range(5):
        blob += jpg
        blob += os.urandom(200 * 1024)
    blob += big
    blob += os.urandom(300 * 1024)
    blob += avi
    blob += os.urandom(2 * 1024 * 1024)
    tiny = make_jpeg(160, 120)
    blob += tiny
    blob += os.urandom(1024 * 1024)
    with open(src_img, "wb") as f:
        f.write(bytes(blob))

    log = lambda s: print("  " + s)
    stop = threading.Event()

    print(f"假镜像：{src_img}（{human(os.path.getsize(src_img))}）")
    img_dir = os.path.join(t, "取回图片")
    os.makedirs(img_dir)
    f, mm = open_mm(src_img)
    n1, b1 = scan_jpegs(mm, os.path.getsize(src_img), img_dir, log,
                        lambda a, b: None, stop)
    vid_dir = os.path.join(t, "取回视频")
    os.makedirs(vid_dir)
    n2, b2 = scan_avis(mm, os.path.getsize(src_img), vid_dir, log,
                       lambda a, b: None, stop)
    mm.close()
    f.close()

    for key in ("strict", "loose"):
        out = os.path.join(t, f"筛选_{key}")
        os.makedirs(out)
        n3, b3, c3 = filter_photos(img_dir, out, key, log, lambda a, b: None, stop)
        print(f"{key}: 检查 {c3} 挑出 {n3} 共 {human(b3)}")

    print(f"结果：JPG {n1} 张，AVI {n2} 个")

    # ── 新功能自测一：FAT32 目录恢复 ──
    print("— 目录恢复自测 —")
    fat_img = os.path.join(t, "fake_fat.img")
    make_fat_img(fat_img, [("IMG_0001", "JPG", make_jpeg(640, 480), False),
                           ("_MG_0002", "JPG", make_jpeg(800, 600), True),
                           ("IMG_0003", "JPG", make_jpeg(1024, 768), False)])
    f2, mm2 = open_mm(fat_img)
    rec_dir = os.path.join(t, "目录取回")
    res = RC.recover_fat(mm2, os.path.getsize(fat_img), rec_dir, log,
                         lambda a, b: None, stop)
    mm2.close()
    f2.close()
    print(f"目录恢复：{res['n']} 个，已删 {res['deleted']}，月份 {res['months']} 组，"
          f"读不出 {res['failed']}")
    got = []
    for dp, _dn, fns in os.walk(rec_dir):
        for fn in fns:
            got.append(os.path.join(os.path.relpath(dp, rec_dir), fn))
    print("  落地：" + "，".join(got))
    assert res["n"] == 3, f"目录恢复数量不对：{res['n']}"
    assert any("2024-05" in g for g in got), "没有按月份分组"
    assert any("IMG_0001.JPG" in g for g in got), "原文件名没保住"
    assert any("已删" in g for g in got), "已删文件没参与恢复"

    # ── 新功能自测二：MP4 / MOV ──
    print("— MP4 取回自测 —")
    mp4 = make_mp4(os.urandom(400 * 1024))
    with open(os.path.join(t, "mp4_blob.img"), "wb") as f:
        f.write(os.urandom(128 * 1024) + mp4 + os.urandom(256 * 1024))
    f3, mm3 = open_mm(os.path.join(t, "mp4_blob.img"))
    mp4_dir = os.path.join(t, "MP4取回")
    os.makedirs(mp4_dir)
    n4, b4, bad4 = RC.scan_mp4s(mm3, os.path.getsize(os.path.join(t, "mp4_blob.img")),
                                mp4_dir, log, lambda a, b: None, stop)
    mm3.close()
    f3.close()
    out4 = os.listdir(mp4_dir)
    print(f"MP4：取回 {n4} 段，{human(b4)}，无索引 {bad4}，文件名 {out4}")
    assert n4 == 1 and b4 == len(mp4), "MP4 取回数量或长度不对"
    assert "_无索引" not in (out4[0] if out4 else ""), "moov 索引没被识别出来"

    # ── 新功能自测三：清单报告 ──
    rep = os.path.join(t, "报告.txt")
    okr = RC.write_report(rep, "自测报告", [("样例", "1"), ("数量", "3")],
                          [("IMG_0001.JPG", "640×480", "24.1 KB", "正常")])
    print(f"报告：{'写成' if okr else '失败'}　{os.path.getsize(rep) if okr else 0} B")
    assert okr, "报告没写出来"
    return 0


# ══════════════════════════════════════════════════════════

def main():
    if len(sys.argv) > 1 and sys.argv[1] == "--selftest":
        sys.exit(self_test())
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
