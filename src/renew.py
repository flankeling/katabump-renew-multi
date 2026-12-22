#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
KataBump free-plan server auto-renewal.

Why this exists
---------------
KataBump free servers expire every 4 days. The dashboard only permits renewal
within the last 2 days before expiry, and a suspended server is permanently
deleted 1 day later. A "run every 4 days" cron therefore has zero tolerance
for a delayed GitHub Actions run or one failed Cloudflare challenge.

Design decisions
----------------
* Run several times per day. "Not due yet" is a normal SKIP, never a failure.
* Only failures that happen close to (or past) the expiry date escalate to a
  red workflow + urgent notification. Failures while the server is safely far
  from expiry are logged as warnings, so you don't get 3 false alarms a day.
* Attach to a REAL Chrome over CDP. No bundled Chromium, no third-party
  browser extensions (an extension with access to all pages can read the
  password field). Turnstile is clicked with browser-level CDP mouse events.
* Credentials live only in GitHub Secrets, are masked in the runner log, and
  are never written to artifacts, screenshots filenames, or heartbeat commits.

Exit codes: 0 = all good / skipped, 1 = needs attention near expiry, 2 = config error.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

# Playwright is imported lazily inside run() so that "--self-test" can validate
# the configuration on any machine without the browser dependency installed.
if TYPE_CHECKING:
    from playwright.async_api import Browser, BrowserContext, Page

ROOT = Path(__file__).resolve().parent.parent
ARTIFACT_DIR = ROOT / "artifacts"
STATE_DIR = ROOT / "state"

LOGIN_URL = "https://dashboard.katabump.com/auth/login"
DASHBOARD_URL = "https://dashboard.katabump.com/dashboard"
ALLOWED_HOST = "dashboard.katabump.com"

# Cloudflare's Turnstile renders its checkbox inside a closed shadow root.
# This hook (injected before any page script runs) records the checkbox centre
# as a ratio of the iframe viewport, so we can click it with real CDP mouse
# events from the top-level page instead of a synthetic JS .click().
TURNSTILE_HOOK = r"""
(() => {
  if (window.self === window.top) return;
  try {
    const sx = 800 + Math.floor(Math.random() * 400);
    const sy = 400 + Math.floor(Math.random() * 200);
    Object.defineProperty(MouseEvent.prototype, 'screenX', { value: sx });
    Object.defineProperty(MouseEvent.prototype, 'screenY', { value: sy });
  } catch (e) {}
  try {
    const original = Element.prototype.attachShadow;
    Element.prototype.attachShadow = function (init) {
      const root = original.call(this, init);
      if (root) {
        const probe = () => {
          const cb = root.querySelector('input[type="checkbox"]');
          if (!cb) return false;
          const r = cb.getBoundingClientRect();
          if (r.width > 0 && r.height > 0 && window.innerWidth > 0 && window.innerHeight > 0) {
            window.__turnstile_data = {
              xRatio: (r.left + r.width / 2) / window.innerWidth,
              yRatio: (r.top + r.height / 2) / window.innerHeight
            };
            return true;
          }
          return false;
        };
        if (!probe()) {
          const mo = new MutationObserver(() => { if (probe()) mo.disconnect(); });
          mo.observe(root, { childList: true, subtree: true });
        }
      }
      return root;
    };
  } catch (e) {}
})();
"""

DATE_RE = re.compile(
    r"(\d{4}-\d{2}-\d{2}|\d{1,2}[/-]\d{1,2}[/-]\d{4}|[A-Z][a-z]+\s+\d{1,2},?\s+\d{4})"
)

RENEW_BUTTON_SELECTORS = [
    'button[data-bs-target="#renew-modal"]',
    'button:has-text("Renew")',
    'a:has-text("Renew")',
]

