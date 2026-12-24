"""接口限流：防止网址公开后被人脚本刷，把 TikHub / DeepSeek / 通义 的额度一晚上刷光。

两层：
1. 按 IP 的滑动窗口（例如 10 分钟内最多分析 6 个视频）。
2. 全站每日上限（所有人加起来），兜底防分布式刷量。

只放在进程内存里，适合单机单进程部署（uvicorn 单 worker）。多 worker / 多机时
每个进程各算各的，上限会相应放大——那时再换 Redis。
所有数值都能在 .env 里调，RATE_LIMIT_ENABLED=0 可整体关闭（本地开发）。
"""
from __future__ import annotations

import os
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import date

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


@dataclass(frozen=True)
class Rule:
    name: str
    paths: tuple[str, ...]
    per_ip: int          # 窗口内每个 IP 最多几次；0 = 不限
    window_seconds: int
    daily_total: int     # 全站每日上限；0 = 不限
    message: str
    # 这些接口因为输入不合格（如链接不对）被拒时还没花钱，不占用次数。
    # 上传和投稿不在内：文件本身就占服务器资源。
    refund_paths: tuple[str, ...] = ()


def default_rules() -> list[Rule]:
    return [
        Rule(
            name="analyze",
            paths=("/api/analyze_single", "/api/analyze_single_upload"),
            per_ip=_env_int("RATE_ANALYZE_PER_IP", 6),
            window_seconds=_env_int("RATE_ANALYZE_WINDOW", 600),
            daily_total=_env_int("RATE_ANALYZE_DAILY", 300),
            message="分析视频太频繁了，请过几分钟再试",
            refund_paths=("/api/analyze_single",),
        ),
        Rule(
            name="llm",
            paths=(
                "/api/verify_claim",
                "/api/verify_claim/stream",
                "/api/build_single_actions",
                "/api/followup_single",
                "/api/followup_single_stream",
            ),
            per_ip=_env_int("RATE_LLM_PER_IP", 60),
            window_seconds=_env_int("RATE_LLM_WINDOW", 600),
            daily_total=_env_int("RATE_LLM_DAILY", 3000),
            message="操作太频繁了，请稍后再试",
        ),
        Rule(
            name="contrib",
            paths=("/api/contrib",),
            per_ip=_env_int("RATE_CONTRIB_PER_IP", 20),
            window_seconds=_env_int("RATE_CONTRIB_WINDOW", 600),
            daily_total=0,
            message="提交太频繁了，请稍后再试",
        ),
    ]


class RateLimiter:
    def __init__(self, rules: list[Rule]) -> None:
        self.rules = rules
        self._hits: dict[tuple[str, str], deque[float]] = defaultdict(deque)
        self._daily: dict[str, int] = defaultdict(int)
        self._day = date.today()
        self._lock = threading.Lock()

    def rule_for(self, method: str, path: str) -> Rule | None:
        if method != "POST":
            return None
        for rule in self.rules:
            if path in rule.paths:
                return rule
        return None

    def check(self, rule: Rule, client: str, now: float | None = None) -> tuple[bool, int]:
        """返回 (是否放行, 建议多少秒后重试)。放行即记一次。"""
        now = time.monotonic() if now is None else now
        with self._lock:
            today = date.today()
            if today != self._day:
                self._day = today
                self._daily.clear()
            if rule.daily_total and self._daily[rule.name] >= rule.daily_total:
                return False, 3600
            if rule.per_ip:
                hits = self._hits[(rule.name, client)]
                while hits and now - hits[0] > rule.window_seconds:
                    hits.popleft()
                if len(hits) >= rule.per_ip:
                    return False, max(1, int(rule.window_seconds - (now - hits[0])))
                hits.append(now)
            self._daily[rule.name] += 1
            # 顺手清掉长时间没来的 IP，防字典无限长
            if len(self._hits) > 10000:
                for key in [k for k, v in self._hits.items() if not v or now - v[-1] > 3600]:
                    del self._hits[key]
            return True, 0


    def refund(self, rule: Rule, client: str) -> None:
        with self._lock:
            hits = self._hits.get((rule.name, client))
            if hits:
                hits.pop()
            self._daily[rule.name] = max(0, self._daily[rule.name] - 1)


def client_ip(request: Request) -> str:
    # 只有部署在自己的 nginx 后面才信任转发头，否则任何人都能伪造 X-Forwarded-For 绕过限流
    if os.getenv("TRUST_PROXY", "0") in ("1", "true", "True"):
        real = request.headers.get("x-real-ip")
        if real:
            return real.strip()
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


class RateLimitMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, limiter: RateLimiter | None = None) -> None:
        super().__init__(app)
        self.limiter = limiter or RateLimiter(default_rules())
        self.enabled = os.getenv("RATE_LIMIT_ENABLED", "1") not in ("0", "false", "False")

    async def dispatch(self, request: Request, call_next):
        if self.enabled:
            rule = self.limiter.rule_for(request.method, request.url.path)
            if rule is not None:
                client = client_ip(request)
                allowed, retry_after = self.limiter.check(rule, client)
                if not allowed:
                    return JSONResponse(
                        {"detail": rule.message},
                        status_code=429,
                        headers={"Retry-After": str(retry_after)},
                    )
                response = await call_next(request)
                if response.status_code in (400, 422) and request.url.path in rule.refund_paths:
                    self.limiter.refund(rule, client)
                return response
        return await call_next(request)
