#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
周末足球直播抓取（GitHub Actions 定时版）
把「当前正在直播」的比赛抓成 TVBox 的直播分组，合并进 docs/live.txt。

流程：首页解析场次 -> 挑直播中的 -> 无头浏览器渲染播放页 -> 提取真实 m3u8
      -> 逐个验证能拉流 -> 写入 docs/football.txt -> 与 docs/live_base.txt 合并成 docs/live.txt
"""

import os
import re
import sys
import ssl
import json
import time
import shutil
import urllib.parse
import urllib.request
import subprocess

HERE = os.path.dirname(os.path.abspath(__file__))
OUTDIR = os.environ.get("OUTPUT_DIR") or os.path.join(HERE, "docs")
OUT_FB = os.path.join(OUTDIR, "football.txt")

BASE = "https://www.88kanqiu.cx"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE

RENDER_WAIT = 8          # 每个播放页等待秒数
MAX_MATCHES = 14         # 单次最多处理几场


def log(*a):
    print(*a, flush=True)


def http_get(url, timeout=25, headers=None, raw=False):
    h = {"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
        data = r.read()
    return data if raw else data.decode("utf-8", "ignore")


# ---------------------------------------------------------------- 首页解析
def parse_home(html):
    out, seen = [], set()
    for block in re.split(r'<li class="list-group-item', html)[1:]:
        m = re.search(r'data-id="(\d+)"', block)
        if not m:
            continue
        mid = m.group(1)
        if mid in seen:
            continue
        seen.add(mid)
        teams = re.findall(r'class="team-name"[^>]*>\s*([^<]+)</span>', block)
        teams = [t.strip() for t in teams if t.strip() and t.strip() != "VS"]
        if "直播中" in block:
            status = "直播中"
        elif "未开始" in block:
            status = "未开始"
        else:
            status = "已结束"
        name = "vs".join(teams[:2]) if len(teams) >= 2 else (teams[0] if teams else f"场次{mid}")
        out.append({"id": mid, "name": name, "status": status})
    return out


# ---------------------------------------------------------------- 渲染
class Renderer:
    def __init__(self):
        self.mode = self.exe = self.browser = self.pw = None
        try:
            from playwright.sync_api import sync_playwright
            self.pw = sync_playwright().start()
            self.browser = self.pw.chromium.launch(
                args=["--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage"])
            self.mode = "playwright"
            log("      渲染引擎: playwright")
            return
        except Exception as e:
            log(f"      playwright 不可用（{type(e).__name__}）")
        for c in (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                  r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
                  r"C:\Program Files\Google\Chrome\Application\chrome.exe"):
            if os.path.exists(c):
                self.exe, self.mode = c, "subprocess"
                log(f"      渲染引擎: {os.path.basename(c)}")
                return
        for n in ("chromium", "chromium-browser", "google-chrome", "msedge"):
            p = shutil.which(n)
            if p:
                self.exe, self.mode = p, "subprocess"
                log(f"      渲染引擎: {n}")
                return
        log("      没有可用的无头浏览器")

    def render(self, url):
        if self.mode == "playwright":
            ctx = self.browser.new_context(user_agent=UA, viewport={"width": 1280, "height": 800})
            page = ctx.new_page()
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=RENDER_WAIT * 1000)
                page.wait_for_timeout(2500)
                return page.content()
            except Exception:
                return ""
            finally:
                page.close()
                ctx.close()
        if self.mode == "subprocess":
            try:
                p = subprocess.run(
                    [self.exe, "--headless=new", "--disable-gpu", "--no-sandbox",
                     "--virtual-time-budget=%d" % (RENDER_WAIT * 1000), "--dump-dom", url],
                    capture_output=True, timeout=RENDER_WAIT + 30)
                return p.stdout.decode("utf-8", "ignore")
            except Exception:
                return ""
        return ""

    def close(self):
        try:
            if self.browser:
                self.browser.close()
            if self.pw:
                self.pw.stop()
        except Exception:
            pass


# ---------------------------------------------------------------- 流提取
STREAM_RE = re.compile(r"play\.88player\.top/m3u8\.html\?url=([^\"'&\s<>]+)")


def extract_streams(dom):
    urls = []
    for enc in STREAM_RE.findall(dom or ""):
        real = urllib.parse.unquote(enc)
        if real.startswith("http") and real not in urls:
            urls.append(real)
    for m in re.findall(r'https?://[^\s"\'<>]+?\.m3u8[^\s"\'<>]*', dom or ""):
        if "88player.top" not in m and m not in urls:
            urls.append(m)
    return urls


def check_stream(url):
    """验证能不能拉，返回 (ok, 分辨率)"""
    try:
        body = http_get(url, timeout=12)
    except Exception:
        return False, ""
    if "#EXTM3U" not in body:
        return False, ""
    m = re.search(r"RESOLUTION=(\d+x\d+)", body)
    return True, (m.group(1) if m else "")


# ---------------------------------------------------------------- 合并
def merge_into_live():
    base_p = os.path.join(OUTDIR, "live_base.txt")
    live_p = os.path.join(OUTDIR, "live.txt")
    base = ""
    if os.path.exists(base_p):
        base = open(base_p, encoding="utf-8").read().rstrip("\n")
    elif os.path.exists(live_p):
        # 还没有 base 文件时，从现有 live.txt 里剥掉足球分组当基础
        out, skip = [], False
        for line in open(live_p, encoding="utf-8").read().splitlines():
            if line.startswith("足球直播,#genre#"):
                skip = True
                continue
            if skip and line.endswith(",#genre#"):
                skip = False
            if not skip:
                out.append(line)
        base = "\n".join(out).strip()

    fb = ""
    if os.path.exists(OUT_FB):
        fb = open(OUT_FB, encoding="utf-8").read().strip()
        rows = [l for l in fb.splitlines() if l.strip() and not l.endswith(",#genre#")]
        if rows:
            log(f"      合并 {len(rows)} 场进 live.txt")
        else:
            fb = ""

    parts = [p for p in (base, fb) if p]
    if parts:
        open(live_p, "w", encoding="utf-8", newline="\n").write("\n".join(parts) + "\n")


# ---------------------------------------------------------------- 主流程
def main():
    os.makedirs(OUTDIR, exist_ok=True)
    log("=" * 60)
    log("周末足球直播抓取")
    log("=" * 60)

    try:
        html = http_get(BASE + "/")
    except Exception as e:
        log(f"首页拉取失败: {type(e).__name__} — 保留上一次结果")
        return 0

    matches = parse_home(html)
    live = [m for m in matches if m["status"] == "直播中"]
    log(f"[1/4] 共 {len(matches)} 场，直播中 {len(live)} 场")
    for m in live[:12]:
        log(f"      {m['name']}")

    if not live:
        log("      当前没有直播中的场次 —— 清空足球分组")
        open(OUT_FB, "w", encoding="utf-8", newline="\n").write("")
        merge_into_live()
        return 0

    renderer = Renderer()
    if not renderer.mode:
        log("      无渲染引擎，跳过")
        return 0

    log(f"[2/4] 渲染播放页（最多 {MAX_MATCHES} 场）")
    collected = []
    try:
        for m in live[:MAX_MATCHES]:
            dom = renderer.render(f"{BASE}/live/{m['id']}/play")
            streams = extract_streams(dom)
            if streams:
                collected.append({"name": m["name"], "urls": streams})
                log(f"      {m['name']}  抓到 {len(streams)} 条线路")
            else:
                log(f"      {m['name']}  无播放地址")
    finally:
        renderer.close()

    log(f"[3/4] 验证线路")
    good = []
    for c in collected:
        ok_urls = []
        for u in c["urls"]:
            ok, info = check_stream(u)
            if ok:
                ok_urls.append(u)
                log(f"      OK  {c['name'][:22]:<24} {info:<10} {u[:64]}")
        if ok_urls:
            good.append({"name": c["name"], "urls": ok_urls[:4]})

    log(f"[4/4] 可播 {len(good)} 场")
    lines = ["足球直播,#genre#"] if good else []
    for g in good:
        nm = re.sub(r"[,\n\r]", " ", g["name"])[:40]
        lines.append(f"{nm},{'#'.join(g['urls'])}")
    open(OUT_FB, "w", encoding="utf-8", newline="\n").write("\n".join(lines) + ("\n" if lines else ""))
    merge_into_live()
    log(f"      完成，写入 {OUT_FB}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
