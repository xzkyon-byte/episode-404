"""回填 / 重排 `简介.txt`（新格式：中文在上、English 在下，分隔线隔开）。

以**目录为准**扫描归档根目录，所以早期没进 library.json 的目录也能一起整理。

    python scripts/backfill_desc.py --dry      # 体检，不写文件、不发请求
    python scripts/backfill_desc.py --offline  # 只用本地已有信息重排，零请求
    python scripts/backfill_desc.py            # 重排 + 按 id 联网补中文梗概（默认）

信息优先级：
1. `library.json` 里的条目（有 id / 分类 / 标签 / 简介）
2. 目录名 + 旧 `简介.txt`（旧格式：`剧名: / 分类: / 标签: / 简介:`）
3. 目录快照（`web/catalog/<ch>.json`）按归一化剧名补 id / 集数

只有拿到 id 才会联网（`channel.resolve()` 取 `desc_i18n` 中文梗概）；
拿不到 id 的目录保持「英文区有简介、中文区只有分类标签集数」，不乱猜。

规则：
- 已存在的 `简介.txt` 先备份到 `web/desc_bak/<目录名>/简介.txt` 再覆盖。
- 已经是新格式（含 `━━━ 中文` 分隔线）的一律跳过，避免覆盖手工写的版本。
- 节流 0.9 秒一请求：dramlyx 限流 120 次/60 秒，安全间隔 600ms。
"""
from __future__ import annotations

import argparse
import re
import shutil
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parents[1]))

from app import catalog, channels, config, jobs, store   # noqa: E402
from app.channels.base import norm_title                  # noqa: E402

BAK_DIR = Path(config.DATA_DIR).parent / "web" / "desc_bak"
SLEEP = 0.9
SKIP_DIRS = {"测试"}
NEW_MARK = "━━━━━━━ 中文"

_LINE = re.compile(r"^(剧名|分类|标签|Title|Categories|Tags)\s*[:：]\s*(.*)$")


def parse_old(path: Path) -> dict:
    """从旧 `简介.txt` 里把字段抠出来（容错：缺字段就当空）。"""
    try:
        raw = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return {}
    out = {"title": "", "categories": [], "tags": [], "synopsis": ""}
    body, in_body = [], False
    for ln in raw.splitlines():
        s = ln.strip()
        if not s:
            continue
        if re.match(r"^(简介|【Synopsis】|【剧情】)\s*[:：]?$", s):
            in_body = True
            continue
        m = _LINE.match(s)
        if m and not in_body:
            k, v = m.group(1), m.group(2).strip()
            if k == "剧名":
                out["title"] = v
            elif k == "分类":
                out["categories"] = [x.strip() for x in re.split(r"[/·]", v) if x.strip()]
            elif k == "标签":
                out["tags"] = [x.strip().lstrip("#") for x in re.split(r"[/·]", v) if x.strip()]
            elif k in ("Title",):
                out["title"] = out["title"] or v
            elif k in ("Categories",):
                out["categories"] = out["categories"] or [
                    x.strip() for x in re.split(r"[·/]", v) if x.strip()]
            elif k in ("Tags",):
                out["tags"] = out["tags"] or [
                    x.strip().lstrip("#") for x in re.split(r"[·/]", v) if x.strip()]
            continue
        if in_body or not s.startswith("━"):
            body.append(s)
    out["synopsis"] = " ".join(body).strip()
    return out


