"""用本机 Chrome（无头）渲染 k8smanager 站点并取证。

- 使用已安装的 Google Chrome（channel="chrome"），不下载 Chromium、不改动用户浏览器会话
- 内网为自签证书：开启 ignore_https_errors 与 --ignore-certificate-errors
- 输出：标题、最终 URL、正文片段、品牌名是否出现 Ongrid、截图
"""

import json
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

URL = sys.argv[1] if len(sys.argv) > 1 else "https://k8smanager.opic-dev.ccoe.tech"
SHOT = Path(sys.argv[2]) if len(sys.argv) > 2 else Path(r"D:\github\deepseek.ai\3fs-vnext\docs\images\k8smanager-login.png")


def main() -> int:
    SHOT.parent.mkdir(parents=True, exist_ok=True)
    result = {}
    with sync_playwright() as p:
        browser = p.chromium.launch(
            channel="chrome",
            headless=True,
            args=["--ignore-certificate-errors", "--disable-gpu"],
        )
        context = browser.new_context(
            ignore_https_errors=True,
            viewport={"width": 1440, "height": 900},
            locale="zh-CN",
            timezone_id="Asia/Shanghai",
        )
        page = context.new_page()
        console_errors = []
        page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
        page.on("pageerror", lambda err: console_errors.append(str(err)))

        page.goto(URL, wait_until="networkidle", timeout=60000)
        page.wait_for_timeout(4000)

        body = page.inner_text("body")
        html = page.content()
        result["title"] = page.title()
        result["final_url"] = page.url
        result["body_head"] = body[:600]
        result["contains_ongrid_visible"] = "Ongrid" in body
        result["contains_ongrid_in_dom"] = "Ongrid" in html
        result["input_count"] = page.locator("input").count()
        result["button_texts"] = page.locator("button").all_inner_texts()[:8]
        result["console_errors"] = console_errors[:6]

        page.screenshot(path=str(SHOT), full_page=True)
        result["screenshot"] = str(SHOT)
        browser.close()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
