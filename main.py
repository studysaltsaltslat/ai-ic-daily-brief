"""
AI + IC 每日深度大白话前沿简报 -> 微信 PushPlus（及可选 ntfy）推送脚本
两阶段深度架构：
  阶段 1：拉取 AI / IC 一手 RSS 候选 -> 快速模型精选最具技术/产业含金量的 3 条 AI + 2 条 IC
  阶段 2：自动抓取这 5 篇新闻的原文正文 -> 调用深度推理模型（默认 deepseek-reasoner）精读原文，
          输出「核心细节 + 底层原理拆解 + 深度思考与局限性 + 后续观察信号」的专栏级早报
"""

from __future__ import annotations

import argparse
import calendar
import html
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import feedparser
import requests

BASE_DIR = Path(__file__).resolve().parent
FEEDS_PATH = BASE_DIR / "feeds.json"
ENV_PATH = BASE_DIR / ".env"
LAST_BRIEF_PATH = BASE_DIR / "last_brief.md"

BEIJING_TZ = timezone(timedelta(hours=8))
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
NTFY_MAX_BYTES = 3600


def load_local_env(path: Path) -> None:
    """本地运行时加载 .env；已存在的系统环境变量（如 GitHub Secrets）优先级更高。"""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


def clean_text(raw: str, max_len: int = 360) -> str:
    if not raw:
        return ""
    text = html.unescape(raw)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_len:
        text = text[:max_len].rstrip() + "..."
    return text


def parse_entry_time(entry: Any) -> datetime | None:
    for attr in ("published_parsed", "updated_parsed"):
        ts = getattr(entry, attr, None)
        if ts:
            try:
                return datetime.fromtimestamp(calendar.timegm(ts), tz=timezone.utc)
            except Exception:
                pass
    return None


DEAL_NOISE_PATTERNS = (
    "slashes $",
    "save $",
    "% off",
    "best buy",
    "amazon deal",
    "lowest price",
    "buying guide",
    "price drop",
    "all-time low",
    "black friday",
    "cyber monday",
    "gaming laptop",
    "deals:",
    "on sale for",
)


def is_shopping_noise(title: str) -> bool:
    low = title.lower()
    return any(p in low for p in DEAL_NOISE_PATTERNS)


def fetch_category_items(feeds: list[dict[str, str]], lookback_hours: int = 48) -> list[dict[str, Any]]:
    now_utc = datetime.now(timezone.utc)
    all_items: list[dict[str, Any]] = []
    seen_titles: set[str] = set()

    for feed_cfg in feeds:
        name = feed_cfg["name"]
        url = feed_cfg["url"]
        try:
            resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=15)
            resp.raise_for_status()
            parsed = feedparser.parse(resp.content)
        except Exception as exc:
            print(f"[警告] 拉取失败 {name} ({url}): {exc}", flush=True)
            continue

        count = 0
        for entry in parsed.entries[:15]:
            title = clean_text(getattr(entry, "title", ""), max_len=180)
            link = getattr(entry, "link", "").strip()
            if not title or not link:
                continue
            if is_shopping_noise(title):
                continue
            title_key = title.lower()
            if title_key in seen_titles:
                continue
            seen_titles.add(title_key)

            summary = clean_text(
                getattr(entry, "summary", "") or getattr(entry, "description", ""),
                max_len=360,
            )
            dt = parse_entry_time(entry)
            age_hours = (now_utc - dt).total_seconds() / 3600.0 if dt else 24.0
            if age_hours < -2:
                age_hours = 0.0

            all_items.append(
                {
                    "source": name,
                    "title": title,
                    "summary": summary,
                    "link": link,
                    "age_hours": round(age_hours, 1),
                    "published_bj": dt.astimezone(BEIJING_TZ).strftime("%m-%d %H:%M") if dt else "近期",
                }
            )
            count += 1
        print(f"[信源] {name}: 获取 {count} 条候选", flush=True)

    recent = [x for x in all_items if x["age_hours"] <= lookback_hours]
    if len(recent) < 8:
        recent = [x for x in all_items if x["age_hours"] <= 120]
    if len(recent) < 5:
        recent = all_items

    recent.sort(key=lambda x: x["age_hours"])
    return recent[:25]


