# AI & IC 每日大白话前沿简报（GitHub Actions + 微信 PushPlus）

每天早上 **08:00（北京时间）** 由 GitHub Actions 在云端免费自动运行（电脑关机、手机不开 VPN 也照常微信推送）：
1. 拉取 `feeds.json` 中的 12 个 AI 与 IC（集成电路/半导体芯片）一手 RSS 信源；
2. 调用 DeepSeek API 筛选出 **3 条 AI + 2 条 IC** 真正有实质进展的新闻，并用**大白话 + 生活类比**改写成 2~3 分钟能看完的中文早报；
3. 通过 **PushPlus** 直接推送到你的个人微信（微信公众号消息提醒，支持完整 Markdown 排版和原文链接）。

---

## 快速上线（3 步，约 2 分钟）

### 第 1 步：拿一个 PushPlus Token（30 秒）
1. 电脑或手机打开 [pushplus.plus](https://www.pushplus.plus)，用**微信扫码登录**并关注「pushplus 推送加」公众号；
2. 登录后点击左侧 **发送消息 → 一对一消息**，复制你的 **Token**（一串 32 位字符）。

### 第 2 步：把本项目上传到你的 GitHub 私有仓库
在 GitHub 上新建一个仓库（例如 `ai-ic-daily-brief`，勾选 **Private** 私有），然后在本目录执行：

```bash
git init
git add .
git commit -m "init: AI & IC daily brief"
git branch -M main
git remote add origin https://github.com/你的GitHub用户名/ai-ic-daily-brief.git
git push -u origin main
```

### 第 3 步：在 GitHub 填入 2 个 Secrets 并试跑
打开仓库网页 → **Settings → Secrets and variables → Actions → New repository secret**，添加：

| Secret 名称 | 是否必填 | 填写说明 |
|---|---|---|
| `PUSHPLUS_TOKEN` | **必填** | 第 1 步复制的 PushPlus Token |
| `LLM_API_KEY` | **必填** | 你的 DeepSeek API Key |
| `USER_BACKGROUND` | 可选 | 你的背景与口味，随时调整“看得懂”的深度 |

填完后点击仓库顶部 **Actions → AI & IC Daily Brief → Run workflow**，约 30 秒后微信就会直接弹出《AI & IC 前沿早报》！之后每天早 8 点全自动推送。

---

## 自定义方法
- **增删信源**：直接编辑 `feeds.json`。
- **修改推送时间**：编辑 `.github/workflows/daily_brief.yml` 里的 `cron: '0 0 * * *'`（GitHub 用 UTC 时间，北京时间减 8 小时）。
- **同时推到 ntfy**：如果想微信 + ntfy 双通道推送，再加一个 `NTFY_TOPIC` Secret 即可。
