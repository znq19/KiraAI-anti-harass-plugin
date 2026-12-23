"""骚扰检测器（独立模块，anti-harass 插件专用）。

从 chat_enhance.py 抽出 HarassDetector + 安全转换辅助函数，消除全量引擎拷贝。
- 频率检测 + XML 决策 + 屏蔽（戳一戳/连续 at/连续关键词/引用唤醒）
- allow_bot_duration=False 时强制默认屏蔽时长（忽略 bot 自设值）
"""

from __future__ import annotations

import asyncio
import time
from collections import defaultdict, deque
from typing import Optional

# 核心信号（频率检测类）与额外信号（bot 发言/单用户消息/会话消息）；
# ALL_KINDS 为 "all" 展开的统一全集（apply_ignore/unblock/ignore tag 三处必须一致）
CORE_KINDS = ("poke", "at", "keyword", "reply")
EXTRA_KINDS = ("bot_speech", "user_msgs", "session_msgs")
ALL_KINDS = tuple(dict.fromkeys(CORE_KINDS + EXTRA_KINDS))


def _safe_int(v, default: int) -> int:
    """安全转 int：None/非数字/越界回退默认值。"""
    try:
        n = int(v)
    except (TypeError, ValueError):
        return default
    return n


def _safe_float(v, default: float) -> float:
    """安全转 float：None/非数字回退默认值。"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    return f


class HarassDetector:
    """频率检测 + XML 决策 + 屏蔽。

    每类骚扰独立配置（窗口/阈值/默认屏蔽时长/允许 bot 自设/最大时长/累计范围/开关）。
    屏蔽键：(sid, user_id, kind) 或 (sid, '*', kind)（all 累计/全局）。
    """

    KINDS = CORE_KINDS

    def __init__(self, cfg: dict, plugin=None):
        self._plugin = plugin
        self._load(cfg)
        # 额外信号独立配置（user_msgs/bot_speech/session_msgs 不再兜落 poke 配置）
        self._extra_conf = {
            "allow_bot_duration": bool(cfg.get("extra_allow_bot_duration", True)),
            "max_duration": max(0, _safe_int(cfg.get("extra_max_duration"), 300)),
            "default_duration": max(1, _safe_int(cfg.get("extra_default_duration"), 180)),
        }
        # 作用域/白名单（全局，所有类型共用）：
        # scope_sessions 非空时仅对这些会话检测（空=全部）；白名单命中不检测
        self._scope_sessions = set(str(x) for x in (cfg.get("harass_scope_sessions") or []))
        self._whitelist_users = set(str(x) for x in (cfg.get("harass_whitelist_users") or []))
        self._whitelist_sessions = set(str(x) for x in (cfg.get("harass_whitelist_sessions") or []))
        # sid -> kind -> deque[(ts, user_id)]
        self._counts: dict[str, dict[str, deque]] = defaultdict(
            lambda: {k: deque(maxlen=256) for k in self.KINDS}
        )
        # (sid, user_id, kind) -> until_ts
        self._ignored: dict[tuple, float] = {}
        # (sid, kind) -> 最近触发者（达阈值时记录，供 user|duration:N 无 ID 时反查）
        self._last_trigger_user_map: dict[tuple, str] = {}
        self._prune_task: Optional[asyncio.Task] = None

    def _load(self, cfg: dict) -> None:
        self._conf = {}
        for kind in self.KINDS:
            sec = cfg.get(f"section_{kind}", {}) or {}
            self._conf[kind] = {
                "enabled": bool(sec.get("enabled", kind in ("poke", "at"))),
                "window": max(1.0, _safe_float(sec.get("window_seconds"), 60)),
                "threshold": max(1, _safe_int(sec.get("threshold"), 3)),
                "default_duration": max(1, _safe_int(sec.get("default_duration"), 180)),
                "allow_bot_duration": bool(sec.get("allow_bot_duration", True)),
                "max_duration": max(0, _safe_int(sec.get("max_duration"), 300)),
                "scope": sec.get("scope", "per_user"),
            }

    # ---- 检测 ----

    def check(self, sid: str, kind: str, user_id: str, now: float) -> Optional[str]:
        """记录一次事件；达阈值返回通知文本，未达返回 None。"""
        conf = self._conf.get(kind)
        if not conf or not conf["enabled"]:
            return None
        # 作用域/白名单：会话不在作用域内、或用户/会话在白名单 → 不检测
        if self._scope_sessions and sid not in self._scope_sessions:
            return None
        if user_id in self._whitelist_users or sid in self._whitelist_sessions:
            return None
        if self.is_ignored(sid, user_id, kind, now):
            return None
        counts = self._counts[sid][kind]
        counts.append((now, user_id))
        # 窗口内计数（scope=all 时按会话累计，per_user 时按用户累计）
        cutoff = now - conf["window"]
        if conf["scope"] == "all":
            n = sum(1 for ts, _ in counts if ts >= cutoff)
        else:
            n = sum(1 for ts, u in counts if ts >= cutoff and u == user_id)
        if n < conf["threshold"]:
            return None
        # 达阈值：记录最近触发者（供 user|duration:N 无 ID 时反查），清空窗口计数避免重复触发
        self._last_trigger_user_map[(sid, kind)] = user_id
        self._counts[sid][kind] = deque(maxlen=256)
        return self._build_notice(kind, user_id, n, conf)

    def _build_notice(self, kind: str, user_id: str, n: int, conf: dict) -> str:
        # 本插件只注册 <ignore> 标签（无 at_ignore/kw_ignore/reply_ignore/poke_ignore）；
        # 用 type 指定信号类型（poke 只挡戳一戳，at/keyword/reply 按拉黑语义）。
        dur = conf["default_duration"]
        max_dur = conf["max_duration"] if conf["allow_bot_duration"] else dur
        dur_txt = f" (max {max_dur}s)" if conf["allow_bot_duration"] and max_dur > dur else ""
        return (
            f"[System: User {user_id} {kind} you {n} times in {int(conf['window'])}s. "
            f"Reply with <ignore>user:{user_id}|type:{kind}|duration:{dur}</ignore> to ignore this user, "
            f"<ignore>all|type:{kind}|duration:{dur}</ignore> to ignore everyone, "
            f"or <ignore>none</ignore> to do nothing. "
            f"Ignore lasts {dur}s by default{dur_txt}.]"
        )

    # ---- 屏蔽 ----

    def is_whitelisted(self, sid: str, user_id: Optional[str] = None) -> bool:
        """白名单豁免：用户或会话在白名单中则不做任何检测/屏蔽。"""
        if sid in self._whitelist_sessions or sid == "*" and "*" in self._whitelist_sessions:
            return True
        if user_id is not None and user_id in self._whitelist_users:
            return True
        return False

    def is_ignored(self, sid: str, user_id: str, kind: str, now: float) -> bool:
        if user_id is not None and self.is_whitelisted(sid, user_id):
            return False
        # 全局屏蔽（所有会话所有用户）
        if self._ignored.get(("*", "*", kind), 0.0) > now:
            return True
        # 会话级屏蔽（该会话所有用户）
        if self._ignored.get((sid, "*", kind), 0.0) > now:
            return True
        # 用户级屏蔽
        if self._ignored.get((sid, user_id, kind), 0.0) > now:
            return True
        return False

    def is_blocked(self, sid: str, user_id: str, now: float) -> bool:
        """拉黑语义：该用户/会话是否有「非 poke」的未过期屏蔽（含全局/会话级）。

        O(1) 字典查找（按 2×2×(ALL_KINDS-1) 键组合检查），避免每消息全表扫描。
        白名单豁免：harass_whitelist_users / harass_whitelist_sessions 中的用户/会话
        不受任何屏蔽影响（消息照常进入 LLM）。
        """
        if self.is_whitelisted(sid, user_id):
            return False
        for s in ("*", sid):
            for uid in ("*", user_id):
                for kind in ALL_KINDS:
                    if kind == "poke":
                        # poke 屏蔽只挡戳一戳（通知事件），不拉黑普通消息
                        continue
                    if self._ignored.get((s, uid, kind), 0.0) > now:
                        return True
        return False

    def apply_ignore(self, sid: str, user_id: str, kind: str, duration: int) -> str:
        """执行屏蔽。user_id='*' 表示该会话内所有用户；sid='*' 表示全局（所有会话）。
        kind='all' 时展开为 ALL_KINDS（4 核心 + 3 额外信号）。返回结果文本。"""
        # kind='all' 时用任一具体 kind 的配置（默认时长/钳制）；
        # 额外信号（user_msgs/bot_speech/session_msgs）用独立 extra 配置
        if kind in ("user_msgs", "bot_speech", "session_msgs"):
            conf = self._extra_conf
        else:
            conf = self._conf.get(kind) or self._conf.get("poke", {})
        if duration < 0:
            # -1 = 永久屏蔽——但有最大时长限制时不允许永久：
            # "-1 意为无限"，被钳到最大允许值；未启用上限（max<=0）才真正永久。
            # allow_bot_duration=False（bot 不允许自设时长）时 -1 同样无效，按默认时长。
            if not conf.get("allow_bot_duration", True):
                duration = conf.get("default_duration", 180)
                until = time.time() + duration
            elif conf.get("max_duration", 0) > 0:
                duration = conf["max_duration"]
                until = time.time() + duration
            else:
                until = float("inf")
        else:
            # allow_bot_duration=False：bot 不允许自设时长，强制用默认时长
            # （配置语义：仅允许使用默认屏蔽时长，忽略 bot 建议值）
            if not conf.get("allow_bot_duration", True):
                duration = conf.get("default_duration", 180)
            elif duration <= 0:
                duration = conf.get("default_duration", 180)
            if conf.get("allow_bot_duration", True) and conf.get("max_duration", 0) > 0:
                duration = min(duration, conf["max_duration"])
            until = time.time() + duration
        if kind == "all":
            # 拉黑语义：all = 全部形式（4 核心 + 3 额外信号，含 poke）——该用户/会话消息完全不进 LLM
            kinds = ALL_KINDS
        else:
            kinds = (kind,)
        for k in kinds:
            self._ignored[(sid, user_id, k)] = until
        self._mark_dirty()
        if sid == "*":
            scope_txt = "all sessions, all users"
        elif user_id == "*":
            scope_txt = f"session {sid}, all users"
        else:
            scope_txt = f"user {user_id} in {sid}"
        # -1 = 永久（until=inf），返回文本显示"永久"避免误导
        if duration < 0:
            dur_txt = "永久"
        else:
            dur_txt = f"{duration} 秒"
        return f"已屏蔽 {scope_txt} 的 {kind} 唤醒 {dur_txt}"

    def apply_ignore_from_tag(self, sid: str, kind: str, value: str) -> str:
        """解析 XML tag 值：user|duration:N / all|duration:N / none。"""
        value = (value or "").strip()
        if not value or value.lower() == "none":
            return ""
        parts = [p.strip() for p in value.split("|")]
        target = parts[0].lower()
        duration = 0
        for p in parts[1:]:
            if p.startswith("duration:"):
                try:
                    duration = int(p.split(":", 1)[1])
                except (ValueError, IndexError):
                    duration = 0
        if target in ("user", "all"):
            uid = "*" if target == "all" else None
            # user 需要具体用户 ID：tag 里没带时用最近触发者
            if uid is None:
                uid = self._last_trigger_user(sid, kind)
                if uid is None:
                    return "（无法确定目标用户，未屏蔽）"
            return self.apply_ignore(sid, uid, kind, duration)
        return ""

    def _last_trigger_user(self, sid: str, kind: str) -> Optional[str]:
        if kind == "all":
            best_uid, best_ts = None, -1.0
            for _k, _dq in (self._counts.get(sid) or {}).items():
                try:
                    for _ts, _u in _dq:
                        if _ts > best_ts:
                            best_ts, best_uid = _ts, _u
                except Exception:
                    continue
            if best_uid:
                return best_uid
            for (_s, _k), _u in reversed(list(self._last_trigger_user_map.items())):
                if _s == sid:
                    return _u
            return None
        # 优先用达阈值时记录的最近触发者（窗口已清空，deque 里可能没有）
        uid = self._last_trigger_user_map.get((sid, kind))
        if uid:
            return uid
        counts = self._counts.get(sid, {}).get(kind)
        if counts:
            for ts, u in reversed(list(counts)):
                return u
        return None

    def _mark_dirty(self) -> None:
        """屏蔽名单有变更 → 通知宿主插件置持久化脏标记（宿主负责落盘）。"""
        try:
            if self._plugin is not None:
                self._plugin._persist_dirty = True
        except Exception:
            pass

    def unblock_count(self, sid: str, user_id: str, kinds) -> int:
        """逐类解除屏蔽，返回实际移除条数。"""
        removed = 0
        for k in kinds:
            key = (sid, user_id, k)
            if key in self._ignored:
                self._ignored.pop(key, None)
                removed += 1
        if removed:
            self._mark_dirty()
        return removed

    def unblock(self, sid: str, user_id: str, kind: str) -> str:
        # kind="all" 展开 ALL_KINDS（与 apply_ignore 一致，否则额外信号类解不掉）
        removed = self.unblock_count(sid, user_id, ALL_KINDS if kind == "all" else (kind,))
        if removed:
            return f"已解除 {user_id} 的 {kind} 屏蔽"
        return f"未找到 {user_id} 的 {kind} 屏蔽"

    def list_ignored(self, sid: str) -> str:
        now = time.time()
        rows = []
        for (s, uid, kind), until in self._ignored.items():
            # 全局屏蔽（s="*"）对所有会话可见
            if (s == sid or s == "*") and until > now:
                scope = "全局" if s == "*" else (f"会话{s}" if uid == "*" else f"用户{uid}")
                if until == float("inf"):
                    remain = "永久"
                else:
                    remain = f"{int(until - now)}s"
                rows.append(f"{scope} {kind} 剩余 {remain}")
        return "当前屏蔽: " + ("; ".join(rows) if rows else "无")

    def prune(self) -> list:
        """清理过期屏蔽与 7 天无活动计数；返回本次过期的 (sid, uid, kind) 列表。"""
        now = time.time()
        expired = [k for k, v in self._ignored.items() if v <= now]
        for key in expired:
            self._ignored.pop(key, None)
        if expired:
            self._mark_dirty()
        # 回收 7 天无活动的检测计数（_counts / _last_trigger_user_map），防长期运行内存增长
        for sid in list(self._counts.keys()):
            last = 0.0
            for dq in self._counts[sid].values():
                if dq:
                    last = max(last, dq[-1][0])
            if now - last > 7 * 24 * 3600:
                self._counts.pop(sid, None)
                for key in [k for k in self._last_trigger_user_map if k[0] == sid]:
                    self._last_trigger_user_map.pop(key, None)
        return expired
