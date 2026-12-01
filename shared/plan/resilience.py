"""回應性與穩定性的小工具（docs/spec/architecture_plan.md 第 8 節）：TTL 快取、斷路器、速率限制、TurnGate。

全部只用標準函式庫，執行緒安全；時間來源可以注入（測試用）。
"""

import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Hashable
from typing import Any

Clock = Callable[[], float]


class TTLCache:
    """有上限與存活時間的快取；超過上限時淘汰最久沒用的項目。"""

    def __init__(self, maxsize: int = 256, ttl_s: float = 3600, clock: Clock = time.monotonic) -> None:
        """maxsize 為項目上限，ttl_s 為存活秒數。"""
        self._data: OrderedDict[Hashable, tuple[float, Any]] = OrderedDict()
        self._lock = threading.Lock()
        self.maxsize = maxsize
        self.ttl_s = ttl_s
        self._clock = clock
        self.hits = 0
        self.misses = 0

    def get(self, key: Hashable) -> Any | None:
        """取得快取值；沒有或已過期時回傳 None。"""
        with self._lock:
            item = self._data.get(key)
            if item is None or item[0] < self._clock():
                self._data.pop(key, None)
                self.misses += 1
                return None
            self._data.move_to_end(key)
            self.hits += 1
            return item[1]

    def put(self, key: Hashable, value: Any) -> None:
        """放入快取。"""
        with self._lock:
            self._data[key] = (self._clock() + self.ttl_s, value)
            self._data.move_to_end(key)
            while len(self._data) > self.maxsize:
                self._data.popitem(last=False)

    def get_or_compute(self, key: Hashable, compute: Callable[[], Any]) -> Any:
        """有快取就回傳，沒有就計算並放入。"""
        value = self.get(key)
        if value is None:
            value = compute()
            self.put(key, value)
        return value

    def clear(self) -> None:
        """清空快取與命中統計。"""
        with self._lock:
            self._data.clear()
            self.hits = self.misses = 0


class CircuitBreaker:
    """斷路器：連續失敗 threshold 次後斷路 cooldown_s 秒，期間 allow() 為 False；冷卻後放行一次試探。"""

    def __init__(self, threshold: int = 3, cooldown_s: float = 30, clock: Clock = time.monotonic) -> None:
        """threshold 為連續失敗次數，cooldown_s 為斷路秒數。"""
        self.threshold = threshold
        self.cooldown_s = cooldown_s
        self._clock = clock
        self._failures = 0
        self._opened_at: float | None = None
        self._lock = threading.Lock()

    def allow(self) -> bool:
        """目前是否可以呼叫。"""
        with self._lock:
            if self._opened_at is None:
                return True
            if self._clock() - self._opened_at >= self.cooldown_s:
                self._opened_at = None          # 半開：放行一次，失敗會再次斷路
                self._failures = self.threshold - 1
                return True
            return False

    def success(self) -> None:
        """記錄一次成功（重設失敗次數）。"""
        with self._lock:
            self._failures = 0
            self._opened_at = None

    def failure(self) -> None:
        """記錄一次失敗；達到門檻時斷路。"""
        with self._lock:
            self._failures += 1
            if self._failures >= self.threshold:
                self._opened_at = self._clock()

    @property
    def is_open(self) -> bool:
        """是否處於斷路狀態（不改變狀態）。"""
        with self._lock:
            return self._opened_at is not None and self._clock() - self._opened_at < self.cooldown_s


class RateLimiter:
    """滑動視窗速率限制：每個鍵在 window_s 秒內最多 limit 次。"""

    def __init__(self, limit: int, window_s: float = 60, clock: Clock = time.monotonic) -> None:
        """limit 為次數上限，window_s 為視窗秒數。"""
        self.limit = limit
        self.window_s = window_s
        self._clock = clock
        self._hits: dict[Hashable, deque[float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: Hashable) -> bool:
        """這次是否允許；允許時計入一次。"""
        now = self._clock()
        with self._lock:
            hits = self._hits.setdefault(key, deque())
            while hits and now - hits[0] >= self.window_s:
                hits.popleft()
            if len(hits) >= self.limit:
                return False
            hits.append(now)
            return True


class TurnGate:
    """同一個鍵同一時間只採用最新的一輪：begin() 取得序號，is_latest() 判斷結果是否還要顯示。"""

    def __init__(self) -> None:
        """建立空的序號表。"""
        self._latest: dict[Hashable, int] = {}
        self._lock = threading.Lock()

    def begin(self, key: Hashable) -> int:
        """開始新的一輪並回傳序號；先前尚未完成的輪次從此視為過時。"""
        with self._lock:
            self._latest[key] = self._latest.get(key, 0) + 1
            return self._latest[key]

    def is_latest(self, key: Hashable, token: int) -> bool:
        """token 是否仍是最新的一輪。"""
        with self._lock:
            return self._latest.get(key) == token
