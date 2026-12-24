"""用本机 Chrome（无头）走完整登录流程并截图，验证后台页面可用。

前提：调用方临时关闭滑块验证码（security.login.captcha_enabled=false），
脚本结束后由调用方恢复，避免为了自动化而长期降低安全强度。
"""

import json
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "https://k8smanager.opic-dev.ccoe.tech"
USER = sys.argv[2] if len(sys.argv) > 2 else "admin"
PASSWORD = sys.argv[3] if len(sys.argv) > 3 else "admin123"
SHOT = Path(sys.argv[4]) if len(sys.argv) > 4 else Path(
    r"D:\github\deepseek.ai\3fs-vnext\docs\images\k8smanager-dashboard.png")


def main() -> int:
    SHOT.parent.mkdir(parents=True, exist_ok=True)
    out = {}
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome", headless=True,
                                    args=["--ignore-certificate-errors", "--disable-gpu"])
        ctx = browser.new_context(ignore_https_errors=True, viewport={"width": 1600, "height": 1000},
                                  locale="zh-CN", timezone_id="Asia/Shanghai")
        page = ctx.new_page()
        errors = []
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: errors.append(str(e)))

        page.goto(f"{BASE}/login", wait_until="networkidle", timeout=60000)
        page.wait_for_timeout(1500)
        out["login_url"] = page.url
        out["login_title"] = page.title()

        inputs = page.locator("input")
        out["input_count"] = inputs.count()
        inputs.nth(0).fill(USER)
        # 密码框：优先 type=password
        pwd = page.locator("input[type=password]")
        target = pwd.first if pwd.count() else inputs.nth(1)
        target.fill(PASSWORD)
        page.wait_for_timeout(300)

        clicked = False
        for label in ("登录", "登 录", "立即登录"):
            btn = page.get_by_role("button", name=label)
            if btn.count():
                btn.first.click()
                clicked = True
                break
        if not clicked:
            page.locator("button").last.click()
        out["clicked_login"] = clicked

        page.wait_for_timeout(6000)
        try:
            page.wait_for_load_state("networkidle", timeout=20000)
        except Exception:
            pass
        out["final_url"] = page.url
        out["final_title"] = page.title()
        body = page.inner_text("body")
        out["body_head"] = body[:700]
        out["still_has_password_input"] = page.locator("input[type=password]").count() > 0
        out["console_errors"] = errors[:8]
        page.screenshot(path=str(SHOT), full_page=True)
        out["screenshot"] = str(SHOT)
        browser.close()
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
