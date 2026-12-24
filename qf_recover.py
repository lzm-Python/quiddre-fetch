# -*- coding: utf-8 -*-
"""
Quiddre Fetch 取回内核
────────────────────────────────────────────────────
比裸扫更高一档的三件事，都放在这里：

  * recover_fat   按 FAT32 / FAT16 目录项取回，保住原文件名和拍摄日期
                  （卡变 RAW 之后目录区经常还在，这是最值钱的一步）
  * scan_mp4s     按 MP4 / MOV 的 box 结构整段取回，保住 moov 索引
  * health_scan   开工前抽样读卡，先告诉客户这卡还有没有得救

全部只读，不往任何设备写字节。
"""

import os
import re
import time
import struct
import datetime

SECTOR = 512

# 值得取回的扩展名（其余目录项只计数，不落地）
WANT_EXT = {
    ".jpg", ".jpeg", ".jpe", ".jfif",
    ".tif", ".tiff", ".png", ".bmp", ".gif", ".heic", ".heif", ".webp",
    ".cr2", ".cr3", ".crw", ".nef", ".arw", ".dng", ".raf", ".orf",
    ".rw2", ".pef", ".srw", ".x3f", ".3fr",
    ".avi", ".mp4", ".mov", ".m4v", ".3gp", ".3g2", ".mts", ".m2ts",
    ".mpg", ".mpeg", ".wmv", ".asf", ".act", ".thm",
}

MAX_DIR_CLUSTERS = 4096          # 单个目录最多读 4096 簇，防坏卡死循环
MAX_DEPTH = 8


def _u16(b, o):
    return struct.unpack_from("<H", b, o)[0]


def _u32(b, o):
    return struct.unpack_from("<I", b, o)[0]


def _date_of(d, t):
    """FAT 的日期/时间字段 → datetime，坏值返回 None"""
    if d <= 0:
        return None
    y = 1980 + ((d >> 9) & 0x7F)
    mo = (d >> 5) & 0x0F
    da = d & 0x1F
    hh = (t >> 11) & 0x1F
    mi = (t >> 5) & 0x3F
    ss = (t & 0x1F) * 2
    if not (1 <= mo <= 12 and 1 <= da <= 31):
        return None
    try:
        return datetime.datetime(y, mo, da, min(hh, 23), min(mi, 59), min(ss, 59))
    except ValueError:
        return None


def _safe_name(name, fallback):
    name = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", name or "").strip(" .")
    if not name:
        name = fallback
    return name[:120]


# ══════════════════════════════════════════════════════════
#  找 BPB：卡做镜像后第 0 扇区可能是 MBR，也可能直接就是卷头
# ══════════════════════════════════════════════════════════

