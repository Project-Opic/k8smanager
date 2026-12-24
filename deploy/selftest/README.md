# 浏览器自测脚本（Chrome）

用 **headless Chrome** 对运行中的平台做冒烟验收：品牌检查、登录流程、全量页面渲染 + 控制台错误。

## 依赖

```bash
python -m pip install playwright requests
# 复用已安装的 Google Chrome（channel="chrome"），无需下载 Chromium
```

`browser-use` 的 `Browser(kind="chromium", executable_path=...)` 也能起同一份 Chrome，
但 v1 的公开 API 面向 LLM Agent（`Agent` 需要模型凭据），确定性断言仍以 playwright 调用最直接。

## 脚本

| 脚本 | 作用 |
|---|---|
| `browser_selftest.py <base> [shot]` | 未登录页：标题、正文、DOM 中是否出现旧品牌、输入框数量、console 错误、截图 |
| `browser_login_test.py <base> <user> <pwd> [shot]` | 走完登录并截图，用于验证账号与后台首屏 |
| `browser_all_pages.py <base> [shot_dir]` | 从 `/api/v1/public/navigation` 取权威页面清单，逐页打开并截图 |

```bash
python deploy/selftest/browser_selftest.py https://k8smanager.opic-dev.ccoe.tech
python deploy/selftest/browser_all_pages.py https://k8smanager.opic-dev.ccoe.tech out/pages
```

全部脚本都带 `ignore_https_errors`（内网自签证书）、`headless=True`、独立上下文，
不会碰到你正在使用的浏览器会话。

## 登录类用例的前置条件（验证码）

平台默认开启滑块验证码，脚本无法自动求解。登录类脚本有两种用法：

1. **人工方式**：在浏览器里正常登录（划滑块）；脚本适用于自动化回归时，
2. **临时关闭**（仅限内网测试窗口）：把系统设置 `security.login` 的
   `captcha_enabled` / `slider_captcha_enabled` 置为 `false`，跑完**立即恢复**。
   该设置存在数据库里，改动需要平台管理权限，脚本刻意不内置开关逻辑。

> 冒烟结束后请确认 `GET /api/v1/public/platform` 返回的
> `captcha_enabled` / `slider_captcha_enabled` 已恢复为 `true`。

## 输出

- 逐页结果 JSON（stdout）：`rendered`、`final_url`、首屏文本、`console_errors`
- 截图：默认落在调用方指定目录（建议 `docs/images/` 下的独立子目录）

## 已知限制

1. 无头 Chrome 与真实浏览器在字体/图表渲染上可能略有差异，截图用于功能核验而非像素比对。
2. 依赖登录态的页面在**未接入集群**时部分子菜单不显示（如集群资源、工作负载），
   属产品设计，脚本按导航接口返回的清单遍历。
3. 若目标环境禁止无头浏览器，请改用真实浏览器配合 `headless=False`（会弹出窗口）。