NOT_DUE_RE = re.compile(
    r"can't renew your server yet|you will be able to|renew-error|"
    r"pas encore|renouveler.*plus tard|trop t[oô]t",
    re.I,
)
CAPTCHA_RE = re.compile(
    r"please complete the captcha|captcha.*(invalid|required|expired)|"
    r"verify you are human|vérifiez que vous",
    re.I,
)
LOGIN_FAIL_RE = re.compile(
    r"incorrect password|invalid credentials|mot de passe incorrect|"
    r"identifiants incorrects",
    re.I,
)
# 防止把模板占位符原样粘进 Secret（这类错误会伪装成"密码错误"）
PLACEHOLDER_RE = re.compile(
    r"^<[^>]*>$|^(?:replace|change|your|fill)[_\- ]?(?:me|password|this|it)$|"
    r"^(?:\u5bc6\u7801|\u5360\u4f4d\u7b26|xxx+)$",
    re.I,
)
SERVER_GONE_RE = re.compile(
    r"server (is|has been) suspended|permanently deleted|has been deleted",
    re.I,
)

OK_STATUSES = {"RENEWED", "NOT_DUE", "SKIPPED_DRY_RUN"}
WARN_STATUSES = {"MAYBE_RENEWED", "NO_BUTTON", "NO_MODAL", "NO_CONFIRM", "UNKNOWN"}


def log(message: str, level: str = "INFO") -> None:
    ts = datetime.now(timezone.utc).strftime("%H:%M:%S")
    print(f"[{ts}] {level:<7} {message}", flush=True)


def mask(value: str) -> None:
    """Ask the Actions runner to redact a secret from all subsequent logs."""
    if value and len(value) >= 3:
        print(f"::add-mask::{value}", flush=True)


@dataclass
class Account:
    label: str
    email: str
    password: str
    server_url: str | None = None


def load_accounts() -> list[Account]:
    """Accept either KB_ACCOUNTS (JSON) or the simple KB_EMAIL/KB_PASSWORD pair."""
    raw = os.environ.get("KB_ACCOUNTS", "").strip()
    items: list = []
    if raw:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise SystemExit(f"KB_ACCOUNTS 不是合法 JSON: {exc}")
        if isinstance(data, dict):
            data = data.get("accounts", [data])
        if not isinstance(data, list):
            raise SystemExit('KB_ACCOUNTS 必须是数组，或 {"accounts": [...]}')
        items = data
    else:
        email = os.environ.get("KB_EMAIL", "").strip()
        password = os.environ.get("KB_PASSWORD", "").strip()
        if email and password:
            items = [{
                "email": email,
                "password": password,
                "server_url": os.environ.get("KB_SERVER_URL", "").strip() or None,
            }]

    if not items:
        raise SystemExit("未配置账号：请设置 Secret KB_ACCOUNTS（或 KB_EMAIL + KB_PASSWORD）")

    accounts: list[Account] = []
    for index, item in enumerate(items, 1):
        if not isinstance(item, dict):
            raise SystemExit(f"第 {index} 个账号配置不是 JSON 对象")
        email = str(item.get("email") or item.get("username") or "").strip()
        password = str(item.get("password") or "").strip()
        server_url = str(item.get("server_url") or item.get("url") or "").strip() or None
        if not email or not password:
            raise SystemExit(f"第 {index} 个账号缺少 email / password")
        if PLACEHOLDER_RE.search(password):
            raise SystemExit(
                f"第 {index} 个账号的 password 仍是模板占位符（带尖括号的那种）。"
                "请到 GitHub → Settings → Secrets → KB_ACCOUNTS，"
                "把整段值里的占位符全部换成真实密码，不要保留尖括号。"
            )
        # Never let a mistyped (or tampered) Secret send credentials elsewhere.
        if server_url and not server_url.startswith(f"https://{ALLOWED_HOST}/"):
            raise SystemExit(
                f"第 {index} 个账号的 server_url 必须是 https://{ALLOWED_HOST}/ 下的链接"
            )
        label = re.sub(r"[^A-Za-z0-9_-]", "_", str(item.get("label") or f"account_{index}"))[:40]
        accounts.append(Account(label=label, email=email, password=password, server_url=server_url))
    # Single-account test switch: limit how many accounts to process.
    try:
        _limit = int(os.environ.get("ACCOUNT_LIMIT", "0").strip() or 0)
    except ValueError:
        _limit = 0
    if _limit > 0 and len(accounts) > _limit:
        log(f"测试模式：只处理前 {_limit}/{len(accounts)} 个账号")
        accounts = accounts[:_limit]
    return accounts


