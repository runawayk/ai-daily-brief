#!/usr/bin/env python3
"""AI 每日简报：抓取资讯 → 模型筛选总结 → 写入仓库 → 可选邮件推送。

每个日期的结果保存为 digests/YYYY-MM-DD.json 和 .md。
邮件发送成功后记入 state/sent.json，没发成功的日期会在下次运行时补发。
"""

from __future__ import annotations

import argparse
import calendar
import html
import json
import os
import re
import smtplib
import ssl
import sys
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import feedparser
import requests

ROOT = Path(__file__).resolve().parent.parent
SOURCES_FILE = ROOT / "sources.json"
DIGESTS_DIR = ROOT / "digests"
STATE_FILE = ROOT / "state" / "sent.json"
TZ = ZoneInfo("Asia/Shanghai")
HTTP_TIMEOUT = 25
USER_AGENT = "Mozilla/5.0 (compatible; AI-Daily-Brief/1.0; +https://github.com)"


def log(message: str) -> None:
    print(f"[brief] {message}", flush=True)


def truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


def clean_text(value: Any, limit: int = 300) -> str:
    text = re.sub(r"<[^>]+>", " ", str(value or ""))
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def format_time(value: str | None) -> str:
    if not value:
        return ""
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return ""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(TZ).strftime("%Y-%m-%d %H:%M")


def entry_time(entry: Any) -> datetime | None:
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        parsed = entry.get(key)
        if parsed:
            try:
                return datetime.fromtimestamp(calendar.timegm(parsed), tz=timezone.utc)
            except (ValueError, OverflowError, OSError):
                continue
    return None


def load_sources() -> list[dict[str, Any]]:
    try:
        raw = json.loads(SOURCES_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"读取 {SOURCES_FILE.name} 失败：{exc}") from exc
    if not isinstance(raw, list) or not raw:
        raise RuntimeError("sources.json 必须是非空数组")
    sources = [
        item
        for item in raw
        if isinstance(item, dict) and item.get("name") and item.get("url")
    ]
    if not sources:
        raise RuntimeError("sources.json 里没有有效的资讯源")
    return sources


def seen_urls(out_dir: Path, exclude_date: str) -> set[str]:
    """返回往期简报里已经用过的链接；当天的不算，方便 --force 重新生成。"""
    seen: set[str] = set()
    for path in sorted(out_dir.glob("*.json")):
        if path.stem == exclude_date or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", path.stem):
            continue
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        for pick in record.get("picks", []):
            if isinstance(pick, dict) and pick.get("url"):
                seen.add(str(pick["url"]))
    return seen


def collect_candidates(
    sources: list[dict[str, Any]],
    seen: set[str],
    now: datetime,
    max_candidates: int,
) -> list[dict[str, Any]]:
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})
    candidates: list[dict[str, Any]] = []
    seen_titles: set[str] = set()
    seen_links: set[str] = set()

    for source in sources:
        name = str(source["name"]).strip()
        url = str(source["url"]).strip()
        max_items = max(1, int(source.get("max_items", 2)))
        lookback = max(6, int(source.get("lookback_hours", 72)))
        try:
            response = session.get(url, timeout=HTTP_TIMEOUT)
            response.raise_for_status()
            feed = feedparser.parse(response.content)
        except Exception as exc:  # noqa: BLE001 - 单个源失败不影响其他源
            log(f"{name}：抓取失败（{type(exc).__name__}: {str(exc)[:120]}）")
            continue

        if feed.bozo and not feed.entries:
            log(f"{name}：返回的不是有效的 RSS/Atom")
            continue

        entries = list(feed.entries or [])
        cutoff = now - timedelta(hours=lookback)
        recent = [
            entry
            for entry in entries
            if (moment := entry_time(entry)) is not None and moment >= cutoff
        ]
        # 最近没有更新时，退而取这个源最新的几条，保证候选不会全是空的。
        selected = (recent or entries)[:max_items]
        added = 0
        for entry in selected:
            title = clean_text(entry.get("title", ""), 200)
            link = str(entry.get("link", "") or "").strip()
            if not title or not link or link in seen or link in seen_links:
                continue
            title_key = re.sub(r"[^\w\u4e00-\u9fff]+", "", title.lower())
            if title_key in seen_titles:
                continue
            published = entry_time(entry)
            summary = clean_text(
                entry.get("summary") or entry.get("description") or "", 320
            )
            if not summary and entry.get("content"):
                content = entry.get("content")
                if isinstance(content, list) and content and isinstance(content[0], dict):
                    summary = clean_text(content[0].get("value", ""), 320)
            candidates.append(
                {
                    "source": name,
                    "title": title,
                    "link": link,
                    "summary": summary,
                    "published": published.isoformat() if published else None,
                    "lang": source.get("lang", "en"),
                }
            )
            seen_titles.add(title_key)
            seen_links.add(link)
            added += 1
        log(f"{name}：{len(entries)} 条，收 {added} 条")

    candidates.sort(key=lambda item: item["published"] or "", reverse=True)
    return candidates[:max_candidates]


