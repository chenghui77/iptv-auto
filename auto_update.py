#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
IPTV 自动更新（GitHub Actions 版）
每天定时运行：抓源 -> 测速验证 -> 去重 -> 生成播放列表 + TVBox 配置 -> 输出到 docs/

本地也能跑：python auto_update.py
"""

import os
import re
import sys
import ssl
import json
import time
import hashlib
import urllib.request
import urllib.parse
from collections import Counter, OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed

# ------------------------------------------------------------------ 基本配置
HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.environ.get("OUTPUT_DIR") or os.path.join(HERE, "docs")
SRC = os.path.join(HERE, "sources.txt")

# GitHub Actions 里自动推断 Pages 地址，形如 https://用户名.github.io/仓库名/
REPO = os.environ.get("GITHUB_REPOSITORY", "")
if REPO and "/" in REPO:
    _owner, _name = REPO.split("/", 1)
    PAGES = f"https://{_owner}.github.io/{_name}/"
else:
    PAGES = ""     # 本地跑的时候用相对路径

TIMEOUT = 9
WORKERS = 32
MAX_PER_CHANNEL = 3
PER_SOURCE_LIMIT = 4000

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE

# 影视站点来源配置（社区维护，含 140 个站点）
CONFIG_SOURCES = [
    "https://raw.githubusercontent.com/doubwing/tvbox2025/master/jsm.json",
]
# 爬虫内核所在仓库（和上面的配置同源，保证路径对得上）
RUNTIME_BASE = "https://raw.githubusercontent.com/doubwing/tvbox2025/master/"
RUNTIME_FILES = [
    "jar/fan.txt", "jar/XBPQ.jar", "jar/XYQ.jar", "jar/Yoursmile.jar",
    "jar/custom_spider.jar", "jar/fty.jar", "jar/pg.jar", "jar/qj.jar",
    "jar/sx.jar", "jar/xiaosa.jar",
    "xiaosa/spider.jar", "xiaosa/wex.jar",
    "lib/drpy.js", "lib/drpy.min.js", "lib/drpy2.js", "lib/drpy2.min.js",
    "lib/gbk.js", "lib/jsencrypt.js", "lib/lf_ikanbot_min.js", "lib/lf_live_min.js",
    "lib/lf_p2p2_min.js", "lib/lf_pushagent_min.js", "lib/lf_search3_min.js",
    "lib/live2cms.js", "lib/mod.js", "lib/sortName.js", "lib/alist.min.js",
    "lib/singbox.json", "lib/token.json", "lib/wgcf.json", "lib/模板.js",
]

CJK = re.compile(r"[\u4e00-\u9fff]")
DROP = re.compile(
    r"(高清|超清|蓝光|原画|标清|流畅|极速|"
    r"\d{3,4}[pPiI]\b|4k|uhd|fhd|hd|sd|hevc|h\.?265|"
    r"\[[^\]]*\]|\([^)]*\)|【[^】]*】|（[^）]*）|"
    r"备用\d*|备用源|测试|直播|线路\d*|"
    r"ipv6|ipv4|geo-?blocked|not\s*24/?7)", re.I)
FIX_NAME = {"CCTV-HEALTH": "CCTV-卫生健康", "CCTV8K": "CCTV-8K", "CCTV": "CCTV-综合"}
HOST_BLACKLIST = ("kwimgs.com", "catvod.com", "githubusercontent.com", "gitcode.net",
                  "cctvplus.com", "jdshipin.com", "0472.org", "gitee.com")


def log(*a):
    print(*a, flush=True)


def fetch(url, timeout=TIMEOUT, limit=6 * 1024 * 1024):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*",
                                               "Accept-Language": "zh-CN,zh;q=0.9"})
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
        return r.read(limit).decode("utf-8", "ignore"), time.time() - t0, r.geturl()


# ------------------------------------------------------------------ 名称与分类
def clean_name(name):
    s = DROP.sub("", name.strip())
    s = re.sub(r"\s+", " ", s).strip(" -_·|,，")
    s = re.sub(r"(cctv)[-_\s]*([0-9]+)\s*(\+)?", r"CCTV-\2\3", s, flags=re.I)
    s = re.sub(r"^CCTV(\d)", r"CCTV-\1", s, flags=re.I)
    return FIX_NAME.get(s.upper(), s)


def chan_key(name):
    s = clean_name(name).upper()
    s = s.replace("中央电视塔", "CCTV")
    s = re.sub(r"中央台?|央视", "CCTV", s)
    return re.sub(r"[\s\-_·、,，.。|/\\+]+", "", s)


def guess_height(name, url):
    t = (name + " " + url).lower()
    m = re.search(r"(?:^|[^0-9])(2160|1080|720|576|480)(?:p|i)?(?:[^0-9]|$)", t)
    if m:
        return int(m.group(1))
    if "4k" in t or "uhd" in t:
        return 2160
    return 0


def guess_group(name, genre=""):
    g, n = genre or "", name.upper()
    if "央视" in g or "CCTV" in n or "CGTN" in n or "中央" in name:
        return "央视"
    if "卫视" in g or "卫视" in name:
        return "卫视"
    for kw in ("体育", "电影", "电视剧", "少儿", "纪录", "科教", "戏曲",
               "财经", "综艺", "新闻", "法治", "音乐", "生活", "纪实"):
        if kw in g or kw in name:
            return "专题"
    return ""


def is_noise(name):
    n = name.upper()
    return any(b in n for b in ("PXXX", "ADULT", "18+", "测试", "TEST", "彩条"))


# ------------------------------------------------------------------ 解析
def split_urls(raw):
    return [p for p in re.split(r"[;\s]+", raw.strip())
            if p.lower().startswith(("http://", "https://"))]


def parse_playlist(text, base=""):
    out, cur_name, cur_attrs, genre = [], None, {}, ""
    is_txt = "#genre#" in text and "#EXTINF" not in text
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        low = line.lower()
        if is_txt:
            if low.endswith(",#genre#"):
                genre = line.rsplit(",", 1)[0].strip()
                continue
            if line.startswith("#") or "," not in line:
                continue
            a, b = line.split(",", 1)
            for u in ([b.strip()] if b.lower().startswith("http") else []) or split_urls(b):
                out.append({"name": a.strip(), "url": u, "attrs": {"group": genre}})
            continue
        if line.startswith("#EXTINF"):
            cur_attrs = {}
            for k in ("tvg-name", "tvg-id", "group-title", "tvg-logo", "logo"):
                m = re.search(k + r'="([^"]*)"', line)
                if m:
                    cur_attrs[k] = m.group(1)
            cur_name = line.rsplit(",", 1)[-1].strip() if "," in line else ""
            if not cur_name:
                cur_name = cur_attrs.get("tvg-name", "")
            continue
        if line.startswith("#"):
            if "#genre#" in line:
                genre = line.replace("#genre#", "").strip(" ,")
            continue
        us = split_urls(line)
        if us:
            name = cur_name or cur_attrs.get("tvg-name", "") or \
                   urllib.parse.urlparse(us[0]).path.rsplit("/", 1)[-1]
            for u in us:
                out.append({"name": name, "url": u,
                            "attrs": dict(cur_attrs, group=cur_attrs.get("group", genre))})
            cur_name, cur_attrs = None, {}
    return out


def parse_variants(text, base):
    lines, variants = text.splitlines(), []
    for i, line in enumerate(lines):
        if line.startswith("#EXT-X-STREAM-INF"):
            bw = h = 0
            m = re.search(r"BANDWIDTH=(\d+)", line)
            if m:
                bw = int(m.group(1))
            m = re.search(r"RESOLUTION=(\d+)x(\d+)", line)
            if m:
                h = int(m.group(2))
            for j in range(i + 1, min(i + 4, len(lines))):
                u = lines[j].strip()
                if u and not u.startswith("#"):
                    variants.append((h, bw, urllib.parse.urljoin(base, u)))
                    break
    variants.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return variants


def norm_url_key(url):
    p = urllib.parse.urlparse(url)
    return f"{p.hostname}{re.sub(r'/+', '/', p.path).rstrip('/')}"


def probe(item, timeout=None):
    timeout = timeout or TIMEOUT
    url = item["url"]
    if url.lower().startswith(("rtp://", "udp://", "rtsp://", "rtmp://")):
        return None
    try:
        body, cost, final = fetch(url, timeout=timeout, limit=768 * 1024)
    except Exception:
        return None
    if "#EXTM3U" not in body:
        return None
    h = 0
    if "#EXT-X-STREAM-INF" in body:
        vs = parse_variants(body, final)
        if not vs:
            return None
        h, _, sub = vs[0]
        try:
            sb, sc, _ = fetch(sub, timeout=timeout, limit=384 * 1024)
            if "#EXTM3U" not in sb:
                return None
            cost += sc
        except Exception:
            return None
    if not h:
        h = guess_height(item["name"], url)
    it = dict(item)
    it.update({"height": h, "latency": cost,
               "host": urllib.parse.urlparse(url).hostname or "",
               "cjk": bool(CJK.search(item["name"]))})
    return it


def sort_key(it):
    n = it["name"].upper()
    m = re.search(r"CCTV-?(\d+)(\+)?", n)
    if m:
        return (0, int(m.group(1)), 0 if m.group(2) else 1, n)
    order = {"央视": 0, "卫视": 1, "专题": 2, "地方": 3, "其他": 4}
    return (order.get(it["group"], 9), 999, 0, n)


# ------------------------------------------------------------------ 主流程
def build_channels():
    urls = []
    if os.path.exists(SRC):
        with open(SRC, encoding="utf-8", errors="ignore") as f:
            urls = [l.strip() for l in f if l.strip().startswith("http")]
    if not urls:
        log("sources.txt 里没有源地址")
        return []

    log(f"[1/4] 拉取 {len(urls)} 个源")
    cands = []
    for u in urls:
        try:
            body, _, final = fetch(u, timeout=25, limit=12 * 1024 * 1024)
            got = parse_playlist(body, final)[:PER_SOURCE_LIMIT]
            cands.extend(got)
            log(f"      OK  {len(got):>5} 条  <- {u[:70]}")
        except Exception as e:
            log(f"      跳过 {type(e).__name__}  <- {u[:70]}")

    seen, uniq, best_name = set(), [], {}
    for c in cands:
        name = clean_name(c["name"])
        if not name or is_noise(name):
            continue
        host = (urllib.parse.urlparse(c["url"]).hostname or "").lower()
        if any(b in host for b in HOST_BLACKLIST):
            continue
        k = norm_url_key(c["url"])
        if k in seen:
            continue
        seen.add(k)
        c["name"] = name[:40]
        c["key"] = chan_key(name)
        if not c["key"]:
            continue
        c["group"] = guess_group(name, c["attrs"].get("group", "")) or \
                     ("地方" if CJK.search(name) else "其他")
        best_name.setdefault(c["key"], c["name"])
        uniq.append(c)

    log(f"[2/4] 去重后 {len(uniq)} 条，开始测速验证")
    alive, done = [], 0
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        futs = [ex.submit(probe, c) for c in uniq]
        for fut in as_completed(futs):
            done += 1
            if done % 400 == 0:
                log(f"      进度 {done}/{len(uniq)}  可用 {len(alive)}")
            try:
                r = fut.result()
            except Exception:
                r = None
            if r:
                alive.append(r)

    ok_keys = {a["key"] for a in alive}
    retry = [c for c in uniq if c["group"] in ("央视", "卫视", "专题")
             and c["key"] not in ok_keys]
    if retry:
        log(f"      关键频道补测 {len(retry)} 条")
        with ThreadPoolExecutor(max_workers=12) as ex:
            for fut in as_completed([ex.submit(probe, c, 15) for c in retry]):
                try:
                    r = fut.result()
                except Exception:
                    r = None
                if r:
                    alive.append(r)

    log(f"[3/4] 可用 {len(alive)} 条")
    alive.sort(key=lambda x: (-x["height"], 0 if x["cjk"] else 1, x["latency"]))
    picked, per_chan, per_host = [], Counter(), Counter()
    for it in alive:
        if per_chan[it["key"]] >= MAX_PER_CHANNEL:
            continue
        if per_host[it["host"]] >= 4 and it["group"] in ("地方", "其他"):
            continue
        per_host[it["host"]] += 1
        per_chan[it["key"]] += 1
        it["name"] = best_name.get(it["key"], it["name"])
        picked.append(it)
    picked.sort(key=sort_key)
    return picked


def write_lists(picked, outdir):
    # m3u
    lines = ['#EXTM3U x-tvg-url="https://epg.112114.xyz/pp.xml"']
    for it in picked:
        label = it["name"] + (" 4K" if it["height"] >= 2160 else "")
        lines.append(f'#EXTINF:-1 tvg-name="{label}" group-title="{it["group"]}",{label}')
        lines.append(it["url"])
    open(os.path.join(outdir, "live.m3u"), "w", encoding="utf-8", newline="\n").write(
        "\n".join(lines) + "\n")

    # txt（TVBox 专用，它的直播代理只认这个格式）
    groups = OrderedDict((g, OrderedDict()) for g in ("央视", "卫视", "专题", "地方", "其他"))
    for it in picked:
        g = it["group"] if it["group"] in groups else "其他"
        groups[g].setdefault(it["name"], [])
        if it["url"] not in groups[g][it["name"]]:
            groups[g][it["name"]].append(it["url"])
    tl = []
    for g, items in groups.items():
        if not items:
            continue
        tl.append(f"{g},#genre#")
        for name, urls in items.items():
            tl.append(f"{name},{'#'.join(urls)}")
    # 基础频道单独存一份，足球脚本会基于它来合并
    open(os.path.join(outdir, "live_base.txt"), "w", encoding="utf-8", newline="\n").write(
        "\n".join(tl) + "\n")

    # 报告
    cnt = Counter(i["group"] for i in picked)
    with open(os.path.join(outdir, "report.txt"), "w", encoding="utf-8") as f:
        f.write(f"更新时间: {time.strftime('%Y-%m-%d %H:%M:%S')} UTC+8\n")
        f.write(f"收录 {len(picked)} 条线路\n分组: {dict(cnt)}\n\n")
        for it in picked:
            res = f'{it["height"]}p' if it["height"] else "未知"
            f.write(f'{it["group"]:<3} {it["name"][:26]:<28} {res:>6} {it["url"][:90]}\n')
    return cnt


def merge_live(outdir):
    """live.txt = 基础频道(live_base.txt) + 足球分组(football.txt)"""
    base_p = os.path.join(outdir, "live_base.txt")
    fb_p = os.path.join(outdir, "football.txt")
    out_p = os.path.join(outdir, "live.txt")
    parts = []
    if os.path.exists(base_p):
        parts.append(open(base_p, encoding="utf-8").read().rstrip("\n"))
    if os.path.exists(fb_p):
        fb = open(fb_p, encoding="utf-8").read().strip()
        rows = [l for l in fb.splitlines() if l.strip() and not l.startswith("#")
                and not l.endswith(",#genre#")]
        if rows:
            parts.append(fb)
            log(f"      合并足球分组：{len(rows)} 场")
    if not parts:
        return
    open(out_p, "w", encoding="utf-8", newline="\n").write("\n".join(parts) + "\n")
    log(f"      已生成 live.txt")


def write_tvbox_config(outdir):
    """把社区站点 + 我们自己的直播源合成一份配置"""
    raw = None
    for u in CONFIG_SOURCES:
        try:
            body, _, final = fetch(u, timeout=25, limit=16 * 1024 * 1024)
            d = json.loads(body)
            if d.get("sites"):
                raw = d
                log(f"      影视站点来源: {len(d['sites'])} 个")
                break
        except Exception as e:
            log(f"      配置源失败 {type(e).__name__}: {u[:60]}")
    if raw is None:
        raw = {"sites": [], "spider": ""}

    live_url = (PAGES + "live.txt") if PAGES else "http://127.0.0.1:8000/live.txt"
    raw["lives"] = [{
        "name": "央视卫视_自建",
        "type": 0,
        "url": live_url,
        "playerType": 1,
        "epg": "https://epg.112114.xyz/pp.xml",
    }]
    # spider 保持相对路径（播放器会按配置地址所在目录去解析）
    if not raw.get("spider"):
        raw["spider"] = "./jar/fan.txt"
    raw["_note"] = "直播源为自建并已测速；影视站点来自社区配置"
    open(os.path.join(outdir, "tvbox-tv.json"), "w", encoding="utf-8", newline="\n").write(
        json.dumps(raw, ensure_ascii=False, indent=1))
    log(f"      配置已生成，直播地址 -> {live_url}")
    return raw


def fetch_runtime(outdir):
    """下载影视爬虫内核 jar 和 js 依赖（已存在则跳过）"""
    todo = []
    for rel in RUNTIME_FILES:
        dst = os.path.join(outdir, rel.replace("/", os.sep))
        if not (os.path.exists(dst) and os.path.getsize(dst) > 200):
            todo.append(rel)
    if not todo:
        log("      运行时文件已齐，跳过下载")
        return
    log(f"      下载运行时文件 {len(todo)} 个")
    ok = 0
    for rel in todo:
        dst = os.path.join(outdir, rel.replace("/", os.sep))
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        for prefix in ("", "https://gh-proxy.com/"):
            try:
                req = urllib.request.Request(prefix + RUNTIME_BASE + urllib.parse.quote(rel),
                                             headers={"User-Agent": UA})
                data = urllib.request.urlopen(req, timeout=90, context=CTX).read()
                if len(data) > 100:
                    open(dst, "wb").write(data)
                    ok += 1
                    break
            except Exception:
                pass
    log(f"      完成 {ok}/{len(todo)}")


def main():
    os.makedirs(OUT, exist_ok=True)
    log("=" * 60)
    log(f"输出目录: {OUT}")
    log(f"Pages 地址: {PAGES or '(本地模式)'}")
    log("=" * 60)

    picked = build_channels()
    if not picked:
        log("没有可用频道，保留上次结果")
        return 1

    cnt = write_lists(picked, OUT)
    merge_live(OUT)
    write_tvbox_config(OUT)
    fetch_runtime(OUT)

    # Pages 不跑 Jekyll，避免下划线目录被忽略
    open(os.path.join(OUT, ".nojekyll"), "w").close()

    log("=" * 60)
    log(f"[4/4] 完成：{len(picked)} 条线路，分组 {dict(cnt)}")
    log(f"      文件已写入 {OUT}")
    log("=" * 60)
    return 0


if __name__ == "__main__":
    sys.exit(main())