def find_chrome() -> str | None:
    override = os.environ.get("KB_CHROME_PATH", "").strip()
    if override and Path(override).exists():
        return override
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome"):
        found = shutil.which(name)
        if found:
            return found
    for candidate in (
        "/usr/bin/google-chrome",
        "/opt/google/chrome/chrome",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ):
        if Path(candidate).exists():
            return candidate
    return None


def build_proxy_arg() -> str | None:
    proxy = (os.environ.get("KB_PROXY", "").strip()
             or os.environ.get("HTTP_PROXY", "").strip()
             or os.environ.get("http_proxy", "").strip())
    if not proxy:
        return None
    if "@" in proxy:
        # Chrome cannot authenticate --proxy-server from the command line.
        # Strip credentials so they never appear in the process list.
        proxy = proxy.split("@", 1)[1]
        log("KB_PROXY 含账号密码，已剥离认证部分；请在代理侧改用 IP 白名单认证", "WARN")
    if not proxy.startswith(("http://", "https://", "socks5://", "socks://")):
        proxy = "http://" + proxy
    return proxy


def launch_chrome(executable: str, port: int, user_data_dir: Path) -> subprocess.Popen:
    args = [
        executable,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={user_data_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--no-sandbox",
        "--disable-setuid-sandbox",
        "--disable-dev-shm-usage",
        "--disable-gpu",
        "--window-size=1440,900",
        "--window-position=0,0",
        "--disable-blink-features=AutomationControlled",
        "--lang=en-US",
        "about:blank",
    ]
    proxy = build_proxy_arg()
    if proxy:
        args.insert(1, f"--proxy-server={proxy}")
        log(f"使用代理 {proxy.split('//')[-1]}")
    if os.environ.get("KB_HEADLESS", "").strip() == "1":
        args.insert(1, "--headless=new")
        log("无头模式（过盾成功率低于 Xvfb 有头模式）", "WARN")
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.time() + 45
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=2) as resp:
                if resp.status == 200:
                    log("Chrome CDP 已就绪")
                    return proc
        except Exception:
            pass
        if proc.poll() is not None:
            break
        time.sleep(0.5)
    raise RuntimeError("Chrome 未能启动远程调试端口（检查 xvfb-run / 依赖是否齐全）")


async def find_turnstile_target(page: Page) -> tuple[float, float] | None:
    for frame in page.frames:
        try:
            data = await frame.evaluate("() => window.__turnstile_data || null")
            if not data:
                continue
            element = await frame.frame_element()
            if element is None:
                continue
            box = await element.bounding_box()
            if not box:
                continue
            x = box["x"] + box["width"] * float(data["xRatio"])
            y = box["y"] + box["height"] * float(data["yRatio"])
            return x, y
        except Exception:
            continue
    return None


async def cdp_click(page: Page, context: BrowserContext, x: float, y: float) -> None:
    """Dispatch real browser-level mouse events, with a human-ish approach path."""
    session = await context.new_cdp_session(page)
    try:
        start_x = x + random.uniform(70, 150)
        start_y = y + random.uniform(45, 110)
        steps = random.randint(6, 12)
        for step in range(1, steps + 1):
            t = step / steps
            await session.send("Input.dispatchMouseEvent", {
                "type": "mouseMoved",
                "x": start_x + (x - start_x) * t + random.uniform(-1.5, 1.5),
                "y": start_y + (y - start_y) * t + random.uniform(-1.5, 1.5),
            })
            await asyncio.sleep(random.uniform(0.012, 0.035))
        await asyncio.sleep(random.uniform(0.08, 0.22))
        await session.send("Input.dispatchMouseEvent", {
            "type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1,
        })
        await asyncio.sleep(random.uniform(0.05, 0.13))
        await session.send("Input.dispatchMouseEvent", {
            "type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1,
        })
    finally:
        await session.detach()