def fetch_article_fulltext(url: str, fallback_summary: str, max_chars: int = 4500) -> str:
    """抓取入选文章正文，让大模型基于真实技术细节而非 2 句话 RSS 摘要做深度拆解。"""
    try:
        resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=12)
        resp.raise_for_status()
        content_type = resp.headers.get("Content-Type", "").lower()
        if "text/html" not in content_type and "xml" not in content_type:
            return fallback_summary

        raw_html = resp.text
        # 优先截取 <article> 或 <main> 区域，减少导航栏噪音
        main_match = re.search(r"<article\b[^>]*>(.*?)</article>", raw_html, flags=re.I | re.S)
        if not main_match:
            main_match = re.search(r"<main\b[^>]*>(.*?)</main>", raw_html, flags=re.I | re.S)
        chunk = main_match.group(1) if main_match else raw_html

        # 去掉脚本、样式、导航、页脚、SVG
        chunk = re.sub(
            r"<(script|style|noscript|svg|nav|footer|header|aside|form)[^>]*>.*?</\1>",
            " ",
            chunk,
            flags=re.I | re.S,
        )

        # 提取段落与标题文本
        blocks = re.findall(r"<(?:p|h1|h2|h3|li)\b[^>]*>(.*?)</(?:p|h1|h2|h3|li)>", chunk, flags=re.I | re.S)
        cleaned_blocks = []
        for b in blocks:
            txt = html.unescape(re.sub(r"<[^>]+>", " ", b))
            txt = re.sub(r"\s+", " ", txt).strip()
            if len(txt) >= 30:
                cleaned_blocks.append(txt)

        full_text = "\n".join(cleaned_blocks)
        if len(full_text) < 200:
            # 兜底全页去标签
            plain = html.unescape(re.sub(r"<[^>]+>", " ", chunk))
            full_text = re.sub(r"\s+", " ", plain).strip()

        if len(full_text) < 150:
            return fallback_summary
        return full_text[:max_chars]
    except Exception as exc:
        print(f"  [正文抓取降级] {url[:60]}... ({exc})", flush=True)
        return fallback_summary


def call_llm(
    system_prompt: str,
    user_prompt: str,
    model: str,
    max_tokens: int = 4000,
    temperature: float | None = 0.3,
    timeout: int = 180,
) -> str:
    api_key = os.environ.get("LLM_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("缺少环境变量 LLM_API_KEY，请在 .env 或 GitHub Secrets 中配置。")

    base_url = (os.environ.get("LLM_BASE_URL") or "https://api.deepseek.com/v1").strip().rstrip("/")
    endpoint = f"{base_url}/chat/completions"

    payload: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "max_tokens": max_tokens,
    }
    # 推理类模型（如 deepseek-reasoner / o1 / o3）不传 temperature，避免接口报错
    is_reasoning_model = any(k in model.lower() for k in ("reasoner", "r1", "o1", "o3"))
    if temperature is not None and not is_reasoning_model:
        payload["temperature"] = temperature

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    last_err: Exception | None = None
    for attempt in range(1, 4):
        try:
            print(f"[LLM] 调用模型 {model} (第 {attempt} 次)...", flush=True)
            resp = requests.post(endpoint, headers=headers, json=payload, timeout=timeout)
            if resp.status_code >= 400:
                raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:300]}")
            data = resp.json()
            msg = data["choices"][0]["message"]
            content = (msg.get("content") or "").strip()
            if not content:
                raise RuntimeError("模型返回 content 为空")
            content = re.sub(r"^```(?:markdown|md|json)?\s*", "", content)
            content = re.sub(r"\s*```$", "", content)
            return content.strip()
        except Exception as exc:
            last_err = exc
            print(f"[LLM 警告] 第 {attempt} 次调用失败: {exc}", flush=True)
            if attempt < 3:
                time.sleep(3 * attempt)

    raise RuntimeError(f"大模型调用连续失败: {last_err}")