def build_messages(display_date: str, candidates: list[dict[str, Any]]) -> list[dict[str, str]]:
    focus = (
        os.getenv("BRIEF_FOCUS", "").strip()
        or "对独立开发者、AI 应用实践和模型进展最有信息量"
    )
    system = "你是一名严谨的中文 AI 行业编辑，只输出合法的 JSON。"
    lines = [
        f"今天是 {display_date}。下面是从公开 RSS 源抓取的候选 AI 资讯（已去掉往期已收录的内容）。",
        f"读者关注：{focus}。",
        "",
        "请挑选 5 到 8 条最值得关注的资讯，写成简洁的中文每日简报。要求：",
        "1. 不同来源尽量均衡；同一事件只保留一条；arXiv 论文最多选 2 条，优先有工具、开源或应用价值的。",
        "2. picks 里的 id 必须来自候选前的方括号编号，不能编造新闻、链接或数字。",
        "3. 只输出一个 JSON 对象，不要代码块，不要额外说明。字段：",
        '{"headline":"今天最值得注意的一句话（不超过 30 字）","trend":"整体趋势或为什么值得看（不超过 80 字）","picks":[{"id":0,"summary":"发生了什么（40 到 90 字）","why":"对开发者的启发（不超过 40 字）"}]}',
        "候选：",
    ]
    for index, candidate in enumerate(candidates):
        when = format_time(candidate.get("published")) or "时间未知"
        lines.extend(
            [
                f"[{index}] 来源：{candidate['source']} | 时间：{when}",
                f"标题：{candidate['title']}",
                f"摘要：{candidate['summary'] or '（无）'}",
                f"链接：{candidate['link']}",
                "",
            ]
        )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": "\n".join(lines)},
    ]


def llm_configs() -> list[dict[str, str]]:
    """有 API Key 时优先用自带 Key；默认还会尝试免费公共接口兜底。"""
    configs: list[dict[str, str]] = []
    key = os.getenv("LLM_API_KEY", "").strip()
    if key:
        base = os.getenv("LLM_BASE_URL", "").strip() or "https://api.openai.com/v1"
        model = os.getenv("LLM_MODEL", "").strip() or "gpt-4o-mini"
        configs.append(
            {
                "url": base.rstrip("/") + "/chat/completions",
                "model": model,
                "key": key,
                "label": model,
            }
        )
    if not truthy(os.getenv("FREE_LLM_DISABLED", "")):
        free_base = (
            os.getenv("FREE_LLM_BASE_URL", "").strip()
            or "https://text.pollinations.ai/openai"
        )
        free_model = os.getenv("FREE_LLM_MODEL", "").strip() or "openai-fast"
        configs.append(
            {
                "url": free_base,
                "model": free_model,
                "key": "",
                "label": f"免费接口 {free_model}",
            }
        )
    return configs


def call_model(config: dict[str, str], messages: list[dict[str, str]]) -> str:
    headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
    if config.get("key"):
        headers["Authorization"] = f"Bearer {config['key']}"
    payload = {
        "model": config["model"],
        "messages": messages,
        "temperature": 0.3,
    }
    response = requests.post(config["url"], headers=headers, json=payload, timeout=90)
    response.raise_for_status()
    data = response.json()
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError(f"模型没有返回 choices：{str(data)[:200]}")
    content = choices[0].get("message", {}).get("content", "")
    if isinstance(content, list):
        content = "".join(
            str(part.get("text", "")) for part in content if isinstance(part, dict)
        )
    if not content:
        raise RuntimeError("模型返回了空内容")
    return str(content)


