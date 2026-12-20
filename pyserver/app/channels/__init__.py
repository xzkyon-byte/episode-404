"""渠道注册表。

加一个新渠道 = 在 channels/ 下写一个 Channel 子类 + 在这里 register 一次。
接口、前端、归档、下载全部自动获得，不用改其它地方。
"""
from __future__ import annotations

from .base import Channel, norm_title
from .dramlyx import DramlyxChannel
from .narto import NartoChannel
from .yourchannel import YourChannelChannel

_REG: dict[str, Channel] = {}


def register(ch: Channel) -> Channel:
    _REG[ch.id] = ch
    return ch


register(DramlyxChannel())
register(NartoChannel())
register(YourChannelChannel())

DEFAULT = "dramlyx"


def get(cid: str | None) -> Channel:
    """取渠道；未知/缺省回落默认渠道。"""
    c = _REG.get((cid or "").strip())
    return c or _REG[DEFAULT]


def exists(cid: str) -> bool:
    return (cid or "").strip() in _REG


def all_channels() -> list[Channel]:
    return list(_REG.values())


def all_info() -> list[dict]:
    return [c.info() for c in _REG.values()]


def detect(url: str) -> tuple[Channel | None, str | None]:
    """按注册顺序让各渠道认领这个链接，返回 (渠道, 剧集标识)。

    「扫描」页粘的是混合来源的链接，不能按侧栏选中的渠道去解析：
    谁认领就算谁的。注册顺序有意义——先注册的优先。
    """
    u = (url or "").strip()
    if not u:
        return None, None
    for ch in _REG.values():
        try:
            key = ch.parse_key(u)
        except Exception:
            key = None
        if key:
            return ch, key
    return None, None