def build_index() -> dict[str, dict[str, dict]]:
    """{渠道: {归一化剧名: 快照条目}}"""
    idx: dict[str, dict[str, dict]] = {}
    for ch in channels.all_channels():
        snap = catalog.load(ch.id) or {}
        m: dict[str, dict] = {}
        for x in (snap.get("items") or []):
            k = norm_title(str(x.get("title") or ""))
            if k and k not in m:
                m[k] = x
        idx[ch.id] = m
    return idx


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="回填简介.txt")
    ap.add_argument("--dry", action="store_true", help="只报告，不写文件、不发请求")
    ap.add_argument("--offline", action="store_true", help="（默认就是离线，保留兼容）")
    ap.add_argument("--fetch", action="store_true",
                    help="联网取中文梗概。实测 dramlyx 上游 title_i18n/desc_i18n "
                         "只给 en，拿不到中文，默认关闭；站点哪天补了 zh 再打开这个开关")
    ap.add_argument("--limit", type=int, default=0, help="最多处理几个目录")
    args = ap.parse_args(argv)

    root = Path(config.DEFAULT_OUT)
    if not root.is_dir():
        print(f"归档根目录不存在: {root}")
        return 2

    lib = store.read_lib_items()
    by_folder: dict[str, dict] = {}
    for it in lib:
        f = store.resolve_local_dir(str(it.get("title") or ""), store.item_channel(it))
        if f:
            by_folder[str(f).lower()] = it
    snap_idx = build_index()

    dirs = sorted([d for d in root.iterdir()
                   if d.is_dir() and d.name not in SKIP_DIRS])
    print(f"归档目录 {len(dirs)} 个｜库条目 {len(lib)} 条｜模式 "
          f"{'干跑' if args.dry else ('离线+联网' if args.fetch else '离线')}")

    stat = {k: 0 for k in ("rewrite", "fetch", "skip_new", "no_syn",
                           "no_id", "ok", "fail", "backed")}
    done = 0
    for d in dirs:
        if args.limit and done >= args.limit:
            break
        f = d / "简介.txt"
        old = {}
        if f.exists():
            # 已是新格式的一律跳过：再解析一遍会歧义（「集数:」「归档:」会被
            # 当成正文塞进简介里），要改就手工改，不做覆盖
            try:
                if NEW_MARK in f.read_text(encoding="utf-8-sig", errors="replace"):
                    print(f"  跳过  {d.name}（已是新格式）")
                    stat["skip_new"] += 1
                    continue
            except OSError:
                pass
            old = parse_old(f)

        item = dict(by_folder.get(str(d).lower()) or {})
        ch_id = store.item_channel(item) if item else store.parse_dir_name(d.name)[1]
        ch_id = ch_id or "dramlyx"
        title = str(item.get("title") or old.get("title")
                    or store.parse_dir_name(d.name)[0])
        # 目录名可能被 safe_name 改过（':' → '_'），展示用原剧名
        item["title"] = item.get("title") or title
        item["channel"] = ch_id
        item["categories"] = item.get("categories") or old.get("categories") or []
        item["tags"] = item.get("tags") or old.get("tags") or []
        item["synopsis"] = item.get("synopsis") or old.get("synopsis") or ""
        item["epCount"] = int(item.get("epCount") or 0) or store.count_local_eps(d)

        # 没 id 就拿目录快照按归一化剧名补
        if not item.get("id"):
            hit = (snap_idx.get(ch_id) or {}).get(norm_title(title))
            if hit:
                item["id"] = hit.get("id") or ""
                item["slug"] = hit.get("slug") or ""
                item["epCount"] = item["epCount"] or int(hit.get("epCount") or 0)
                if not item["categories"]:
                    item["categories"] = hit.get("categories") or []

        need_zh = not str(item.get("synopsisZh") or "").strip()
        mode = "重排"
        if need_zh and item.get("id") and args.fetch:
            mode = "重排+补中文"
            stat["fetch"] += 1
        elif need_zh:
            stat["no_id"] += 1

        print(f"  {mode}  [{ch_id}] {d.name}"
              + ("" if item.get("id") else "  （无 id，中文区只有分类标签）"))
        stat["rewrite"] += 1

        if args.dry:
            done += 1
            continue

        if need_zh and item.get("id") and args.fetch:
            try:
                res = channels.get(ch_id).resolve(str(item["id"]))
                item["synopsisZh"] = str(res.get("synopsisZh") or "")
                item["titleZh"] = str(item.get("titleZh") or "") or str(res.get("titleZh") or "")
                item["synopsis"] = str(item.get("synopsis") or "") or str(res.get("synopsis") or "")
                time.sleep(SLEEP)
            except Exception as e:                      # noqa: BLE001
                print(f"        补中文失败（保留英文）: {e}")

        if f.exists():
            dst = BAK_DIR / d.name
            dst.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, dst / "简介.txt")
            stat["backed"] += 1

        try:
            jobs.write_desc(d, item, lambda s: print("        " + s))
            stat["ok"] += 1
            if not (item.get("synopsis") or item.get("synopsisZh")):
                stat["no_syn"] += 1
        except Exception as e:                          # noqa: BLE001
            print(f"        FAILED {e}")
            stat["fail"] += 1
        done += 1

    print("\n汇总：" + "  ".join(f"{k}={v}" for k, v in stat.items()))
    if stat["backed"]:
        print(f"旧文件已备份到 {BAK_DIR}")
    return 0 if not stat["fail"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