def extract_json(text: str) -> Any:
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*```$", "", text)
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        return json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return None


def validated_picks(data: dict[str, Any], candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    raw_picks = data.get("picks")
    if not isinstance(raw_picks, list):
        return []
    picks: list[dict[str, Any]] = []
    used: set[int] = set()
    for raw in raw_picks:
        if not isinstance(raw, dict):
            continue
        try:
            index = int(raw.get("id"))
        except (TypeError, ValueError):
            continue
        if index < 0 or index >= len(candidates) or index in used:
            continue
        candidate = candidates[index]
        summary = (
            clean_text(raw.get("summary"), 320)
            or candidate["summary"]
            or candidate["title"]
        )
        picks.append(
            {
                "title": candidate["title"],
                "url": candidate["link"],
                "source": candidate["source"],
                "summary": summary,
                "why": clean_text(raw.get("why"), 200),
                "published": candidate["published"],
            }
        )
        used.add(index)
        if len(picks) >= 8:
            break
    return picks


def ai_summary(
    display_date: str,
    candidates: list[dict[str, Any]],
    no_ai: bool,
) -> dict[str, Any] | None:
    if no_ai:
        return None
    messages = build_messages(display_date, candidates)
    for config in llm_configs():
        for attempt in range(2):
            try:
                raw = call_model(config, messages)
                data = extract_json(raw)
                if not isinstance(data, dict):
                    raise RuntimeError("没有解析到 JSON 对象")
                picks = validated_picks(data, candidates)
                if len(picks) < 3:
                    raise RuntimeError(f"有效 picks 只有 {len(picks)} 条")
                return {
                    "ai_used": True,
                    "model": config["label"],
                    "headline": clean_text(data.get("headline"), 80)
                    or "今日 AI 资讯精选",
                    "trend": clean_text(data.get("trend"), 220),
                    "picks": picks,
                }
            except Exception as exc:  # noqa: BLE001 - 模型失败要回退，不中断流程
                log(
                    f"{config['label']} 第 {attempt + 1} 次尝试失败：{type(exc).__name__}: {str(exc)[:200]}"
                )
                if attempt == 0:
                    time.sleep(2)
    return None


def fallback_summary(candidates: list[dict[str, Any]]) -> dict[str, Any]:
    picks: list[dict[str, Any]] = []
    per_source: dict[str, int] = {}
    for candidate in candidates:
        if per_source.get(candidate["source"], 0) >= 2:
            continue
        picks.append(
            {
                "title": candidate["title"],
                "url": candidate["link"],
                "source": candidate["source"],
                "summary": candidate["summary"] or "（原文未提供摘要）",
                "why": "",
                "published": candidate["published"],
            }
        )
        per_source[candidate["source"]] = per_source.get(candidate["source"], 0) + 1
        if len(picks) >= 6:
            break
    return {
        "ai_used": False,
        "model": "",
        "headline": "今日 AI 资讯速览",
        "trend": "本期未使用 AI 摘要，以下是按发布时间整理的原始资讯。",
        "picks": picks,
    }


def build_record(
    display_date: str,
    candidates: list[dict[str, Any]],
    no_ai: bool,
) -> dict[str, Any]:
    summary = ai_summary(display_date, candidates, no_ai)
    if summary is None:
        log("模型摘要不可用，使用原始列表回退。")
        summary = fallback_summary(candidates)
    record: dict[str, Any] = {
        "date": display_date,
        "generated_at": datetime.now(TZ).isoformat(timespec="seconds"),
    }
    record.update(summary)
    return record


def render_markdown(record: dict[str, Any]) -> str:
    lines = [f"# AI 每日简报 · {record['date']}", ""]
    if record.get("headline"):
        lines += [f"> **{record['headline']}**", ""]
    if record.get("trend"):
        lines += [str(record["trend"]), ""]
    if not record.get("ai_used"):
        lines += ["> 本期 AI 摘要不可用，以下为按时间排序的原始资讯。", ""]
    lines += ["## 今日精选", ""]
    for index, pick in enumerate(record.get("picks", []), start=1):
        title = str(pick.get("title", "")).replace("[", "\\[").replace("]", "\\]")
        lines.append(f"### {index}. [{title}](<{pick.get('url', '')}>)")
        lines.append("")
        if pick.get("summary"):
            lines += [str(pick["summary"]), ""]
        if pick.get("why"):
            lines += [f"**为什么值得看：** {pick['why']}", ""]
        meta = f"来源：{pick.get('source', '')}"
        when = format_time(pick.get("published"))
        if when:
            meta += f" · {when}（北京时间）"
        lines += [meta, ""]
    lines += [
        "---",
        "",
        "由 GitHub Actions 自动生成。AI 只负责筛选与摘要，事实请以原文为准。",
    ]
    repo = os.getenv("GITHUB_REPOSITORY", "").strip()
    if repo:
        lines += ["", f"仓库：https://github.com/{repo}"]
    lines.append("")
    return "\n".join(lines)


def render_html(record: dict[str, Any]) -> str:
    def esc(value: Any) -> str:
        return html.escape(str(value or ""), quote=True)

    parts: list[str] = []
    parts.append('<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">')
    parts.append('<meta name="viewport" content="width=device-width,initial-scale=1">')
    parts.append(f'<title>AI 每日简报 · {esc(record["date"])}</title></head>')
    parts.append('<body style="margin:0;padding:0;background:#eef2f7;">')
    parts.append(
        '<div style="max-width:620px;margin:0 auto;padding:24px 14px;'
        "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC',"
        "'Microsoft YaHei',sans-serif;color:#1f2937;\">"
    )
    parts.append(
        '<div style="background:#0f172a;border-radius:16px;padding:22px 22px 24px;color:#f8fafc;">'
    )
    parts.append(
        f'<div style="font-size:12px;letter-spacing:1px;color:#93c5fd;">AI 每日简报 · {esc(record["date"])}</div>'
    )
    parts.append(
        f'<div style="margin-top:10px;font-size:21px;line-height:1.45;font-weight:700;">{esc(record.get("headline"))}</div>'
    )
    parts.append("</div>")
    if not record.get("ai_used"):
        parts.append(
            '<div style="margin-top:14px;padding:11px 14px;border-radius:10px;'
            'background:#fff7ed;color:#9a3412;font-size:13px;line-height:1.6;">'
            "本期 AI 摘要暂不可用，以下为按时间排序的原始资讯。</div>"
        )
    if record.get("trend"):
        parts.append(
            '<div style="margin:16px 4px 0;font-size:14px;line-height:1.8;color:#374151;">'
            f'{esc(record["trend"])}</div>'
        )
    for index, pick in enumerate(record.get("picks", []), start=1):
        parts.append(
            '<div style="margin-top:14px;background:#ffffff;border:1px solid #e2e8f0;'
            'border-radius:14px;padding:16px 18px;">'
        )
        meta = f'{index:02d} · {esc(pick.get("source"))}'
        when = format_time(pick.get("published"))
        if when:
            meta += f" · {when}"
        parts.append(
            f'<div style="font-size:12px;color:#64748b;margin-bottom:6px;">{meta}</div>'
        )
        parts.append(
            f'<a href="{esc(pick.get("url"))}" style="color:#1d4ed8;text-decoration:none;'
            f'font-size:16px;font-weight:600;line-height:1.55;">{esc(pick.get("title"))}</a>'
        )
        if pick.get("summary"):
            parts.append(
                '<div style="margin-top:9px;font-size:14px;line-height:1.75;color:#374151;">'
                f'{esc(pick["summary"])}</div>'
            )
        if pick.get("why"):
            parts.append(
                '<div style="margin-top:9px;padding:8px 11px;border-radius:8px;'
                'background:#eff6ff;color:#1e3a8a;font-size:13px;line-height:1.7;">'
                f'<strong>为什么值得看：</strong>{esc(pick["why"])}</div>'
            )
        parts.append("</div>")
    parts.append(
        '<div style="margin:18px 4px 0;font-size:12px;line-height:1.7;color:#94a3b8;">'
        "由 GitHub Actions 自动生成。AI 只负责筛选与摘要，事实请以原文为准。</div>"
    )
    parts.append("</div></body></html>")
    return "".join(parts)


def email_subject(record: dict[str, Any]) -> str:
    headline = str(record.get("headline") or "").strip()
    return f"AI 每日简报 · {record['date']}" + (f" · {headline}" if headline else "")


def send_email(record: dict[str, Any], markdown: str, html_body: str) -> None:
    sender = os.getenv("QQ_EMAIL", "").strip()
    smtp_code = os.getenv("QQ_SMTP_CODE", "").strip()
    recipient = os.getenv("TO_EMAIL", "").strip() or sender
    host = os.getenv("SMTP_HOST", "").strip() or "smtp.qq.com"
    port = int(os.getenv("SMTP_PORT", "").strip() or "465")
    message = EmailMessage()
    message["Subject"] = email_subject(record)
    message["From"] = formataddr(("AI Daily Brief", sender))
    message["To"] = recipient
    message.set_content(markdown + "\n", charset="utf-8")
    message.add_alternative(html_body, subtype="html", charset="utf-8")
    context = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=30, context=context) as smtp:
            smtp.login(sender, smtp_code)
            smtp.send_message(message)
    else:
        with smtplib.SMTP(host, port, timeout=30) as smtp:
            smtp.ehlo()
            smtp.starttls(context=context)
            smtp.ehlo()
            smtp.login(sender, smtp_code)
            smtp.send_message(message)


def load_state() -> dict[str, Any]:
    try:
        raw = STATE_FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        log(f"读取发送记录失败：{exc}")
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        log(f"发送记录不是有效 JSON：{exc}")
        return {}
    return data if isinstance(data, dict) else {}


def save_state(state: dict[str, Any]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def pending_dates(out_dir: Path, state: dict[str, Any], today: str) -> list[str]:
    dates: list[str] = []
    for path in sorted(out_dir.glob("*.json")):
        date_str = path.stem
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str):
            continue
        if date_str > today or date_str in state:
            continue
        if (out_dir / f"{date_str}.md").exists():
            dates.append(date_str)
    return dates


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成并发送 AI 每日简报")
    parser.add_argument(
        "--date",
        default=os.getenv("BRIEF_DATE", ""),
        help="日期 YYYY-MM-DD，默认今天（北京时间）",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        default=truthy(os.getenv("FORCE", "")),
        help="重新生成已存在的简报",
    )
    parser.add_argument("--no-email", action="store_true", help="只生成，不发送邮件")
    parser.add_argument(
        "--no-ai",
        action="store_true",
        default=truthy(os.getenv("NO_AI", "")),
        help="跳过模型，用原始列表",
    )
    parser.add_argument("--out-dir", default="", help="输出目录，默认 digests/")
    parser.add_argument(
        "--max-candidates", type=int, default=30, help="送进模型的候选数量上限"
    )
    args = parser.parse_args(argv)

    now = datetime.now(timezone.utc)
    today = now.astimezone(TZ).strftime("%Y-%m-%d")
    date_str = (args.date or today).strip()
    try:
        datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError:
        log(f"日期格式不对：{date_str!r}，应为 YYYY-MM-DD")
        return 2
    if date_str > today:
        log(f"不能生成未来日期：{date_str}")
        return 2

    out_dir = Path(args.out_dir).expanduser() if args.out_dir else DIGESTS_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / f"{date_str}.json"
    md_path = out_dir / f"{date_str}.md"

    if args.force or not json_path.exists():
        try:
            sources = load_sources()
        except RuntimeError as exc:
            log(str(exc))
            return 1
        seen = seen_urls(out_dir, date_str)
        candidates = collect_candidates(sources, seen, now, args.max_candidates)
        if not candidates:
            log("没有可用的候选资讯（所有源都失败了，或者都已收录过）。")
            return 1
        record = build_record(date_str, candidates, args.no_ai)
        json_path.write_text(
            json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        md_path.write_text(render_markdown(record), encoding="utf-8")
        log(
            f"已生成 {md_path}，共 {len(record['picks'])} 条，"
            f"AI 摘要：{'使用' if record['ai_used'] else '未使用'}。"
        )
    else:
        try:
            record = json.loads(json_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            log(f"读取已有简报失败：{exc}")
            return 1
        if not md_path.exists():
            md_path.write_text(render_markdown(record), encoding="utf-8")
        log(f"{date_str} 的简报已存在，跳过生成（--force 可重生成）。")

    if args.no_email:
        log("--no-email，跳过邮件发送。")
        return 0
    sender = os.getenv("QQ_EMAIL", "").strip()
    smtp_code = os.getenv("QQ_SMTP_CODE", "").strip()
    if not sender or not smtp_code:
        log("未配置 QQ_EMAIL / QQ_SMTP_CODE，跳过邮件发送。")
        return 0

    state = load_state()
    dates = pending_dates(out_dir, state, today)
    if not dates:
        log("没有待发送的简报。")
        return 0
    if len(dates) > 3:
        log(f"有 {len(dates)} 期待发送，本次先补发最近 3 期。")
        dates = dates[-3:]
    for pending_date in dates:
        try:
            pending_record = json.loads(
                (out_dir / f"{pending_date}.json").read_text(encoding="utf-8")
            )
            pending_md = out_dir / f"{pending_date}.md"
            markdown = (
                pending_md.read_text(encoding="utf-8")
                if pending_md.exists()
                else render_markdown(pending_record)
            )
            send_email(pending_record, markdown, render_html(pending_record))
        except Exception as exc:  # noqa: BLE001 - 发送失败留给下次补发
            log(f"发送 {pending_date} 失败：{type(exc).__name__}: {str(exc)[:200]}")
            break
        state[pending_date] = {
            "sent_at": datetime.now(TZ).isoformat(timespec="seconds"),
            "to": os.getenv("TO_EMAIL", "").strip() or sender,
        }
        save_state(state)
        log(f"已发送 {pending_date} 的简报。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