async def solve_turnstile(page: Page, context: BrowserContext, max_wait: float = 15) -> bool | None:
    """True = solved, False = clicked but not verified, None = no challenge present."""
    deadline = time.time() + max_wait
    while time.time() < deadline:
        target = await find_turnstile_target(page)
        if target:
            log("检测到 Turnstile，发送真实鼠标点击")
            await cdp_click(page, context, *target)
            for _ in range(14):
                try:
                    solved = await page.evaluate("""() => {
                      const el = document.querySelector('input[name="cf-turnstile-response"]');
                      return !!(el && el.value && el.value.length > 20);
                    }""")
                    if solved:
                        log("Turnstile 验证通过")
                        return True
                except Exception:
                    pass
                await asyncio.sleep(0.7)
            return False
        await asyncio.sleep(0.6)
    return None


async def turnstile_ready(page: Page) -> bool:
    """True = 没有挑战，或 cf-turnstile-response 已填充。"""
    try:
        return bool(await page.evaluate("""() => {
          const el = document.querySelector('input[name="cf-turnstile-response"]');
          return !el || !!(el.value && el.value.length > 20);
        }"""))
    except Exception:
        return True


async def page_text(page: Page) -> str:
    try:
        text = await page.locator("body").inner_text(timeout=5000)
    except Exception:
        return ""
    return re.sub(r"\s+", " ", text)[:4000]


# KataBump 面板并不显示 "Expiry"，而是用红色横幅给出下次可续期时间：
#   "You can't renew your server yet. You will be able to as of 16 November (in 2 day(s))."
# 横幅文本也可能出现在 URL 的 renew-error 参数里（+ / %XX 编码）。
RENEW_WINDOW_RE = re.compile(
    r"as of\s+([A-Za-z0-9 ,\-/]+?)\s*\(in\s+(\d+)\s*day", re.I
)
AS_OF_RE = re.compile(r"as of\s+([A-Za-z0-9 ,\-/]{3,40})", re.I)


def parse_renew_window(text: str, url: str = "") -> tuple[str | None, int | None]:
    """Return (next renewable date text, days until renewable)."""
    decoded = urllib.parse.unquote_plus(url)
    for source in (text, url, decoded):
        found = RENEW_WINDOW_RE.search(source)
        if found:
            return found.group(1).strip(" .,;-/"), int(found.group(2))
    for source in (text, decoded):
        found = AS_OF_RE.search(source)
        if found:
            return found.group(1).strip(" .,;-/"), None
    return None, None


def window_text(when: str | None, days: int | None) -> str:
    if when and days is not None:
        return f"平台提示 {when} 起可续期，还要等 {days} 天"
    if when:
        return f"平台提示 {when} 起可续期"
    return "平台未给出具体可续期时间"


async def read_expiry(page: Page) -> str | None:
    try:
        html = await page.content()
    except Exception:
        html = ""
    match = re.search(r"Expiry[^<]{0,80}?" + DATE_RE.pattern, html, re.I)
    if match:
        return match.group(1).strip()
    try:
        text = await page.locator("body").inner_text(timeout=5000)
    except Exception:
        return None
    for line in text.splitlines():
        if re.search(r"expiry|expires", line, re.I):
            found = DATE_RE.search(line)
            if found:
                return found.group(1)
    return None


def days_left(expiry: str | None) -> int | None:
    if not expiry:
        return None
    try:
        target = datetime.strptime(expiry, "%Y-%m-%d").date()
        return (target - datetime.now(timezone.utc).date()).days
    except (ValueError, TypeError):
        return None


async def wait_cloudflare_interstitial(page: Page, context: BrowserContext) -> None:
    for _ in range(10):
        try:
            title = (await page.title()).lower()
        except Exception:
            title = ""
        if "just a moment" not in title and "attention required" not in title:
            return
        log("Cloudflare 全屏盾，等待验证...")
        await solve_turnstile(page, context, max_wait=12)
        await asyncio.sleep(1.5)
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=8000)
        except Exception:
            pass


