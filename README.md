# KataBump 免费服务器自动续期（GitHub Actions）

登录 KataBump 面板、找到免费服务器、点击续期、处理 Cloudflare 验证码 —— 全自动跑在 GitHub Actions 上，配置一次，之后不用再管。

凭据只放在 GitHub Secrets 里；不依赖任何第三方浏览器扩展；不把账号密码发往除 `dashboard.katabump.com` 以外的地址。

---

## 先说清楚：为什么不是「每 4 天跑一次」

官方文档写得很明白（[Renew Your Server](https://docs.katabump.com/hosting/renew-your-server)）：

| 规则 | 内容 |
| --- | --- |
| 免费套餐周期 | 每 4 天到期 |
| **可续期窗口** | **只能在到期前 2 天内（含到期当天）点续期**，提前点会提示 `You can't renew your server yet` |
| 过期后果 | 到期后 1 天暂停，**再往后服务器和文件被永久删除，不可恢复** |

网上很多脚本写 `cron: '0 2 */3 * *'`（每 3 天）或每 4 天跑一次，这在上面这条规则下几乎没有容错：GitHub 的定时任务在高峰时段会延迟甚至被丢弃，Cloudflare 也可能偶尔拦掉一次 —— 只要错过那一两次，服务器就没了。而且 `*/3` 是按「日」算的，跨月会重置，间隔并不稳定。

所以本项目的做法是：

- **一天跑 3 次**（北京 09:23 / 15:23 / 21:23，避开整点降低排队概率），2 天窗口内至少有 6 次机会；
- 每次先读取面板上的 Expiry 日期：**距到期还有 3 天以上时只做登录 + 读日期，根本不点续期按钮**，避免一个月上百次无谓请求被平台风控盯上；进入窗口才走完整续期流程；
- 「还没到时间」由脚本识别为 `NOT_DUE`，**正常跳过、不算失败**；
- 临近到期时的异常、以及登录失败 / 服务器异常一律标红并发紧急通知；只有「离到期还远 + 页面偶发抖动」才降级为日志警告，避免一天三条误报；
- 每次运行都提交一个不含凭据的状态文件，防止 GitHub 在「仓库 60 天无活动」后自动禁用定时任务。

---

## 部署（约 5 分钟）

### 1. 建仓库

在 GitHub 新建仓库，**建议设为 Private**（免费账号私有仓库每月 2000 分钟 Actions 额度，本项目一天 3 次约用 150–300 分钟/月，够用）。把本目录所有文件上传 / push 上去，保持目录结构：

```
.github/workflows/renew.yml     ← 定时任务（核心）
.github/workflows/ci.yml        ← push 时的语法自检
src/renew.py                    ← 续期脚本
requirements.txt
config.example.json
state/last-run.json
```

### 2. 找到你的服务器链接

登录 <https://dashboard.katabump.com> → 点进那台免费服务器 → 复制地址栏，形如：

```
https://dashboard.katabump.com/servers/edit?id=197288
```

这个 `id` 就是后面要填的 `server_url`。脚本会校验它必须属于 `dashboard.katabump.com`，拼错不会把密码发到别处去。

### 3. 配置 Secrets

`Settings → Secrets and variables → Actions → New repository secret`。

**账号配置二选一**（`KB_ACCOUNTS` 优先）：

| Secret | 必填 | 值 |
| --- | --- | --- |
| `KB_ACCOUNTS` | 推荐 | 一行 JSON：`[{"label":"my-bot","email":"you@example.com","password":"xxxx","server_url":"https://dashboard.katabump.com/servers/edit?id=197288"}]` |
| `KB_EMAIL` + `KB_PASSWORD` | 单账号简版 | 邮箱、密码，分两条 Secret |
| `KB_SERVER_URL` | 简版必填 | 上一步复制的服务器链接 |

`KB_ACCOUNTS` 支持多个账号 / 多台服务器（数组里多放几个对象即可）。`label` 只用于日志和截图文件名，**不要填邮箱**。生成一行 JSON 的懒人命令：

```bash
python -c "import json;print(json.dumps(json.load(open('config.json',encoding='utf-8')),ensure_ascii=False,separators=(',',':')))"
```

**可选配置：**

| Secret / Variable | 说明 |
| --- | --- |
| `KB_PROXY` | 干净出口代理，格式 `http://host:port` 或 `socks5://host:port`。GitHub 机房 IP 常被 Cloudflare 判风险，直连失败时配这个。带账号密码的链接会被剥离认证（避免出现在进程列表），请在代理侧改用 IP 白名单 |
| `TG_BOT_TOKEN` + `TG_CHAT_ID` | Telegram 机器人通知 |
| `NOTIFY_WEBHOOK` | 通用 Webhook，兼容企业微信 / 钉钉（`msgtype`+`text`）和 Server 酱风格（`title`+`desp`） |
| `NOTIFY_ON_SUCCESS`（Variable，非 Secret） | 设为 `0` 可关闭「续期成功」通知，**失败通知不受影响** |

### 4. 先跑一次 dry-run

`Actions → KataBump Auto Renew → Run workflow` → 勾选 **dry_run** → 运行。

这一步只登录、读取到期日，不点续期，用来确认「账号能登录 + 能过 Cloudflare + 服务器链接正确」。看日志里出现 `当前 Expiry: 2026-xx-xx` 就说明链路通了。

### 5. 正式跑一次，然后忘掉它

取消勾选再手动跑一次；之后定时自动执行。建议在 KataBump 账号里顺手开启邮件 / Discord 到期提醒，作为最后一道保险。

---

## 运行结果怎么读

每次运行会写 `Job Summary`（Actions 运行页顶部），并上传截图到 `Artifacts → kb-renew-<run_id>`。

| 状态 | 含义 | 是否告警 |
| --- | --- | --- |
| `RENEWED` | Expiry 已变化，续期确认成功 | 成功通知（可关） |
| `NOT_DUE` | 还没进入 2 天窗口，正常跳过 | 静默 |
| `SKIPPED_DRY_RUN` | dry-run 只做了登录 + 读日期 | 静默 |
| `MAYBE_RENEWED` | 弹窗关了但没读到新的 Expiry，无法确证 | 临近到期才告警 |
| `CAPTCHA` | Turnstile 没过 | 临近到期 → workflow 标红 + 紧急通知 |
| `NO_BUTTON` / `NO_MODAL` / `NO_CONFIRM` / `UNKNOWN` | 页面结构变化或加载异常 | 离到期还远 → 仅警告；临近到期 → 标红 |
| `ERROR` / `FATAL` | 登录失败、服务器被暂停或已删除 | 标红 + 紧急通知 |

即便没配任何通知，**workflow 变红时 GitHub 也会给仓库所有者发失败邮件**。请确保 GitHub 的通知设置里没把它关掉。

---

## 出问题怎么查

1. 打开失败的 Actions 运行页，先看 `Run renewal` 步骤的日志（邮箱、密码已被 `::add-mask::` 打码）。
2. 下载 Artifacts 里的截图，文件名是 `<序号>_<label>_<状态>.png`。常见结论：
   - 停在 `Just a moment...` / Cloudflare 盾 → 配 `KB_PROXY` 换干净出口；
   - 停在登录页 → 检查密码，或账号触发了额外的邮箱验证；
   - 找不到 Renew 按钮 → 面板改版了，需要更新 `src/renew.py` 里的 `RENEW_BUTTON_SELECTORS`；也可能是服务器已经不在这台账号下了。
3. 面板改版时只需改脚本顶部的几个选择器常量，不用动 workflow。

---

## 安全边界

- 账号密码只通过环境变量从 GitHub Secrets 注入，日志自动掩码，不写入 `artifacts/`、`state/`、截图文件名或心跳提交。
- 只连接 `dashboard.katabump.com`；`server_url` 会做域名白名单校验。
- **不安装任何第三方 Chrome 扩展**。这一点是刻意的：能读取所有页面的扩展同样能读到密码输入框，社区里不少续期脚本会挂来路不明的「过盾插件」，供应链风险不小。本项目用 Playwright 通过 CDP 连接 runner 自带的真实 Chrome，用浏览器级鼠标事件点击 Turnstile，不引入额外扩展。
- workflow 只监听 `schedule` 和 `workflow_dispatch`，不监听 `push`；心跳提交不会自我触发循环。
- fork 的 PR 拿不到 Secrets。
- **仓库请设为 Private**：Secrets 本身不会因为仓库公开而泄露，但公开仓库的 Actions 运行日志、Job Summary 和上传的截图 Artifacts 对所有人可见、可下载 —— 截图拍的是 KataBump 面板，可能包含邮箱、服务器 ID 和到期日；日志能自动打码，截图不能。GitHub Free 私有仓库有 2000 分钟/月 Actions 额度（账号内所有私有仓库共用），本项目一天 3 次约 150–300 分钟/月，够用；额度紧张时把 cron 降到一天 2 次即可，不要为省额度改成公开。

---

## 风险与更省事的替代方案

请先看清楚再决定是否使用：

1. **服务条款风险**：模拟浏览器点击续期属于对自己账号的自动化，但绕过 Cloudflare 验证码可能被平台认定为违反条款。账号后果自负。KataBump 官方本身提供 Discord 机器人续期和邮件提醒，优先用官方渠道最稳妥。
2. **成功率不是 100%**：Cloudflare 会看出口 IP。GitHub Actions 是机房 IP，直连有概率被拦；配一个干净的住宅 / 白名单代理成功率明显更高。这也是为什么必须保留「失败告警 + 官方邮件提醒」双保险。
3. **数据无价**：免费服务器过期 1 天就是永久删除。重要文件和数据库请定期用 SFTP 或 Git 另做备份 —— 自动续期脚本不能替代备份。
4. **最省事的方案**：KataBump 的 Starter 套餐约 1.5 €/月，付费套餐到期自动续期，不用维护任何脚本。如果这个服务对你真的有价值，一个月一瓶水的钱比折腾自动化划算。

> 本项目仅供个人自动化自己账号的服务器使用，请勿用于批量注册、滥用或规避平台限制。

---

## 本地调试

```bash
pip install -r requirements.txt
```

需要本机已装 Chrome。Windows 不需要 Xvfb，脚本默认有头运行（会弹出浏览器窗口，方便肉眼观察）：

```powershell
$env:KB_ACCOUNTS = '[{"label":"my-bot","email":"you@example.com","password":"xxxx","server_url":"https://dashboard.katabump.com/servers/edit?id=197288"}]'
python src/renew.py --dry-run          # 只检查
python src/renew.py                    # 真的续期
```

Linux / macOS 用 `xvfb-run python src/renew.py`。想不弹窗口可设 `KB_HEADLESS=1`（会降低过盾成功率）。`--self-test` 只校验配置不联网。

其他可用环境变量：`KB_CHROME_PATH`、`KB_CDP_PORT`（默认 9222）、`KB_PROXY`、`KB_DRY_RUN`、`KB_HEADLESS`、`KB_WINDOW_DAYS`（提前进入续期流程的天数，默认 3，最小 2）。
