#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
纤维速查 · 标准号月度抓取器（纯规则版）

设计原则（严格执行）：
1. 纯规则解析：仅用 requests + BeautifulSoup + 正则从官方页面提取信息。
2. 零臆造：抓不到的字段一律保持原值；状态/日期/标准号必须通过在白名单/正则校验才写回。
3. 不调用任何 AI；不自动新增标准（候选写入报告，交人工确认）。
4. 无变化不覆盖网页：只有当 standards 数据确实发生变更时才重写 index.html。
5. 全相对路径：所有路径基于脚本自身位置解析，不含任何本机绝对路径。
"""

import argparse
import json
import os
import re
import sys
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

try:
    import requests
    from bs4 import BeautifulSoup
except ImportError as exc:  # pragma: no cover
    sys.exit("缺少依赖，请先运行：pip install -r scripts/requirements.txt\n" + str(exc))

# ---------- 路径：全部相对项目根 ----------
SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
STD_NO_RE = re.compile(r"^[A-Z]{2,5}(?:/[A-Z]{1,5})?\s*\d+(?:\.\d+)*\s*[-—–:]\s*\d{4}$")
HTTP_RE = re.compile(r"^https?://", re.I)
KB_BLOCK_RE = re.compile(
    r'(<script id="kb-data" type="application/json">)(.*?)(</script>)', re.S
)


def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def load_config():
    with open(PROJECT_ROOT / "config.json", encoding="utf-8") as f:
        return json.load(f)


def read_index():
    path = PROJECT_ROOT / "index.html"
    with open(path, encoding="utf-8") as f:
        html = f.read()
    m = KB_BLOCK_RE.search(html)
    if not m:
        raise RuntimeError("index.html 中未找到 kb-data 数据块")
    kb = json.loads(m.group(2))
    return html, kb, m


def write_index(new_html):
    """原子写入，避免中断导致文件损坏。"""
    path = PROJECT_ROOT / "index.html"
    fd, tmp = tempfile.mkstemp(prefix="index.", suffix=".html", dir=str(PROJECT_ROOT))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(new_html)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def valid_date(value):
    if not DATE_RE.match(value or ""):
        return False
    try:
        date.fromisoformat(value)
        return True
    except ValueError:
        return False


def clean(text):
    return re.sub(r"\s+", " ", (text or "")).strip()


def fetch(url, cfg):
    req = cfg["request"]
    headers = {"User-Agent": req["user_agent"]}
    last_err = None
    for attempt in range(req.get("retries", 1) + 1):
        try:
            resp = requests.get(url, headers=headers, timeout=req["timeout_seconds"])
            resp.raise_for_status()
            # 交给 BeautifulSoup 前统一编码（两个官方站均为 UTF-8）
            resp.encoding = resp.apparent_encoding or "utf-8"
            return resp.text
        except Exception as exc:  # noqa: BLE001 - 网络异常逐个记录，不中断整体
            last_err = exc
    raise last_err


# ---------------- 解析器：只返回校验通过的字段 ----------------

def parse_hbba(html):
    """行业标准：hbba.sacinfo.org.cn/stdDetail/..."""
    soup = BeautifulSoup(html, "html.parser")
    out = {}

    # 状态：页头 .s-status.label-primary（label-info 是行业分类，不是状态）
    header = soup.select_one(".page-header")
    if header:
        for sp in header.select(".s-status"):
            cls = sp.get("class") or []
            if "label-primary" in cls:
                txt = clean(sp.get_text())
                if txt:
                    out["_raw_status"] = txt
                break

    # 基础信息：dt.basicInfo-item.name -> dd.basicInfo-item.value
    for dt in soup.select("dt.basicInfo-item.name"):
        key = clean(dt.get_text())
        dd = dt.find_next_sibling("dd")
        val = clean(dd.get_text()) if dd else ""
        if not val:
            continue
        if key == "发布日期":
            out["_raw_publish"] = val
        elif key == "实施日期":
            out["_raw_effective"] = val
        elif key == "代替标准":
            out["_raw_replaces"] = val
        elif key == "标准号":
            out["_page_no"] = val
    return out


def parse_openstd(html):
    """国家标准：openstd.samr.gov.cn/bzgk/gb/newGbInfo?hcno=..."""
    soup = BeautifulSoup(html, "html.parser")
    out = {}

    text = soup.get_text(" ", strip=True)
    m = re.search(r"标准状态\s*[:：]\s*([^\s<]{1,12})", text)
    if m:
        out["_raw_status"] = clean(m.group(1))

    # 发布日期 / 实施日期：div.title + 相邻 div.content
    for div in soup.select("div.title"):
        key = clean(div.get_text())
        if key not in ("发布日期", "实施日期"):
            continue
        sib = div.find_next_sibling("div")
        val = clean(sib.get_text()) if sib else ""
        if val:
            out["_raw_publish" if key == "发布日期" else "_raw_effective"] = val
    return out


PARSERS = {
    "hbba.sacinfo.org.cn": parse_hbba,
    "openstd.samr.gov.cn": parse_openstd,
}


def normalize(raw, cfg, std_no):
    """把原始抓取值规范化；任何不合规的值一律丢弃（返回 None）。"""
    result = {}

    raw_status = raw.get("_raw_status")
    if raw_status:
        mapped = cfg["status_map"].get(raw_status)
        if mapped:
            result["status"] = mapped

    for src_key, dst_key in (("_raw_publish", "publish_date"), ("_raw_effective", "effective_date")):
        val = raw.get(src_key)
        if val and valid_date(val):
            result[dst_key] = val

    page_no = raw.get("_page_no")
    if page_no and STD_NO_RE.match(page_no):
        # 页面标准号仅用于核对，不据此改写条目主键
        result["_page_no_ok"] = page_no.replace(" ", "") == std_no.replace(" ", "")

    replaces = raw.get("_raw_replaces")
    if replaces:
        # 可能多个，用常见分隔符切分，只保留合法且非自身的标准号
        parts = re.split(r"[;,，；、\s]+", replaces)
        kept = [p for p in parts if STD_NO_RE.match(p) and p.replace(" ", "") != std_no.replace(" ", "")]
        if kept:
            result["replaces"] = ";".join(kept)
            result["_candidates"] = kept

    return result


def main():
    ap = argparse.ArgumentParser(description="纤维速查标准号抓取器（纯规则）")
    ap.add_argument("--dry-run", action="store_true", help="只输出将发生的变更，不改写网页")
    ap.add_argument("--verbose", action="store_true", help="打印逐条抓取详情")
    args = ap.parse_args()

    cfg = load_config()
    html, kb, block_match = read_index()
    today = date.today().isoformat()

    run = {
        "run_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "mode": "dry-run" if args.dry_run else "live",
        "checked": 0,
        "fetched": 0,
        "skipped": 0,
        "updated": [],
        "new_candidates": [],
        "errors": [],
    }

    standards = kb.get("standards", [])
    changed_any = False

    for idx, st in enumerate(standards):
        no = st.get("standard_no", "")
        url = st.get("source_url", "")
        run["checked"] += 1

        if not HTTP_RE.match(url):
            run["skipped"] += 1
            run["errors"].append(f"{no}: 无有效 source_url，跳过")
            continue

        domain = urlparse(url).hostname or ""
        if domain in cfg.get("skip_domains", []):
            run["skipped"] += 1
            if args.verbose:
                log(f"跳过 {no}（{domain}）：{cfg.get('skip_reason', {}).get(domain, '配置跳过')}")
            continue

        parser = PARSERS.get(domain)
        if not parser:
            run["skipped"] += 1
            run["errors"].append(f"{no}: 域名 {domain} 暂无解析器，跳过")
            continue

        try:
            page = fetch(url, cfg)
            raw = parser(page)
            norm = normalize(raw, cfg, no)
            run["fetched"] += 1
        except Exception as exc:  # noqa: BLE001
            run["skipped"] += 1
            run["errors"].append(f"{no}: 抓取失败 {type(exc).__name__}: {exc}")
            continue

        # 页面标准号核对：不一致则整条丢弃，防止串页误写
        if "_page_no_ok" in norm and norm["_page_no_ok"] is False:
            run["skipped"] += 1
            run["errors"].append(f"{no}: 页面标准号与清单不一致，丢弃本次结果")
            continue
        norm.pop("_page_no_ok", None)

        diff = {}
        for field in ("status", "publish_date", "effective_date", "replaces"):
            if field not in norm:
                continue
            old_val = st.get(field, "")
            new_val = norm[field]

            if field == "status":
                # 原状态可能带人工核验的修饰，如「现行（即将被替代）」「现行（被GB/T 2910.1等同采用）」。
                # 核心状态（括号前）与抓取值一致时，说明官方状态未变，保留原值，绝不降级丢失修饰信息。
                old_core = re.split(r"[（(]", old_val or "")[0].strip()
                if old_core and new_val == old_core:
                    continue

            if new_val != old_val:
                diff[field] = {"old": old_val, "new": new_val}

        for cand in norm.get("_candidates", []):
            if cand not in {s.get("standard_no") for s in standards}:
                run["new_candidates"].append({"from": no, "standard_no": cand})

        if not diff:
            if args.verbose:
                log(f"无变化：{no}")
            continue

        changed_any = True
        st.update({k: v["new"] for k, v in diff.items()})
        st["verified_on"] = today
        run["updated"].append({"standard_no": no, "fields": diff})
        log(f"变更：{no} -> " + ", ".join(f"{k}:{v['old'] or '空'}→{v['new']}" for k, v in diff.items()))

    # ---------- 写回：仅当有变更时 ----------
    if changed_any and not args.dry_run:
        new_kb_json = json.dumps(kb, ensure_ascii=False)
        new_html = (
            html[: block_match.start(2)] + new_kb_json + html[block_match.end(2) :]
        )
        write_index(new_html)
        log(f"已写回 index.html（{len(run['updated'])} 条标准变更）")
    elif changed_any:
        log(f"[dry-run] 检测到 {len(run['updated'])} 条变更，未写回")
    else:
        log("无标准变更，index.html 未覆盖")

    # ---------- 报告：始终更新，便于留痕 ----------
    report_path = PROJECT_ROOT / cfg["report_file"]
    report_path.parent.mkdir(parents=True, exist_ok=True)
    history = []
    if report_path.exists():
        try:
            with open(report_path, encoding="utf-8") as f:
                history = json.load(f).get("history", [])
        except Exception:  # noqa: BLE001
            history = []
    history.append(run)
    history = history[-24:]
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(
            {
                "last_run": run["run_at"],
                "note": "纯规则抓取；新标准仅列候选，不自动新增。ISO 站被 Cloudflare 拦截，按配置跳过。",
                "history": history,
            },
            f,
            ensure_ascii=False,
            indent=2,
        )

    # 供 GitHub Actions 判断是否 commit
    print(f"CHANGED={1 if changed_any and not args.dry_run else 0}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