async def login(page: Page, context: BrowserContext, account: Account) -> None:
    await page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60000)
    await wait_cloudflare_interstitial(page, context)

    email_loc = page.locator('input[name="email"], input[type="email"], #email').first
    await email_loc.wait_for(state="visible", timeout=25000)
    await email_loc.fill(account.email)
    await asyncio.sleep(random.uniform(0.2, 0.5))
    await page.locator('input[name="password"], input[type="password"], #password').first.fill(
        account.password
    )
    await asyncio.sleep(random.uniform(0.2, 0.5))

    # 登录页带 Turnstile；机房 IP 下单次点击经常不生效，最多重试 3 轮。
    for attempt in range(3):
        result = await solve_turnstile(page, context, max_wait=6)
        # None = 页面根本没有挑战；True = 已验证；False = 点了但没通过。
        if result is not False and await turnstile_ready(page):
            break
        log(f"登录页 Turnstile 第 {attempt + 1} 轮未通过，重试", "WARN")
        await asyncio.sleep(0.8)
    else:
        log("登录页 Turnstile 仍未通过，提交可能被平台拒绝", "WARN")

    submitted = False
    for selector in ('button#submit', 'button[type="submit"]',
                     'button:has-text("Login")', 'button:has-text("Sign in")'):
        candidate = page.locator(selector).first
        try:
            await candidate.wait_for(state="visible", timeout=2500)
            await candidate.click()
            submitted = True
            break
        except Exception:
            continue
    if not submitted:
        raise RuntimeError("登录页找不到提交按钮（页面结构可能已变化）")

    for _ in range(35):
        url = page.url
        text = await page_text(page)
        captcha = CAPTCHA_RE.search(text)
        if captcha:
            raise RuntimeError(
                "登录被平台拒绝：页面提示验证码未通过（"
                f'"{captcha.group(0)}"）。多半是 GitHub 机房 IP 的 Turnstile 没过，'
                "可配 Secret KB_PROXY 后重试；详见 Artifacts 里的登录页截图。"
            )
        fail = LOGIN_FAIL_RE.search(text)
        if fail:
            raise RuntimeError(
                "登录被平台拒绝：页面提示 "
                f'"{fail.group(0)}"（KataBump 原文通常是 '
                '"Incorrect password or no account"）。'
                "请核对 Secret KB_ACCOUNTS 里该账号的邮箱和密码是不是真实值、"
                "有没有留着模板占位符；若确认无误，则多半是登录页 Turnstile 没过，"
                "请配 Secret KB_PROXY 后重试。"
            )
        if ALLOWED_HOST in url and "/auth/login" not in url:
            log("登录成功")
            return
        await asyncio.sleep(1)
    raise RuntimeError("登录后仍停留在登录页（多半是 Turnstile 拦截或凭据不对）")


async def open_server(page: Page, context: BrowserContext, account: Account) -> None:
    if account.server_url:
        await page.goto(account.server_url, wait_until="domcontentloaded", timeout=60000)
    else:
        await page.goto(DASHBOARD_URL, wait_until="domcontentloaded", timeout=60000)
        log("未配置 server_url，将点击列表中第一个 See 链接", "WARN")
        see = page.get_by_role("link", name="See").first
        await see.wait_for(state="visible", timeout=20000)
        await see.click()
        await page.wait_for_load_state("domcontentloaded", timeout=30000)
    await wait_cloudflare_interstitial(page, context)
    await asyncio.sleep(1.0)


