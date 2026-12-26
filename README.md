# AI 每日简报

每天定时抓取 AI 资讯，用大模型筛选、去重并写成中文摘要，存进仓库，再发到邮箱。

它专为「平板不常联网、VPN 不总挂着」的场景设计：

- **云端干活**：抓取和总结都在 GitHub Actions 上跑，设备断网、不开 VPN 也不影响定时执行。
- **邮件不丢**：邮件由 QQ 邮箱服务器暂存，设备联网后自动收到；不需要 Telegram，不需要一直挂 VPN。
- **失败会补发**：某天生成失败或邮件没发出去，下次运行会自动补发；所有历史都在 `digests/` 里。
- **零服务器**：只用 GitHub Actions 和免费额度，不需要买 VPS 或数据库。
- **AI 可替换**：有 API Key 用自己的；没有 Key 也可以先用免费公共接口；模型全挂了也会退回原始资讯列表，不断更。

示例输出：[examples/2026-12-26.md](examples/2026-12-26.md)

## 它是怎么跑的

```text
每天 07:00（北京时间）
        │
        ▼
GitHub Actions 定时任务
        │
        ├─ 抓取 sources.json 里的 RSS/Atom（最近 72 小时）
        ├─ 去掉往期已收录的链接
        ├─ 调大模型：挑 5–8 条 → 写 headline / trend / picks
        ├─ 写入 digests/YYYY-MM-DD.md 和 .json
        ├─ 通过 QQ 邮箱 SMTP 发送
        └─ 提交 digest 和发送状态（state/sent.json）到仓库
```

## 一次配置

### 1. 添加 SMTP 信息（接收邮件必需）

在仓库页面进入 **Settings → Secrets and variables → Actions → New repository secret**：

| Secret | 说明 |
| --- | --- |
| `QQ_EMAIL` | 发件用的 QQ 邮箱地址，例如 `123456@qq.com` |
| `QQ_SMTP_CODE` | QQ 邮箱的 SMTP 授权码（**不是 QQ 密码**） |
| `TO_EMAIL` | 收件邮箱；不填就发给 `QQ_EMAIL` 自己 |

QQ 邮箱授权码获取：登录网页版 QQ 邮箱 → 设置 → 账户 → 开启 POP3/SMTP 服务 → 按提示验证手机 → 生成授权码。

没有配 SMTP 时，任务仍然会生成并提交简报，只是不推送。

### 2. （可选，推荐）配置自己的大模型

在 **Secrets** 里添加 `LLM_API_KEY`，在 **Variables** 里按服务商添加：

| Variable | 例子 |
| --- | --- |
| `LLM_BASE_URL` | `https://api.deepseek.com/v1` 或 `https://generativelanguage.googleapis.com/v1beta/openai` |
| `LLM_MODEL` | `deepseek-chat`、`gemini-2.5-flash`、`gpt-4o-mini` 等（以服务商当前模型名为准） |

接口需要兼容 OpenAI 的 `/chat/completions` 格式。免费模型名和额度变化很快，请以服务商文档为准。

**不填 Key 时**，脚本会尝试 `https://text.pollinations.ai/openai` 这个免费公共接口。它不需要注册，但不保证稳定和额度；用的是公开资讯，不涉及你的隐私。想彻底关闭它，设置 Variable `FREE_LLM_DISABLED=true`（或直接换用自己的 Key）。

### 3. 启用手动测试

打开 Actions → Daily AI Brief → Run workflow。输入日期留空表示今天，`force` 勾上表示重新生成当天简报。第一次运行需要给工作流写仓库的权限：默认的 `GITHUB_TOKEN` 已经由工作流里的 `contents: write` 声明好了。

## 本地预览

```bash
pip install -r requirements.txt
python scripts/brief.py --date 2026-12-26 --no-email --out-dir digest-test
```

只想看原始标题、不调模型：`python scripts/brief.py --no-ai --no-email --out-dir digest-test`。

## 可调参数

### 环境变量（工作流里已接好）

| 名称 | 作用 |
| --- | --- |
| `BRIEF_DATE` | 指定日期；留空为今天（北京时间） |
| `FORCE` | 重新生成已存在的当天简报 |
| `NO_AI` | 跳过模型，直接用原始标题 |
| `BRIEF_FOCUS` | 给模型的关注方向，默认「对独立开发者、AI 应用实践和模型进展最有信息量」 |
| `LLM_API_KEY` / `LLM_BASE_URL` / `LLM_MODEL` | 自己的 OpenAI 兼容模型 |
| `FREE_LLM_DISABLED` | 设为 `true` 时不使用免费公共接口 |
| `FREE_LLM_BASE_URL` / `FREE_LLM_MODEL` | 替换免费接口地址或模型 |
| `QQ_EMAIL` / `QQ_SMTP_CODE` / `TO_EMAIL` | 邮件发送 |
| `SMTP_HOST` / `SMTP_PORT` | 默认 `smtp.qq.com` / `465`；换邮箱时可用 |

### 资讯源

编辑 `sources.json`。每个源可以设置：

- `name`：显示名称
- `url`：RSS 或 Atom 地址
- `max_items`：每次最多收几条
- `lookback_hours`：只收最近多少小时内发布的条目

个别站点返回的是网页而不是 feed（比如机器之心），会先抓取失败并跳过，不影响其他源。

### 定时时间

改 `.github/workflows/daily.yml` 里的 `cron`。GitHub 用 UTC，当前 `0 23 * * *` 等于北京时间每天 07:00。GitHub 的定时任务可能延迟几分钟；长时间没有任何仓库活动时定时任务会自动停用，但这个项目每天提交简报，能保持活跃。

## 为什么没用到 GitHub Models

GitHub Models 已于 2026 年 7 月 30 日下线。这个项目因此把模型层做成了可替换的 OpenAI 兼容接口：默认试用免费接口，你可以随时换成自己的 Key。

## 许可证

MIT
