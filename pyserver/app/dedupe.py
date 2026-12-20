"""同名剧到底是不是同一部：档案归并前的二次校验。

为什么需要：镜像站会把**不同的剧**用同一个剧名上架。实测 `Fatal Obsession`——
dramlyx 是 60 集、讲 Isabella 与 Nicholas 因复仇而崩塌的婚姻；narto 是 80 集、
讲 Alexis 为救哥哥被下药、怀了 Damon 的孩子。只按剧名归一化合组，档案里就会出现
「同一部剧两个渠道、集数 60 vs 80」的假合并，下载还可能串片。

判别只用 library.json 里已有的字段，不发网络请求、不依赖新库：

1. **简介文本相似度（主）**：归一化后取词集 Jaccard。人物名不同时重合度极低
   （实测不同剧 ~0.05，同剧 ~0.5+），区分度足够；
2. **集数比（辅）**：只在简介落在模糊区、或简介缺失时兜底；
3. **截断视为同剧**：narto 的简介常被站点截断，一边是另一边的子串时直接判同剧，
   否则会把「同一部剧的短版简介」误拆成两部。

判定结果带 reason，前端可以显示「同名·不同剧」，便于解释档案里为什么出现两张同名卡。
"""
from __future__ import annotations

import html
import re

# 阈值。要调就改这里：
SAME_TEXT = 0.30     # 简介词集 Jaccard ≥ 此值 → 同一部
FUZZY_TEXT = 0.15    # 介于 FUZZY_TEXT ~ SAME_TEXT 之间算模糊，再看集数
SAME_EP = 0.85       # 模糊区里集数比 ≥ 此值 → 同一部
EP_ONLY = 0.60       # 完全没有简介时，集数比 ≥ 此值 → 同一部（否则也保守合并）

_PUNCT = re.compile(r"[^0-9a-z\u4e00-\u9fff]+")
_WORD = re.compile(r"[a-z0-9']+")
_ZH = re.compile(r"[\u4e00-\u9fff]+")


def _norm(s: str) -> str:
    s = html.unescape(str(s or "")).lower()
    s = _PUNCT.sub(" ", s)
    return " ".join(s.split())


def _tokens(s: str) -> set[str]:
    """英文按词、中文按 2-gram。短剧简介以英文为主，中文只在部分渠道出现。"""
    out: set[str] = set()
    out.update(_WORD.findall(s))
    for seg in _ZH.findall(s):
        if len(seg) == 1:
            out.add(seg)
        else:
            out.update(seg[i:i + 2] for i in range(len(seg) - 1))
    return out


def text_score(a: str, b: str) -> float | None:
    """简介相似度 0~1；两边都不够长时返回 None（没得比）。"""
    na, nb = _norm(a), _norm(b)
    if len(na) < 24 or len(nb) < 24:
        return None
    short, long_ = (na, nb) if len(na) <= len(nb) else (nb, na)
    if short in long_:
        # 一边是另一边的子串：同一部剧的完整版 / 截断版
        return 1.0 if len(short) >= 0.5 * len(long_) else 0.9
    ta, tb = _tokens(na), _tokens(nb)
    if not ta or not tb:
        return None
    return len(ta & tb) / len(ta | tb)


def ep_ratio(a: dict, b: dict) -> float | None:
    try:
        ea, eb = int(a.get("epCount") or 0), int(b.get("epCount") or 0)
    except Exception:
        return None
    if ea <= 0 or eb <= 0:
        return None
    return min(ea, eb) / max(ea, eb)


def same_show(a: dict, b: dict) -> tuple[bool, str, float]:
    """返回 (是否同一部, 理由, 相似度)。a/b 是档案条目（要有 synopsis / epCount）。"""
    ts = text_score(str(a.get("synopsis") or ""), str(b.get("synopsis") or ""))
    er = ep_ratio(a, b)
    ep_txt = f"集数 {a.get('epCount')}/{b.get('epCount')}" if er is not None else "集数未知"

    if ts is not None:
        if ts >= SAME_TEXT:
            return True, f"简介高度重合 {ts:.2f} · {ep_txt}", ts
        if ts >= FUZZY_TEXT:
            if er is not None and er >= SAME_EP:
                return True, f"简介部分重合 {ts:.2f}，{ep_txt} 接近", ts
            return False, f"简介仅 {ts:.2f} 重合，{ep_txt} 相差大", ts
        return False, f"简介几乎不重合 {ts:.2f} · {ep_txt}", ts

    # 没有可比简介：只能靠集数
    if er is not None:
        if er >= EP_ONLY:
            return True, f"简介缺失，{ep_txt} 接近", er
        return False, f"简介缺失，{ep_txt} 相差大", er
    return True, "简介与集数都缺失，保守合并", 0.0