async def renew_once(page: Page, context: BrowserContext, account: Account, dry_run: bool):
    """Return (status, old_expiry, new_expiry, detail, next_renew, days_until)."""
    old_expiry = await read_expiry(page)
    log(f"当前 Expiry: {old_expiry or '面板未显示（正常，改用平台横幅判断）'}")
    next_renew, days_until = parse_renew_window(await page_text(page), page.url)
    if next_renew:
        log(window_text(next_renew, days_until))

    if dry_run:
        return ("SKIPPED_DRY_RUN", old_expiry, None,
                f"dry-run：只登录检查；{window_text(next_renew, days_until)}",
                next_renew, days_until)

    # The dashboard rejects renewal outside the last 2 days. Don't hammer the
    # endpoint 3x/day when the server is obviously far from expiry.
    try:
        window = max(2, int(os.environ.get("KB_WINDOW_DAYS", "3")))
    except ValueError:
        window = 3
    force = os.environ.get("FORCE_RENEW_NOW", "").strip().lower() in ("1", "true", "yes")
    remaining = days_left(old_expiry)
    if remaining is not None and remaining > window and not force:
        return ("NOT_DUE", old_expiry, None,
                f"距到期还有 {remaining} 天（>{window}），本轮不触碰续期按钮",
                next_renew, days_until)
    if force and remaining is not None and remaining > window:
        log(f"强制续期模式：忽略到期窗口（距到期 {remaining} 天）", "WARN")

    button = None
    for selector in RENEW_BUTTON_SELECTORS:
        locator = page.locator(selector).first
        try:
            await locator.wait_for(state="visible", timeout=3000)
            button = locator
            break
        except Exception:
            continue
    if button is None:
        return ("NO_BUTTON", old_expiry, None,
                f"页面上没有 Renew 按钮；{window_text(next_renew, days_until)}",
                next_renew, days_until)

    await button.click()
    modal = page.locator("#renew-modal").first
    try:
        await modal.wait_for(state="visible", timeout=10000)
    except Exception:
        return ("NO_MODAL", old_expiry, None,
                f"续期弹窗没有出现；{window_text(next_renew, days_until)}",
                next_renew, days_until)

    await solve_turnstile(page, context, max_wait=15)
    confirm = modal.locator(
        'button[type="submit"].btn-primary, button[type="submit"], button:has-text("Renew")'
    ).first
    try:
        await confirm.wait_for(state="visible", timeout=5000)
        await confirm.click()
    except Exception:
        return ("NO_CONFIRM", old_expiry, None,
                f"弹窗内找不到确认按钮；{window_text(next_renew, days_until)}",
                next_renew, days_until)

    def not_due_detail() -> str:
        return "还没进入可续期窗口，正常跳过；" + window_text(next_renew, days_until)

    for _ in range(32):
        await asyncio.sleep(0.5)
        text = await page_text(page)
        url = page.url
        when, days = parse_renew_window(text, url)
        if when:
            next_renew = when
        if days is not None:
            days_until = days
        if NOT_DUE_RE.search(text) or "renew-error" in url or next_renew:
            return ("NOT_DUE", old_expiry, None, not_due_detail(), next_renew, days_until)
        if CAPTCHA_RE.search(text):
            return ("CAPTCHA", old_expiry, None, "Turnstile 验证未通过", next_renew, days_until)
        if SERVER_GONE_RE.search(text):
            return ("FATAL", old_expiry, None, text[:200], next_renew, days_until)
        try:
            modal_visible = await modal.is_visible()
        except Exception:
            modal_visible = False
        if not modal_visible:
            # 弹窗关闭后页面可能仍在跳转/渲染（此时 body 是空的）。
            # 多等几秒，等红色横幅或成功提示出现，别急着报"结果未确认"。
            for _ in range(12):
                await asyncio.sleep(0.5)
                text = await page_text(page)
                when, days = parse_renew_window(text, page.url)
                if when:
                    next_renew = when
                if days is not None:
                    days_until = days
                if NOT_DUE_RE.search(text) or "renew-error" in page.url or next_renew:
                    return ("NOT_DUE", old_expiry, None, not_due_detail(), next_renew, days_until)
                try:
                    if await page.locator(".alert-success").count() > 0:
                        return ("RENEWED", old_expiry, await read_expiry(page),
                                "页面出现成功提示", next_renew, days_until)
                except Exception:
                    pass
            new_expiry = await read_expiry(page)
            if new_expiry and old_expiry and new_expiry != old_expiry:
                return ("RENEWED", old_expiry, new_expiry,
                        f"Expiry {old_expiry} -> {new_expiry}", next_renew, days_until)
            return ("MAYBE_RENEWED", old_expiry, new_expiry,
                    "弹窗已关闭，但无法确认 Expiry 是否变化", next_renew, days_until)
    return ("UNKNOWN", old_expiry, None, "续期结果超时未确认", next_renew, days_until)