def select_top_articles(
    ai_items: list[dict[str, Any]],
    ic_items: list[dict[str, Any]],
    selector_model: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """阶段 1：从候选列表中筛选最有技术深度和战略价值的 3 篇 AI + 2 篇 IC。"""

    def fmt_candidates(items: list[dict[str, Any]], prefix: str) -> str:
        return "\n".join(
            f"{prefix}{i}: [{it['source']} | {it['published_bj']}] {it['title']} — {it['summary'][:160]}"
            for i, it in enumerate(items)
        )

    sys_p = (
        "你是顶级科技媒体的选题主编，精通人工智能与集成电路（IC/芯片/半导体）。"
        "请从候选新闻中选出最值得深度剖析的 **3 条 AI** 和 **2 条 IC/芯片** 新闻。\n"
        "选题原则：\n"
        "1. 优先选：底层算法/架构突破、头部实验室重要发布、AI 工程/产业拐点、芯片微架构/先进制程/封装(CoWoS/HBM/2nm)/EDA/AI 算力芯片/半导体供应链关键变化。\n"
        "2. 坚决剔除：消费级电脑/显卡打折导购、游戏本降价、游戏帧率小测、无实质进展的公关口水战或纯八卦。\n"
        "3. 同一事件绝对不能重复入选（例如不要用两条不同媒体的报道讲同一件事），尽量覆盖不同子方向。\n"
        '严格只返回 JSON，格式如：{"ai": [0, 3, 7], "ic": [1, 4]}，数字为对应列表的下标。'
    )
    user_p = (
        f"=== AI 候选 ===\n{fmt_candidates(ai_items, 'A')}\n\n"
        f"=== IC 候选 ===\n{fmt_candidates(ic_items, 'C')}"
    )

    try:
        raw = call_llm(sys_p, user_p, model=selector_model, max_tokens=400, temperature=0.1, timeout=60)
        # 提取 JSON 对象
        m = re.search(r"\{.*\}", raw, flags=re.S)
        picked = json.loads(m.group(0) if m else raw)
        ai_idxs = [int(str(i).lstrip("Aa")) for i in picked.get("ai", []) if str(i).lstrip("Aa").isdigit()]
        ic_idxs = [int(str(i).lstrip("Cc")) for i in picked.get("ic", []) if str(i).lstrip("Cc").isdigit()]

        selected_ai = [ai_items[i] for i in ai_idxs if 0 <= i < len(ai_items)][:3]
        selected_ic = [ic_items[i] for i in ic_idxs if 0 <= i < len(ic_items)][:2]
    except Exception as exc:
        print(f"[选题降级] 自动解析选题失败 ({exc})，取最新候选。", flush=True)
        selected_ai = []
        selected_ic = []

    if len(selected_ai) < 3:
        for it in ai_items:
            if it not in selected_ai:
                selected_ai.append(it)
            if len(selected_ai) == 3:
                break
    if len(selected_ic) < 2:
        for it in ic_items:
            if it not in selected_ic:
                selected_ic.append(it)
            if len(selected_ic) == 2:
                break

    return selected_ai, selected_ic


def build_deep_prompt(
    selected_ai: list[dict[str, Any]],
    selected_ic: list[dict[str, Any]],
    user_bg: str,
    today_str: str,
) -> tuple[str, str]:
    system_prompt = (
        "你是一位既懂 AI 又懂芯片行业的老朋友。每天早上你在微信上花两分钟，把今天最值得知道的几条行业动态顺嘴讲给朋友听。\n"
        "你在后台已经精读了原文，写出来的时候要像**真人聊天写随笔**一样自然、好读、有具体干货、有自己实在的判断，彻底去掉一切“AI 味儿”。\n\n"
        f"【读者口味】\n{user_bg}\n\n"
        "【严格写作要求】\n"
        "1. 只输出两大板块：`## 🤖 AI 前沿`（3 条）和 `## 🔬 IC / 芯片前沿`（2 条）。\n"
        "   - **不要写开场白，不要写结尾总结，不要写任何交叉思考。**\n"
        "2. **自然段写法，禁止机械小标题**：\n"
        "   - 每条结构固定为：**一句直白的加粗标题 + 2 个自然段**（合计约 **220～280 汉字**），末尾附 `[原文](链接)`。\n"
        "   - **严禁使用**“怎么回事：/通俗讲透：/怎么看：/发生什么：/点评：/冷水是：”这类八股文小标题或标签！把事实、原理和观点像正常说话一样自然融进两段话里。\n"
        "   - 第 1 段：用实在的具体细节（原文里的真实数字、具体做法、反常之处）把事儿说清楚，不讲空话。\n"
        "   - 第 2 段：顺着把背后的门道讲透（需要时用贴切的生活类比），再自然带出你的真实看法——哪步棋聪明、短板或水分在哪、后续值不值得高看。\n"
        "3. **强力去 AI 味（非常重要！）**：\n"
        "   - **严禁滥用“不是……而是……”“不在……而在……”“不仅是……更是……”这类 AI 金句排比**（全文最多允许出现 1 次，尽量不用）。\n"
        "   - **严禁堆砌英文缩写和生僻黑话**（如 SVD、Procrustes、latent、RLHF、PQC、FLOPS、SKU、TDP、pre-fill、device ID、SoC、BIS、EAR 等一律消化成大白话，不要直接往外甩）。\n"
        "   - **禁止空转车轱辘话**（如“同质化严重”“拼的是生态”“耐人寻味”“早晚会发生”这种放哪都能套的废话），只基于原文里的真细节下判断。\n"
        "4. **风格参考范例（严格学习这种口吻和节奏）**：\n"
        "   ### 英特尔出了张“官方超频版” 32GB 显存 AI 显卡\n"
        "   英特尔悄悄发了张工作站显卡 Arc Pro B65 Super。其实芯片本身和年初的老款一模一样，连系统识别出来的硬件编号都没改，就是靠把功耗从 200W 拉到 260W，让运行频率快了 15%，说白了是出厂帮忙超了次频。\n"
        "   但它挑的切入点挺聪明：给了 32GB 大显存，专门瞄准买不起英伟达高价卡、又想在本地跑大模型的中小团队。跑 AI 推理时，显存就像工作台，台面够大才能把整个模型摊开，不然算力再强也得来回搬数据、卡成幻灯片。英特尔只用了自家旗舰卡 63% 的核心数，就跑出了 91% 的 AI 性能，也侧面说明现在很多 AI 场景卡脖子的其实是显存，而不是纯计算速度。不过英特尔的老毛病还在：现在市面上绝大多数 AI 工具都是围绕英伟达写的，单靠硬件便宜一点，很难让开发者下决心换阵营。[原文](https://example.com)\n"
        "5. 忠实原文事实，不杜撰数字；直接输出 Markdown，不要用 ```markdown 围栏包裹。"
    )

    def fmt_articles(items: list[dict[str, Any]]) -> str:
        blocks = []
        for idx, it in enumerate(items, 1):
            blocks.append(
                f"【文章 {idx}】\n"
                f"来源：{it['source']}（{it['published_bj']}）\n"
                f"标题：{it['title']}\n"
                f"链接：{it['link']}\n"
                f"正文内容：\n{it.get('fulltext') or it['summary']}\n"
            )
        return "\n---\n".join(blocks)

    user_prompt = (
        f"今天是 {today_str}。以下是今天精选的 5 篇一手原文材料，请精读后撰写今天的《AI & IC 深度前沿早报》：\n\n"
        f"================ AI 领域原文 ================\n{fmt_articles(selected_ai)}\n\n"
        f"================ IC / 芯片领域原文 ================\n{fmt_articles(selected_ic)}\n"
    )
    return system_prompt, user_prompt


def push_to_pushplus(token: str, title: str, content: str) -> None:
    """通过 PushPlus 推送完整深度 Markdown 到微信（支持长达 2 万字，免 VPN）。"""
    url = "https://www.pushplus.plus/send"
    payload = {
        "token": token,
        "title": title,
        "content": content,
        "template": "markdown",
    }
    try:
        resp = requests.post(url, json=payload, timeout=20)
    except requests.exceptions.RequestException:
        # 本地开代理时直连国内 pushplus.plus 偶发 TLS 握手中断，自动绕过代理重试一次
        sess = requests.Session()
        sess.trust_env = False
        resp = sess.post(url, json=payload, timeout=20)
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != 200:
        raise RuntimeError(f"PushPlus 推送失败: {data}")
    print(f"[PushPlus] 微信推送成功! 流水号: {data.get('data')}", flush=True)


def split_message_safely(text: str, max_bytes: int = NTFY_MAX_BYTES) -> list[str]:
    if len(text.encode("utf-8")) <= max_bytes:
        return [text]
    chunks: list[str] = []
    cur = ""
    for para in text.split("\n\n"):
        candidate = f"{cur}\n\n{para}".strip() if cur else para
        if len(candidate.encode("utf-8")) <= max_bytes:
            cur = candidate
        else:
            if cur:
                chunks.append(cur)
            while len(para.encode("utf-8")) > max_bytes:
                cut = para[: max_bytes // 3]
                chunks.append(cut)
                para = para[len(cut) :]
            cur = para
    if cur:
        chunks.append(cur)
    return chunks


def push_to_ntfy(topic: str, title: str, message: str, tags: list[str] | None = None) -> None:
    server = (os.environ.get("NTFY_SERVER") or "https://ntfy.sh").strip().rstrip("/")
    parts = split_message_safely(message)
    for idx, part in enumerate(parts, 1):
        part_title = title if len(parts) == 1 else f"{title} ({idx}/{len(parts)})"
        payload = {
            "topic": topic,
            "title": part_title,
            "message": part,
            "markdown": True,
            "priority": 3,
            "tags": tags or ["robot", "newspaper"],
        }
        resp = requests.post(server, json=payload, timeout=20)
        resp.raise_for_status()
        print(f"[ntfy] 推送成功 ({idx}/{len(parts)}) -> {server}/{topic}", flush=True)
        if idx < len(parts):
            time.sleep(1)


def dispatch_notifications(title: str, content: str) -> None:
    pushplus_token = os.environ.get("PUSHPLUS_TOKEN", "").strip()
    ntfy_topic = os.environ.get("NTFY_TOPIC", "").strip()

    if not pushplus_token and not ntfy_topic:
        raise RuntimeError(
            "未配置任何推送通道！请至少配置 PUSHPLUS_TOKEN（微信推送）或 NTFY_TOPIC。"
        )

    if pushplus_token:
        push_to_pushplus(pushplus_token, title, content)
    if ntfy_topic:
        push_to_ntfy(ntfy_topic, title, content)


def main() -> None:
    parser = argparse.ArgumentParser(description="AI + IC 每日深度大白话简报生成器")
    parser.add_argument("--dry-run", action="store_true", help="只抓取并生成深度简报，不发送推送")
    parser.add_argument("--test-push", action="store_true", help="只发一条测试消息验证推送连通性")
    parser.add_argument("--skip-last", action="store_true", help="跳过上次 last_brief.md 里已经发过的文章，换一批新内容")
    args = parser.parse_args()

    load_local_env(ENV_PATH)
    today_str = datetime.now(BEIJING_TZ).strftime("%Y-%m-%d")

    if args.test_push:
        test_msg = (
            "## 🎉 微信推送通道测试成功！\n\n"
            "- 每天早上 **08:00（北京时间）** 由 GitHub Actions 在云端自动运行\n"
            "- 自动精读一手原文 + DeepSeek 深度思考推理，推送 **AI & IC 深度早报**"
        )
        dispatch_notifications(f"AI & IC 深度早报 · 测试成功 ({today_str})", test_msg)
        return

    skip_urls: set[str] = set()
    if args.skip_last and LAST_BRIEF_PATH.exists():
        prev_text = LAST_BRIEF_PATH.read_text(encoding="utf-8")
        skip_urls = set(re.findall(r"https?://[^\s)\]]+", prev_text))
        print(f"[去重] 将跳过上一期已推送的 {len(skip_urls)} 篇链接", flush=True)

    lookback = 120 if args.skip_last else 48
    feeds_cfg = json.loads(FEEDS_PATH.read_text(encoding="utf-8"))
    print("== 阶段 1/3：抓取 AI & IC 一手 RSS 信源 ==", flush=True)
    ai_items = [x for x in fetch_category_items(feeds_cfg.get("ai", []), lookback_hours=lookback) if x["link"] not in skip_urls]
    ic_items = [x for x in fetch_category_items(feeds_cfg.get("ic", []), lookback_hours=lookback) if x["link"] not in skip_urls]
    if not ai_items and not ic_items:
        raise RuntimeError("所有 RSS 信源均未获取到内容，请检查网络或 feeds.json。")

    selector_model = (os.environ.get("LLM_SELECTOR_MODEL") or "deepseek-chat").strip()
    writer_model = (os.environ.get("LLM_MODEL") or "deepseek-reasoner").strip()

    print(f"== 阶段 2/3：智能选题 ({selector_model}) 并抓取 5 篇原文正文 ==", flush=True)
    selected_ai, selected_ic = select_top_articles(ai_items, ic_items, selector_model)

    for grp_name, grp in (("AI", selected_ai), ("IC", selected_ic)):
        for it in grp:
            print(f"  [精读原文-{grp_name}] {it['title'][:65]}", flush=True)
            it["fulltext"] = fetch_article_fulltext(it["link"], it["summary"])
            print(f"    -> 提取正文 {len(it['fulltext'])} 字符", flush=True)

    user_bg = (
        os.environ.get("USER_BACKGROUND")
        or "像懂行的朋友发微信聊天一样自然，不用固定小标题，不堆专业术语和英文缩写，不用“不是…而是…”AI腔，有具体事实细节和实在的独立判断，不要结尾总结"
    ).strip()

    print(f"== 阶段 3/3：深度推理撰写 ({writer_model}) ==", flush=True)
    system_prompt, user_prompt = build_deep_prompt(selected_ai, selected_ic, user_bg, today_str)
    brief = call_llm(
        system_prompt,
        user_prompt,
        model=writer_model,
        max_tokens=8000,
        temperature=0.4,
        timeout=240,
    )

    LAST_BRIEF_PATH.write_text(brief, encoding="utf-8")
    print("\n================ 今日深度早报预览 ================\n", flush=True)
    print(brief, flush=True)
    print("\n=================================================\n", flush=True)

    if args.dry_run:
        print(f"[dry-run] 已跳过推送，全文约 {len(brief)} 字，已保存至 last_brief.md。", flush=True)
        return

    dispatch_notifications(f"AI & IC 深度早报 ({today_str})", brief)


if __name__ == "__main__":
    try:
        main()
    except Exception as err:
        print(f"[错误] {err}", file=sys.stderr)
        sys.exit(1)
