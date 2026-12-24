"""线程安全的「最近最少使用 + 过期时间」小缓存。

核验、说法溯源这类调用一次要几秒到几十秒、还要花模型额度；同一句说法
（热门谣言、样例话题、用户反复点）在短时间内被重复核验很常见，直接复用结果即可。
只放在进程内存里：重启即清空，不需要额外的数据库或 Redis。
"""
from __future__ import annotations

import copy
import threading
import time
from collections import OrderedDict
from typing import Any, Hashable


class TTLCache:
    def __init__(self, max_items: int = 500, ttl_seconds: float = 24 * 3600) -> None:
        self.max_items = max_items
        self.ttl_seconds = ttl_seconds
        self._items: "OrderedDict[Hashable, tuple[float, Any]]" = OrderedDict()
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return self.max_items > 0 and self.ttl_seconds > 0

    def get(self, key: Hashable) -> Any | None:
        if not self.enabled:
            return None
        with self._lock:
            item = self._items.get(key)
            if item is None:
                return None
            stored_at, value = item
            if time.monotonic() - stored_at > self.ttl_seconds:
                del self._items[key]
                return None
            self._items.move_to_end(key)
        # 返回副本：调用方会往结果里写字段，不能改到缓存里的那份
        return copy.deepcopy(value)

    def set(self, key: Hashable, value: Any) -> None:
        if not self.enabled:
            return
        with self._lock:
            self._items[key] = (time.monotonic(), copy.deepcopy(value))
            self._items.move_to_end(key)
            while len(self._items) > self.max_items:
                self._items.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