def notify(title: str, message: str) -> None:
    full = f"{title}\n{message}"
    token = os.environ.get("TG_BOT_TOKEN", "").strip()
    chat = os.environ.get("TG_CHAT_ID", "").strip()
    if token and chat:
        payload = json.dumps({
            "chat_id": chat,
            "text": full,
            "disable_web_page_preview": True,
        }, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data=payload,
            headers={"Content-Type": "application/json"},
        )
        try:
            urllib.request.urlopen(request, timeout=15)
            log("Telegram 通知已发送")
        except Exception as exc:
            log(f"Telegram 通知失败: {exc}", "WARN")

    hook = os.environ.get("NOTIFY_WEBHOOK", "").strip()
    if hook:
        # One payload that works with WeCom / DingTalk (msgtype+text) and
        # ServerChan-style endpoints (title+desp) alike.
        payload = json.dumps({
            "msgtype": "text",
            "text": {"content": full},
            "title": title,
            "desp": message,
            "content": full,
        }, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            hook, data=payload, headers={"Content-Type": "application/json"}
        )
        try:
            urllib.request.urlopen(request, timeout=15)
            log("Webhook 通知已发送")
        except Exception as exc:
            log(f"Webhook 通知失败: {exc}", "WARN")


async def process_account(browser: Browser, account: Account, index: int, dry_run: bool) -> dict:
    context = await browser.new_context(
        viewport={"width": 1440, "height": 900}, locale="en-US",
    )
    await context.add_init_script(TURNSTILE_HOOK)
    page = await context.new_page()
    status, old_expiry, new_expiry, detail = "UNKNOWN", None, None, "未开始"
    next_renew, days_until = None, None
    try:
        await login(page, context, account)
        await open_server(page, context, account)
        status, old_expiry, new_expiry, detail, next_renew, days_until = await renew_once(
            page, context, account, dry_run
        )
    except Exception as exc:
        status, detail = "ERROR", f"{type(exc).__name__}: {exc}"
        log(f"{account.label}: {detail}", "ERROR")
    finally:
        try:
            ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
            await page.screenshot(
                path=str(ARTIFACT_DIR / f"{index}_{account.label}_{status}.png"),
                full_page=True,
            )
        except Exception:
            pass
        try:
            await context.close()
        except Exception:
            pass

    remaining = days_left(old_expiry)
    log(f"{account.label}: {status} | {detail}", "ERROR" if status in ("ERROR", "FATAL") else "INFO")
    return {
        "label": account.label,
        "status": status,
        "detail": detail,
        "expiry_before": old_expiry,
        "expiry_after": new_expiry,
        "days_left": remaining,
        "next_renew": next_renew,
        "days_until_renew": days_until,
    }