def _try_bpb(mm, off, size):
    if off < 0 or off + 512 > size:
        return None
    if bytes(mm[off + 510:off + 512]) != b"\x55\xaa":
        return None
    if mm[off] not in (0xEB, 0xE9, 0x00, 0xFA):
        return None
    bps = _u16(mm, off + 11)
    if bps not in (512, 1024, 2048, 4096):
        return None
    spc = mm[off + 13]
    if spc == 0 or (spc & (spc - 1)):
        return None
    res = _u16(mm, off + 14)
    nfats = mm[off + 16]
    root_ent = _u16(mm, off + 17)
    ts16 = _u16(mm, off + 19)
    fatsz16 = _u16(mm, off + 22)
    ts32 = _u32(mm, off + 32)
    fatsz32 = _u32(mm, off + 36)
    total = ts16 or ts32
    fatsz = fatsz16 or fatsz32
    if not total or fatsz < 1 or nfats < 1 or nfats > 4 or res < 1:
        return None

    info = dict(off=off, bps=bps, spc=spc, res=res, nfats=nfats,
                total=total, fatsz=fatsz, root_ent=root_ent)
    info["cs"] = bps * spc                                  # 簇大小
    info["fat_off"] = off + res * bps
    info["root_off"] = off + (res + nfats * fatsz) * bps
    if fatsz16 and not fatsz32:
        info["kind"] = 16
        info["root_cl"] = 0
        info["data_off"] = info["root_off"] + (root_ent * 32 // bps) * bps
    else:
        info["kind"] = 32
        info["root_cl"] = _u32(mm, off + 44)
        info["data_off"] = info["root_off"]
        if not (2 <= info["root_cl"] < 0x0FFFFFF0):
            return None
    if info["total"] * bps > size * 1.05:
        return None
    data_sectors = info["total"] - res - nfats * fatsz - (root_ent * 32 // bps)
    if data_sectors <= 0:
        return None
    info["max_cl"] = data_sectors // spc + 2
    return info


def find_volume(mm, size):
    """返回卷参数，找不到返回 None（说明卡的结构已经烂得只剩裸数据）"""
    hit = _try_bpb(mm, 0, size)
    if hit:
        return hit
    # MBR：四个分区表项，取可用的第一个
    for i in range(4):
        o = 446 + i * 16
        if o + 16 > size:
            break
        ptype = mm[o + 4]
        lba = _u32(mm, o + 8)
        nsec = _u32(mm, o + 12)
        if ptype in (0x04, 0x06, 0x0B, 0x0C, 0x0E, 0x07, 0x83) and lba > 0 and nsec > 0:
            hit = _try_bpb(mm, lba * SECTOR, size)
            if hit:
                return hit
    return None


# ══════════════════════════════════════════════════════════
#  FAT 卷读取
# ══════════════════════════════════════════════════════════

class FatVol:
    def __init__(self, mm, size, info):
        self.mm = mm
        self.size = size
        self.i = info

    # ── 簇 ──
    def cluster(self, cl):
        cs = self.i["cs"]
        o = self.i["data_off"] + (cl - 2) * cs
        if o < 0 or o + cs > self.size:
            return b""
        return bytes(self.mm[o:o + cs])

    def valid(self, cl):
        return 2 <= cl < self.i["max_cl"]

    def next_of(self, cl):
        i = self.i
        if i["kind"] == 32:
            o = i["fat_off"] + cl * 4
            if o + 4 > self.size:
                return 0x0FFFFFFF
            return _u32(self.mm, o) & 0x0FFFFFFF
        o = i["fat_off"] + cl * 2
        if o + 2 > self.size:
            return 0xFFFF
        v = _u16(self.mm, o)
        return v

    def eoc(self, v):
        if self.i["kind"] == 32:
            return v >= 0x0FFFFFF8
        return v >= 0xFFF8

    def chain(self, cl, limit=MAX_DIR_CLUSTERS):
        out = []
        seen = set()
        while self.valid(cl) and len(out) < limit:
            if cl in seen:
                break
            seen.add(cl)
            out.append(cl)
            nxt = self.next_of(cl)
            if self.eoc(nxt) or not self.valid(nxt):
                break
            cl = nxt
        return out

    def read_dir_blob(self, cl):
        i = self.i
        if i["kind"] == 16 and cl == 0:
            n = i["root_ent"] * 32
            o = i["root_off"]
            return bytes(self.mm[o:o + n])
        buf = bytearray()
        for c in self.chain(cl):
            buf += self.cluster(c)
            if len(buf) > 8 * 1024 * 1024:
                break
        return bytes(buf)

    def read_file(self, cl0, size, contiguous=True):
        """读一个文件；链断了就按连续簇兜底（删掉的文件 FAT 常被清零）"""
        i = self.i
        cs = i["cs"]
        cnt = max(1, (size + cs - 1) // cs)
        if not self.valid(cl0):
            return b""
        buf = bytearray()
        cl = cl0
        seen = set()
        while len(buf) < size and self.valid(cl) and cl not in seen:
            seen.add(cl)
            buf += self.cluster(cl)
            nxt = self.next_of(cl)
            if self.eoc(nxt) or not self.valid(nxt):
                break
            cl = nxt
        if len(buf) < size and contiguous:
            buf = bytearray()
            for k in range(cnt):
                buf += self.cluster(cl0 + k)
                if len(buf) >= size:
                    break
        return bytes(buf[:size])


# ══════════════════════════════════════════════════════════
#  目录项解析
# ══════════════════════════════════════════════════════════

def _short_name(e, deleted):
    n = bytearray(e[0:8])
    x = bytearray(e[8:11])
    if deleted:
        n[0] = 0x5F                    # 首字母已经被删除标记覆盖，用下划线占位
    elif n[0] == 0x05:
        n[0] = 0xE5
    name = bytes(n).decode("cp437", "replace").rstrip()
    ext = bytes(x).decode("cp437", "replace").rstrip()
    return (name + ("." + ext if ext else "")), ext.lower()


def _lfn_text(parts):
    if not parts:
        return ""
    s = ""
    for _o, t in sorted(parts, key=lambda p: p[0]):
        s += t
    s = s.split("\x00")[0].replace("\uffff", "")
    return s.strip()


def parse_dir(vol, blob, depth, entries, stats, prefix=""):
    lfn = []
    for o in range(0, len(blob) - 31, 32):
        e = blob[o:o + 32]
        first = e[0]
        if first == 0x00:
            break
        attr = e[11]
        if attr == 0x0F:                            # 长文件名
            seq = first & 0x1F
            chars = ""
            for a, b in ((1, 11), (14, 26), (28, 32)):
                for k in range(a, b, 2):
                    v = _u16(e, k)
                    if v in (0x0000, 0xFFFF):
                        continue
                    chars += chr(v)
            lfn.append((seq, chars))
            continue

        deleted = (first == 0xE5)
        short, ext = _short_name(e, deleted)
        name = _lfn_text(lfn) if lfn else ""
        lfn = []
        if not name:
            name = short
        if name in ("", ".", "..") or short in (".", ".."):
            continue

        cl = (_u16(e, 26) | (_u16(e, 20) << 16)) if vol.i["kind"] == 32 else _u16(e, 26)
        fsize = _u32(e, 28)
        mtime = _date_of(_u16(e, 24), _u16(e, 22))
        is_dir = bool(attr & 0x10)
        stats["entries"] += 1

        if is_dir:
            if depth < MAX_DEPTH and cl and vol.valid(cl):
                sub = vol.read_dir_blob(cl)
                if sub:
                    entries.append(("dir", prefix + name, cl))
                    parse_dir(vol, sub, depth + 1, entries, stats, prefix + name + "/")
            continue

        entries.append(("file", prefix + name, cl, fsize, mtime, deleted,
                        ("." + ext if ext else "")))
    return entries


# ══════════════════════════════════════════════════════════
#  按目录恢复（保住原文件名和日期）
# ══════════════════════════════════════════════════════════

def recover_fat(mm, size, out_dir, log, set_progress, stop,
                by_month=True, want_ext=None, min_size=1024):
    """
    返回 dict(n=取回数, bytes=字节, skipped=不相关, failed=读不出来,
              deleted=其中已删的, months=月份分组数, ok=是否找到卷)
    """
    res = dict(n=0, bytes=0, skipped=0, failed=0, deleted=0, months=0, ok=False)
    info = find_volume(mm, size)
    if not info:
        log("没找到有效的 FAT 卷头（分区表或引导区已经烂了），这一步跳过，只能靠裸扫。")
        return res
    res["ok"] = True
    kind = info["kind"]
    log(f"卷结构：FAT{kind}　簇 {info['cs']} B　总容量 {info['total'] * info['bps'] / 1024 ** 3:.1f} GB　"
        f"起始偏移 {info['off'] + (0 if info['off'] == 0 else 0)}")
    vol = FatVol(mm, size, info)

    stats = {"entries": 0}
    entries = []
    log("正在解析目录树……")
    root = vol.read_dir_blob(info["root_cl"] if kind == 32 else 0)
    if not root:
        log("根目录读不出来，按目录恢复失败。")
        return res
    parse_dir(vol, root, 0, entries, stats)
    files = [e for e in entries if e[0] == "file"]
    log(f"目录里共 {stats['entries']} 个条目，其中文件 {len(files)} 个。")

    wext = want_ext or WANT_EXT
    todo = [f for f in files if f[6] in wext and f[3] >= min_size]
    res["skipped"] = len(files) - len(todo)
    if res["skipped"]:
        log(f"另有 {res['skipped']} 个不属于照片/视频的文件，跳过。")

    os.makedirs(out_dir, exist_ok=True)
    used = {}
    n = len(todo)
    months = set()
    for idx, (kind_tag, name, cl, fsize, mtime, deleted, ext) in enumerate(todo, 1):
        if stop.is_set():
            log("已停止，已取回的文件保留。")
            break
        base = os.path.basename(name)
        stem, dot, sx = base.rpartition(".")
        base = _safe_name(stem, f"REC_{idx:05d}") + dot + sx
        sub = ""
        if by_month and mtime:
            sub = f"{mtime.year}-{mtime.month:02d}"
            months.add(sub)
        folder = os.path.join(out_dir, sub) if sub else out_dir
        os.makedirs(folder, exist_ok=True)
        key = os.path.join(sub, base.lower())
        if key in used:
            used[key] += 1
            stem, dot, sx = base.rpartition(".")
            base = f"{stem}_{used[key]}{dot}{sx}"
        else:
            used[key] = 1
        if deleted:
            stem, dot, sx = base.rpartition(".")
            base = f"已删_{stem}{dot}{sx}"

        data = vol.read_file(cl, fsize)
        if len(data) < max(1024, fsize // 10):
            res["failed"] += 1
            if res["failed"] <= 5:
                log(f"读不出：{name}（{human_b(fsize)}）")
            set_progress(idx, n)
            continue
        try:
            with open(os.path.join(folder, base), "wb") as f:
                f.write(data)
        except OSError as e:
            res["failed"] += 1
            log(f"写入失败：{base}（{e}）")
            continue
        res["n"] += 1
        res["bytes"] += len(data)
        if deleted:
            res["deleted"] += 1
        if idx % 50 == 0:
            log(f"已取回 {idx}/{n}　{human_b(res['bytes'])}")
        set_progress(idx, n)
    res["months"] = len(months)
    log(f"按目录取回结束：{res['n']} 个文件，{human_b(res['bytes'])}，"
        f"已删 {res['deleted']}，读不出 {res['failed']}，按月份分了 {res['months']} 组")
    return res


def human_b(n):
    n = float(n)
    if n < 1024:
        return f"{n:.0f} B"
    if n < 1024 ** 2:
        return f"{n / 1024:.1f} KB"
    if n < 1024 ** 3:
        return f"{n / 1024 ** 2:.1f} MB"
    return f"{n / 1024 ** 3:.2f} GB"


# ══════════════════════════════════════════════════════════
#  MP4 / MOV：按 box 结构整段取回
# ══════════════════════════════════════════════════════════

MP4_BRANDS = (b"isom", b"iso2", b"iso4", b"iso5", b"iso6", b"mp41", b"mp42",
              b"avc1", b"M4V ", b"M4VH", b"qt  ", b"MSNV", b"dash", b"3gp4",
              b"3gp5", b"3gp6", b"3gp7", b"3g2a", b"3g2b", b"mmp4", b"XAVC")

BOX_KEEP = (b"ftyp", b"free", b"skip", b"wide", b"mdat", b"moov", b"uuid",
            b"pdin", b"meta", b"moof", b"mfra", b"styp", b"sid x")


def _walk_boxes(mm, start, size, limit=12 * 1024 * 1024 * 1024):
    """从 start 开始顺着 box 走，返回 (结束偏移, 是否有 moov, 是否够长)"""
    p = start
    end = start
    got_moov = False
    got_mdat = False
    steps = 0
    while p + 8 <= size and steps < 4096:
        steps += 1
        sz = struct.unpack_from(">I", mm, p)[0]     # box 长度是大端
        typ = bytes(mm[p + 4:p + 8])
        hdr = 8
        if sz == 1:                                  # 64 位长度
            if p + 16 > size:
                break
            sz = struct.unpack_from(">Q", mm, p + 8)[0]
            hdr = 16
        elif sz == 0:                                # 一直到结尾
            sz = size - p
        if sz < hdr or sz > 8 * 1024 ** 3 or p + sz > size:
            break
        if not all(32 <= c < 127 for c in typ):
            break
        if typ == b"moov":
            got_moov = True
        if typ == b"mdat":
            got_mdat = True
        end = p + sz
        if end - start > limit:
            break
        p = end
        if typ in (b"mdat", b"moov") and got_moov and got_mdat:
            # moov 与 mdat 都拿到了，通常后面只剩 mfra/free
            continue
    return end, got_moov, got_mdat


def _moov_has_index(mm, start, end):
    """moov 里要有样本表，才能算这个文件可播"""
    mv = mm.find(b"moov", start, end)
    if mv < 0:
        return False
    seg = mm[mv:min(end, mv + 1024 * 1024)]
    return (b"stco" in seg or b"co64" in seg) and b"stsz" in seg and b"stsd" in seg


def scan_mp4s(mm, size, out_dir, log, set_progress, stop, min_size=256 * 1024):
    """返回 (数量, 字节, 无索引数量)"""
    pos = 0
    n = 0
    total = 0
    noindex = 0
    last_log = time.time()
    while pos < size - 16:
        if stop.is_set():
            break
        p = mm.find(b"ftyp", pos)
        if p < 4:
            break
        start = p - 4
        brand = bytes(mm[p + 4:p + 8])
        if brand not in MP4_BRANDS:
            pos = p + 4
            continue
        end, got_moov, got_mdat = _walk_boxes(mm, start, size)
        if end - start < min_size or not got_mdat:
            pos = p + 4
            continue
        indexed = _moov_has_index(mm, start, end)
        data = mm[start:end]
        tag = "" if indexed else "_无索引"
        name = os.path.join(out_dir, f"VID_{n + 1:05d}{tag}.mp4")
        with open(name, "wb") as f:
            f.write(data)
        n += 1
        if not indexed:
            noindex += 1
        total += len(data)
        pos = max(end, p + 4)
        set_progress(pos, size)
        if time.time() - last_log > 2:
            last_log = time.time()
            log(f"已扫描 {human_b(pos)} / {human_b(size)}　已取回 {n} 段视频")
    log(f"MP4/MOV 扫描结束：取回 {n} 段，共 {human_b(total)}"
        f"{f'，其中 {noindex} 段没有索引（很可能播不了）' if noindex else ''}")
    return n, total, noindex


# ══════════════════════════════════════════════════════════
#  卡健康预检：开工前先看这卡值不值得花一小时
# ══════════════════════════════════════════════════════════

def health_scan(device_path, total, log, stop, block=4 * 1024 * 1024, spots=24):
    """
    只读抽样：均匀取 spots 个位置各读 block，统计读错段数与速度。
    返回 dict(ok=成功段, bad=失败段, speed=B/s, worst_ms=最慢一段耗时)
    """
    res = dict(ok=0, bad=0, speed=0.0, worst_ms=0)
    if total <= 0:
        return res
    try:
        f = open(device_path, "rb", buffering=0)
    except Exception as e:
        log(f"健康预检打不开设备：{e}")
        return res
    n = max(4, int(spots))
    step = max(block, (total - block) // n)
    t_all = time.time()
    bytes_read = 0
    try:
        for i in range(n):
            if stop.is_set():
                break
            off = min(total - block, i * step)
            if off < 0:
                off = 0
            t0 = time.time()
            try:
                f.seek(off)
                buf = f.read(block)
                if not buf:
                    raise OSError("读回 0 字节")
                res["ok"] += 1
                bytes_read += len(buf)
            except Exception:
                res["bad"] += 1
                if res["bad"] <= 3:
                    log(f"偏移 {human_b(off)} 处读不出来")
            ms = int((time.time() - t0) * 1000)
            res["worst_ms"] = max(res["worst_ms"], ms)
            set_progress(i + 1, n)
    finally:
        f.close()
    dt = max(0.001, time.time() - t_all)
    res["speed"] = bytes_read / dt
    log(f"健康预检：抽样 {res['ok'] + res['bad']} 段，读错 {res['bad']} 段，"
        f"顺读 {human_b(res['speed'])}/s，最慢一段 {res['worst_ms']} ms")
    if res["bad"] == 0:
        log("抽样全通，这张卡可以放心镜像。")
    elif res["bad"] <= 2:
        log("有零星坏块，镜像照做，坏的地方会填 0。")
    else:
        log("坏块偏多，先跟客户说清楚：能救多少要看运气。")
    return res


# ══════════════════════════════════════════════════════════
#  清单报告：给客户留一份凭据
# ══════════════════════════════════════════════════════════

def write_report(path, title, head_lines, rows=None, tail_lines=None):
    """rows 是 [(文件名, 尺寸, 大小, 备注)]，允许为 None"""
    try:
        with open(path, "w", encoding="utf-8-sig") as f:
            f.write(f"{title}\n")
            f.write("=" * 60 + "\n")
            for k, v in head_lines:
                f.write(f"{k}：{v}\n")
            if rows:
                f.write("-" * 60 + "\n")
                f.write(f"{'文件名':<34}{'尺寸':>12}{'大小':>12}  备注\n")
                for name, dim, size, note in rows:
                    f.write(f"{name[:34]:<34}{dim:>12}{size:>12}  {note}\n")
                f.write("-" * 60 + "\n")
                f.write(f"共 {len(rows)} 条\n")
            for line in (tail_lines or []):
                f.write(f"{line}\n")
            f.write("\n© 2026 Quiddre (LZM). All Rights Reserved. 30 年不闭源。\n")
        return True
    except OSError:
        return False
