"""全量页面自测：从 /api/v1/public/navigation 取权威页面清单，用本机 Chrome 逐页打开。

流程：
1) 直接用 HTTP 登录拿 token（调用方需临时关闭滑块验证码）
2) 拉取导航，得到所有 pages[].path
3) headless Chrome 登录一次，然后逐个 goto 每个 path
4) 记录 URL / 标题 / 首屏文本 / console 错误，并对每页截图

前提：调用方在运行前后切换 security.login.captcha_enabled。
"""

import json
import sys
from pathlib import Path

import requests
import urllib3
from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "https://k8smanager.opic-dev.ccoe.tech"
SHOT_DIR = Path(sys.argv[2]) if len(sys.argv) > 2 else Path(r"D:\github\deepseek.ai\3fs-vnext\docs\images\k8smanager-pages")

urllib3.disable_warnings()


def fetch_paths() -> list:
    """登录并返回 [(菜单名, 页面名, 路径, [别名...])]。"""
    token = requests.post(
        f"{BASE}/api/v1/auth/login",
        json={"username": "admin", "password": "admin123"},
        verify=False, timeout=20,
    ).json()["access"]
    nav = requests.get(
        f"{BASE}/api/v1/public/navigation",
        headers={"Authorization": f"Bearer {token}"},
        verify=False, timeout=20,
    ).json()
    rows = []
    for menu in nav.get("items") or []:
        for page in menu.get("pages") or []:
            path = page.get("path") or ""
            if not path:
                continue
            rows.append((menu.get("name"), page.get("name"), path,
                         [a.get("path") for a in page.get("aliases") or [] if a.get("path")]))
    return rows


def main() -> int:
    SHOT_DIR.mkdir(parents=True, exist_ok=True)
    rows = fetch_paths()
    report = {"total": len(rows), "pages": [], "console_errors": []}

    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome", headless=True,
                                    args=["--ignore-certificate-errors", "--disable-gpu"])
        ctx = browser.new_context(ignore_https_errors=True, viewport={"width": 1600, "height": 1000},
                                  locale="zh-CN", timezone_id="Asia/Shanghai")
        page = ctx.new_page()
        page.on("console", lambda m: report["console_errors"].append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: report["console_errors"].append(str(e)))

        page.goto(f"{BASE}/login", wait_until="networkidle", timeout=60000)
        page.locator("input").nth(0).fill("admin")
        page.locator("input[type=password]").first.fill("admin123")
        page.get_by_role("button", name="登录").first.click()
        page.wait_for_timeout(5000)

        for index, (menu, name, path, aliases) in enumerate(rows, start=1):
            entry = {"menu": menu, "name": name, "path": path, "aliases": aliases}
            try:
                page.goto(f"{BASE}{path}", wait_until="networkidle", timeout=45000)
                page.wait_for_timeout(2500)
                entry["final_url"] = page.url
                text = page.inner_text("body")
                entry["headings"] = [line.strip() for line in text.splitlines() if line.strip()][:6]
                entry["rendered"] = "/login" not in page.url and len(text) > 50
                shot = SHOT_DIR / f"{index:02d}-{path.strip('/').replace('/', '-')}.png"
                page.screenshot(path=str(shot), full_page=True)
                entry["screenshot"] = str(shot)
            except Exception as exc:
                entry["rendered"] = False
                entry["error"] = str(exc)[:160]
            report["pages"].append(entry)

        browser.close()

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