def write_outputs(results: list[dict], urgent: bool) -> None:
    ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    report = {
        "ran_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "urgent": urgent,
        "accounts": results,
    }
    (ARTIFACT_DIR / "result.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    # Heartbeat file: contains NO credentials, safe to commit to the repo.
    (STATE_DIR / "last-run.json").write_text(
        json.dumps({
            "ran_at": report["ran_at"],
            "urgent": urgent,
            "accounts": [
                {"label": r["label"], "status": r["status"], "expiry": r["expiry_after"] or r["expiry_before"]}
                for r in results
            ],
        }, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    summary = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if summary:
        lines = [
            "## KataBump 自动续期结果", "",
            "| 账号 | 状态 | 下次可续期 | 还要等 | 说明 |",
            "| --- | --- | --- | --- | --- |",
        ]
        for item in results:
            wait = item.get("days_until_renew")
            wait_text = f"{wait} 天" if wait is not None else "-"
            when = item.get("next_renew") or item["expiry_after"] or item["expiry_before"] or "-"
            lines.append(
                f"| {item['label']} | `{item['status']}` | {when} | {wait_text} | "
                f"{item['detail'][:110]} |"
            )
        lines += [
            "",
            "> 「下次可续期 / 还要等」来自面板横幅 "
            "*You will be able to as of 16 November (in 2 day(s))*；"
            "KataBump 只允许到期前 2 天内续期。",
            "",
            f"需要介入：**{'是' if urgent else '否'}**", "",
        ]
        try:
            with open(summary, "a", encoding="utf-8") as handle:
                handle.write("\n".join(lines) + "\n")
        except Exception:
            pass


async def run(args: argparse.Namespace) -> int:
    accounts = load_accounts()
    for account in accounts:
        mask(account.email)
        mask(account.password)
    log(f"待处理账号数: {len(accounts)}（邮箱与密码已在日志中掩码）")
    if args.self_test:
        for account in accounts:
            log(f"  - {account.label}: server_url={'已配置' if account.server_url else '未配置'}")
        log("配置自检通过（未访问网络）")
        return 0

    from playwright.async_api import async_playwright

    chrome = find_chrome()
    if not chrome:
        raise SystemExit("找不到 Chrome。请设置 KB_CHROME_PATH 或在 workflow 中安装 Chrome")
    log(f"Chrome: {chrome}")

    port = int(os.environ.get("KB_CDP_PORT", "9222"))
    default_profile = Path(tempfile.gettempdir()) / f"kb-chrome-{os.getpid()}"
    profile = Path(os.environ.get("KB_CHROME_PROFILE", str(default_profile)))
    proc = launch_chrome(chrome, port, profile)
    dry_run = args.dry_run or os.environ.get("KB_DRY_RUN", "").strip() == "1"
    results: list[dict] = []
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
            try:
                for index, account in enumerate(accounts, 1):
                    log(f"===== [{index}/{len(accounts)}] {account.label} =====")
                    results.append(await process_account(browser, account, index, dry_run))
            finally:
                await browser.close()
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=10)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    # Escalation policy: a failure only becomes urgent when the server is
    # inside (or past) its renewal window, or when we cannot tell how close
    # expiry is. Far-from-expiry hiccups are logged as warnings only.
    urgent = False
    for item in results:
        status = item["status"]
        if status in OK_STATUSES:
            continue
        remaining = item["days_left"]
        wait = item.get("days_until_renew")
        if wait is not None:
            # 已明确知道"还要等 N 天才可续期"时，服务器离过期还远
            near_expiry = wait <= 0
        else:
            near_expiry = remaining is None or remaining <= 2
        if status in WARN_STATUSES and not near_expiry:
            log(f"{item['label']}: {status}，但距到期还有 {remaining} 天，降级为警告", "WARN")
            continue
        if status in WARN_STATUSES and near_expiry:
            urgent = True
            notify("⚠️ KataBump 续期状态未确认",
                   f"账号 {item['label']}：{status}\n{item['detail']}\n请尽快打开 Actions 日志或手动检查面板。")
            continue
        urgent = True
        notify("🚨 KataBump 续期失败",
               f"账号 {item['label']}：{status}\n{item['detail']}\n"
               "免费服务器过期 1 天后会被永久删除，请立即手动续期！")

    renewed = [item for item in results if item["status"] in ("RENEWED", "MAYBE_RENEWED")]
    if renewed and os.environ.get("NOTIFY_ON_SUCCESS", "1").strip() == "1":
        notify("✅ KataBump 续期完成",
               "\n".join(f"{i['label']}: {i['detail']}" for i in renewed))

    write_outputs(results, urgent)
    log(f"结束。需要介入: {'是' if urgent else '否'}")
    return 1 if urgent else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="KataBump 免费服务器自动续期")
    parser.add_argument("--dry-run", action="store_true", help="只登录并读取到期日，不点击续期")
    parser.add_argument("--self-test", action="store_true", help="仅校验配置，不联网")
    args = parser.parse_args()
    try:
        return asyncio.run(run(args))
    except SystemExit as exc:
        log(str(exc), "ERROR")
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
