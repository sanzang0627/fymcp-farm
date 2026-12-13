#!/usr/bin/env python3
"""验证 CDP 接管通道可用（自包含，跑完自动清理，不留进程）。

做法：用临时 profile 起一个 headless Chrome 开 9222，用 connect_over_cdp 接上去，
读 navigator 指纹特征，然后 terminate。证明 registrar 的 cdp 分支真的能工作。

用法：  ./.venv/bin/python _cdp_probe.py
"""
from __future__ import annotations

import asyncio
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
PORT = 9333


def port_open(p: int, host: str = "127.0.0.1") -> bool:
    with socket.socket() as s:
        s.settimeout(0.4)
        return s.connect_ex((host, p)) == 0


async def main() -> int:
    if not os.path.exists(CHROME):
        print("未装 Chrome，跳过")
        return 0

    profile = tempfile.mkdtemp(prefix="cdpprobe_")
    proc = subprocess.Popen(
        [CHROME, "--headless=new", f"--remote-debugging-port={PORT}",
         f"--user-data-dir={profile}", "--no-first-run",
         "--no-default-browser-check", "--no-sandbox",
         "--disable-dev-shm-usage", "--disable-gpu", "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )

    try:
        for _ in range(50):
            if port_open(PORT):
                break
            time.sleep(0.2)
        else:
            print("Chrome 调试端口没起来")
            return 1

        from playwright.async_api import async_playwright

        async with async_playwright() as p:
            b = await p.chromium.connect_over_cdp(f"http://127.0.0.1:{PORT}")
            ctx = b.contexts[0]
            # headless=new 下新建 target 容易崩，优先复用已有标签页
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            await page.goto("about:blank")
            info = await page.evaluate("""() => {
                const c = document.createElement('canvas');
                const g = c.getContext('webgl');
                let gl = 'n/a';
                try {
                    const d = g.getExtension('WEBGL_debug_renderer_info');
                    gl = g.getParameter(d.UNMASKED_RENDERER_WEBGL);
                } catch (e) {}
                return {
                    ua: navigator.userAgent,
                    webdriver: navigator.webdriver,
                    cores: navigator.hardwareConcurrency,
                    plugins: navigator.plugins.length,
                    gl: gl
                };
            }""")
            print("CDP 接管成功")
            print("  浏览器版本 :", b.version)
            print("  UA         :", info["ua"])
            print("  webdriver  :", info["webdriver"], "(应 None)")
            print("  逻辑核心   :", info["cores"])
            print("  plugins    :", info["plugins"])
            print("  GPU        :", info["gl"])
            await page.close()
            ok = info["webdriver"] in (None, False, 0)
            print("\n结论:", "PASS —— 真实 Chrome 无自动化标志" if ok else "有 webdriver 标志")
            return 0 if ok else 1
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except Exception:
            proc.kill()
        shutil.rmtree(profile, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
