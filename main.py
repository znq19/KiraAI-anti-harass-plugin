"""KiraAI 防骚扰插件（独立版）

从 s/z 新版本聊天插件拆出的完整骚扰屏蔽能力：
- 6 类信号检测：戳一戳 / 连续 at / 连续关键词 / 引用唤醒 / bot 发言条数 / 单用户消息条数 / 会话消息条数
- XML 决策：bot 输出 <ignore>user:X|type:Y|duration:N</ignore> 或 <ignore>none</ignore>
- 工具接口：manage_ignore（block/unblock/list），bot 可主动调用
- 屏蔽名单持久化（data 目录 json，重启不丢）
- 固定屏蔽时长 / 最大屏蔽时长钳制

与 s/z 新版本互斥：s/z 新版本 initialize 时检测本插件已加载则提示停用并接管。
"""

import asyncio
import contextvars
import json
import os
import sys
import time
from collections import defaultdict, deque
from typing import Optional

_PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
if _PLUGIN_DIR not in sys.path:
    sys.path.insert(0, _PLUGIN_DIR)

from core.plugin import BasePlugin, logger, on, Priority, register
from core.chat.message_utils import KiraMessageEvent, KiraMessageBatchEvent
from core.provider import LLMRequest
from core.chat.message_elements import Text, Reply
try:
    from core.prompt_manager import Prompt as _Prompt
except Exception:
    _Prompt = None
try:
    from core.chat import MessageChain
except Exception:
    MessageChain = None
# 骚扰检测器独立模块（不携带全量 chat_enhance 引擎）
from harass_detect import HarassDetector, ALL_KINDS, EXTRA_KINDS, _safe_int, _safe_float

# 响应会话上下文（ignore tag 处理器定位本次回复所属会话，防 _last_ignore_sid 跨会话竞态）
_RESP_SID: contextvars.ContextVar = contextvars.ContextVar("anti_harass_resp_sid", default=None)
_SELF_PLUGIN_ID = "anti-harass"


class AntiHarassPlugin(BasePlugin):
    def __init__(self, ctx, cfg: dict):
        super().__init__(ctx, cfg)
        self.data_dir = None
        self._load_config(cfg)
        # 核心检测器（复用 chat_enhance 的 HarassDetector，用 section 结构配置）
        self.harass = HarassDetector(self._harass_cfg, self)
        # 额外信号计数：sid -> kind -> deque[(ts, user_id)]
        self._extra_counts: dict[str, dict[str, deque]] = defaultdict(
            lambda: {k: deque(maxlen=512) for k in EXTRA_KINDS}
        )
        # 屏蔽名单持久化
        self._persist_path = None
        self._persist_task: Optional[asyncio.Task] = None
        self._prune_task: Optional[asyncio.Task] = None
        self._persist_dirty = False
        # ignore tag 会话定位：sid -> 过期时间戳（替代单一 _last_ignore_sid，防跨会话竞态）
        self._last_ignore_sid: Optional[str] = None  # 兼容保留
        self._ignore_ctx: dict[str, float] = {}
        # S/Z 新版聊天插件已内置同款防骚扰：检测到其启用时本插件待命/自动停用
        self._standby = False
        self._standdown_task: Optional[asyncio.Task] = None
        # 待注入通知：sid -> list[dict]；只在真实 LLM 请求时注入，不 publish_notice
        self._pending_notices: dict[str, list] = defaultdict(list)

    def _load_config(self, cfg: dict) -> None:
        # schema 是 section 结构（section_detect/section_thresholds/section_ignore）
        detect = cfg.get("section_detect", {}) or {}
        th = cfg.get("section_thresholds", {}) or {}
        ig = cfg.get("section_ignore", {}) or {}
        self.detect_bot_speech = bool(detect.get("detect_bot_speech", False))
        self.bot_speech_block_session = bool(detect.get("bot_speech_block_session", True))
        self.detect_user_msgs = bool(detect.get("detect_user_msgs", False))
        self.detect_session_msgs = bool(detect.get("detect_session_msgs", False))
        # 私聊额外信号独立开关（默认关：私聊是用户主动找 bot 聊天，
        # 消息频率属正常交流，用户主动开启后才统计）
        self.dm_detect_user_msgs = bool(detect.get("dm_detect_user_msgs", False))
        self.dm_detect_session_msgs = bool(detect.get("dm_detect_session_msgs", False))
        self.waking_words = detect.get("waking_words", [])
        self.bot_speech_window = max(1.0, _safe_float(th.get("bot_speech_window_seconds"), 300))
        self.bot_speech_threshold = max(1, _safe_int(th.get("bot_speech_threshold"), 10))
        self.user_msgs_window = max(1.0, _safe_float(th.get("user_msgs_window_seconds"), 60))
        self.user_msgs_threshold = max(1, _safe_int(th.get("user_msgs_threshold"), 10))
        self.session_msgs_window = max(1.0, _safe_float(th.get("session_msgs_window_seconds"), 60))
        self.session_msgs_threshold = max(1, _safe_int(th.get("session_msgs_threshold"), 20))
        # 私聊额外信号独立参数（与群聊分离）
        self.dm_user_msgs_window = max(1.0, _safe_float(th.get("dm_user_msgs_window_seconds"), 60))
        self.dm_user_msgs_threshold = max(1, _safe_int(th.get("dm_user_msgs_threshold"), 10))
        self.dm_session_msgs_window = max(1.0, _safe_float(th.get("dm_session_msgs_window_seconds"), 60))
        self.dm_session_msgs_threshold = max(1, _safe_int(th.get("dm_session_msgs_threshold"), 20))
        self.default_ignore_duration = max(1, _safe_int(ig.get("default_ignore_duration"), 180))
        # 额外信号默认屏蔽时长（独立于 default_ignore_duration：额外信号通知建议的 duration）
        self.extra_default_duration = max(1, _safe_int(ig.get("extra_default_duration"), 180))
        self.extra_allow_bot_duration = bool(ig.get("extra_allow_bot_duration", True))
        self.extra_max_duration = max(0, _safe_int(ig.get("extra_max_duration"), 300))
        self.fixed_duration = max(0, _safe_int(ig.get("fixed_duration"), 0))
        self.max_duration = max(0, _safe_int(ig.get("max_duration"), 0))
        self.notify_unblock = bool(ig.get("notify_unblock", True))
        self.persist = bool(ig.get("persist", True))
        # 主动屏蔽工具开关（manage_ignore）：关闭后 bot 不再能主动屏蔽骚扰
        self.enable_manage_ignore = bool(ig.get("enable_manage_ignore", True))
        # 作用域/白名单（section_harass_scope）
        hscope = cfg.get("section_harass_scope", {}) or {}
        self.harass_scope_sessions = hscope.get("harass_scope_sessions", [])
        self.harass_whitelist_users = hscope.get("harass_whitelist_users", [])
        self.harass_whitelist_sessions = hscope.get("harass_whitelist_sessions", [])
        # 构造 HarassDetector 需要的 section 结构（section_poke/at/keyword/reply）
        self._harass_cfg = {}
        # 额外信号独立配置（HarassDetector 特判用，不落 poke）
        self._harass_cfg["extra_allow_bot_duration"] = self.extra_allow_bot_duration
        self._harass_cfg["extra_max_duration"] = self.extra_max_duration
        self._harass_cfg["extra_default_duration"] = self.extra_default_duration
        for kind, key in (("poke", "poke"), ("at", "at"), ("keyword", "keyword"), ("reply", "reply")):
            self._harass_cfg[f"section_{kind}"] = {
                "enabled": bool(detect.get(f"detect_{key}", kind in ("poke", "at"))),
                "window_seconds": _safe_float(th.get(f"{key}_window_seconds"), 60),
                "threshold": _safe_int(th.get(f"{key}_threshold"), 3 if kind != "keyword" else 5),
                "default_duration": self.default_ignore_duration,
                "allow_bot_duration": True,
                "max_duration": self.max_duration,
                "scope": th.get(f"{key}_scope", "per_user"),
            }
        self._harass_cfg["harass_scope_sessions"] = self.harass_scope_sessions
        self._harass_cfg["harass_whitelist_users"] = self.harass_whitelist_users
        self._harass_cfg["harass_whitelist_sessions"] = self.harass_whitelist_sessions

    @staticmethod
    def _safe_plugin_enabled(pm, pid):
        try:
            en = pm.is_plugin_enabled(pid)
            if asyncio.iscoroutine(en):
                return en
            return bool(en)
        except Exception:
            return False

    NOTICE_MAX_PENDING = 32
    NOTICE_MAX_AGE = 1800.0
    NOTICE_SESSION_TTL = 300.0

    @staticmethod
    def _notice_key(message) -> str:
        mid = getattr(message, "message_id", None)
        if mid is not None and str(mid).strip().lower() not in ("", "none", "null"):
            return f"m:{mid}"
        return f"o:{id(message)}"

    def _queue_notice(self, sid: str, text: str, keys=None, kind: str = "", ttl: float = 0.0) -> None:
        keys = tuple(str(k) for k in (keys or ()) if k)
        if not ttl:
            ttl = self.NOTICE_SESSION_TTL if not keys else self.NOTICE_MAX_AGE
        items = self._pending_notices[sid]
        items.append({"text": text, "keys": keys, "kind": kind,
                      "created": time.time(), "ttl": float(ttl)})
        if len(items) > self.NOTICE_MAX_PENDING:
            del items[:-self.NOTICE_MAX_PENDING]

    def _requeue_notices(self, sid: str, items) -> None:
        if not items:
            return
        cur = self._pending_notices[sid]
        for item in items:
            cur.append(item)
        if len(cur) > self.NOTICE_MAX_PENDING:
            del cur[:-self.NOTICE_MAX_PENDING]

    def _drain_notices(self, sid: str, batch_keys) -> list:
        items = self._pending_notices.pop(sid, [])
        now = time.time()
        keys_set = set(batch_keys or ())
        out = []
        for item in items:
            try:
                if now - float(item.get("created", 0)) > float(item.get("ttl", self.NOTICE_MAX_AGE)):
                    continue
                tk = item.get("keys") or ()
                if tk:
                    if not keys_set or not (set(tk) & keys_set):
                        continue
                out.append(item)
            except Exception:
                continue
        return out

    def _prune_notices(self, now: float = None) -> None:
        now = time.time() if now is None else now
        for sid in list(self._pending_notices.keys()):
            keep = []
            for item in self._pending_notices.get(sid) or []:
                try:
                    if now - float(item.get("created", 0)) <= float(item.get("ttl", self.NOTICE_MAX_AGE)):
                        keep.append(item)
                except Exception:
                    pass
            if keep:
                self._pending_notices[sid] = keep[-self.NOTICE_MAX_PENDING:]
            else:
                self._pending_notices.pop(sid, None)

    def _inject_notice(self, req, text: str) -> bool:
        try:
            prompts = getattr(req, "user_prompt", None)
            if prompts is None:
                return False
            if _Prompt is not None:
                prompt = _Prompt(text, name="anti_harass_notice", source="system",
                                 render_template=False, persist=False)
            else:
                prompt = type("_NP", (), {
                    "name": "anti_harass_notice", "source": "system", "content": text,
                    "persist": False, "render_template": False,
                    "to_string": lambda s: (s.content or "") + "\n",
                })()
            prompts.insert(0, prompt)
            try:
                setattr(req, "_anti_harass_notice_text", text)
            except Exception:
                pass
            return True
        except Exception:
            return False

    def _ensure_notice(self, req) -> None:
        text = getattr(req, "_anti_harass_notice_text", None)
        if not text:
            return
        try:
            for p in getattr(req, "user_prompt", []) or []:
                if getattr(p, "content", None) == text:
                    return
        except Exception:
            return
        if not self._inject_notice(req, text):
            logger.warning("[AntiHarass] 通知复核补注入失败（本轮通知丢失）")

    async def _active_sz_chat_ids(self) -> list:
        """检测当前启用的 S/Z 新版聊天插件（内置同款防骚扰，需互斥）。"""
        try:
            pm = getattr(self.ctx, "plugin_mgr", None) or getattr(self.ctx, "plugin_manager", None)
            if pm is None:
                return []
            infos = pm.list_plugins() if hasattr(pm, "list_plugins") else []
            found = []
            for info in (infos or []):
                pid = str(getattr(info, "plugin_id", "") or getattr(info, "id", "") or "")
                name = str(getattr(info, "name", "") or getattr(info, "display_name", "") or "")
                if not pid:
                    continue
                key = (pid + " " + name).lower()
                if pid.lower() == _SELF_PLUGIN_ID:
                    continue
                if any(x in key for x in ("sustained-chat", "sustained_chat",
                                          "default-chat（z）", "default-chat(z)", "default_chat_z")):
                    en = pm.is_plugin_enabled(pid)
                    if asyncio.iscoroutine(en):
                        en = await en
                    if en:
                        found.append(pid)
            return found
        except Exception:
            return []

    async def _deferred_standdown(self):
        """延后到 init_plugin 完成组件注册后，再由框架正常停用本插件。"""
        try:
            await asyncio.sleep(0)
            if not self._standby:
                return
            pm = getattr(self.ctx, "plugin_mgr", None) or getattr(self.ctx, "plugin_manager", None)
            if pm is not None and hasattr(pm, "set_plugin_enabled"):
                await pm.set_plugin_enabled(_SELF_PLUGIN_ID, False)
        except Exception:
            pass

    @on.loaded(priority=Priority.HIGH)
    async def _on_loaded_conflict_check(self, *_):
        if self._standby:
            return
        active = await self._active_sz_chat_ids()
        if not active:
            return
        self._standby = True
        logger.warning(
            f"[AntiHarass] 检测到 S/Z 新版聊天插件已启用（{', '.join(active)}）："
            "其已内置同款防骚扰，本插件自动待命/停用以免重复处理"
        )
        try:
            pm = getattr(self.ctx, "plugin_mgr", None) or getattr(self.ctx, "plugin_manager", None)
            if pm is not None and hasattr(pm, "set_plugin_enabled"):
                await pm.set_plugin_enabled(_SELF_PLUGIN_ID, False)
        except Exception:
            pass

    async def initialize(self):
        self.data_dir = self.ctx.get_plugin_data_dir()
        # 互斥：S/Z 新版聊天插件已启用时无需本插件（旧版 S/Z 或不含防骚扰的聊天插件场景才使用本插件）
        active = await self._active_sz_chat_ids()
        if active:
            self._standby = True
            logger.warning(
                f"[AntiHarass] 检测到 S/Z 新版聊天插件已启用（{', '.join(active)}）："
                "其已内置同款防骚扰，本插件自动停用以免重复处理"
            )
            try:
                self._standdown_task = asyncio.create_task(self._deferred_standdown())
            except Exception:
                pass
            return
        if self.persist:
            self._persist_path = os.path.join(self.data_dir, "ignore_list.json")
            self._load_persist()
            self._persist_task = asyncio.create_task(self._persist_loop())
        # 额外信号计数回收 + 过期屏蔽清理/到期通知
        self._prune_task = asyncio.create_task(self._prune_loop())
        logger.info("[AntiHarass] 防骚扰插件已加载")

    async def terminate(self):
        if self._standdown_task is not None and not self._standdown_task.done():
            try:
                if self._standdown_task is not asyncio.current_task():
                    self._standdown_task.cancel()
            except Exception:
                pass
        if self._persist_task and not self._persist_task.done():
            self._persist_task.cancel()
            try:
                await asyncio.wait_for(self._persist_task, timeout=3.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass
        if self._prune_task and not self._prune_task.done():
            self._prune_task.cancel()
            try:
                await asyncio.wait_for(self._prune_task, timeout=3.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass
        try:
            self._pending_notices.clear()
        except Exception:
            pass
        # shutdown：若屏蔽名单有未落盘变更则最后同步写一次
        if self._persist_dirty and not self._standby:
            await asyncio.to_thread(self._save_persist)
        logger.info("[AntiHarass] 防骚扰插件已终止")

    async def _prune_loop(self):
        """每分钟清理过期屏蔽/上下文；每小时回收 7 天无活动额外信号计数。"""
        tick = 0
        while True:
            try:
                await asyncio.sleep(60)
                tick += 1
                now = time.time()
                try:
                    expired = self.harass.prune()
                except Exception:
                    expired = []
                # ignore 上下文过期清理（防 _ignore_ctx 随会话数无限增长）
                for k, exp in list(self._ignore_ctx.items()):
                    if exp <= now:
                        self._ignore_ctx.pop(k, None)
                self._prune_notices(now)
                # 到期通知（notify_unblock）：按会话合并通知，跳过全局通配项
                if expired and self.notify_unblock:
                    groups = {}
                    for s, uid, kind in expired:
                        if not s or s == "*":
                            continue
                        groups.setdefault(s, []).append(f"{uid}:{kind}")
                    for sid, items in groups.items():
                        preview = ", ".join(items[:10])
                        if len(items) > 10:
                            preview += f" 等 {len(items)} 项"
                        await self._send_notice(
                            sid,
                            f"[System: 屏蔽已到期并自动解除：{preview}。这些用户/类型将恢复进入对话。]",
                            keys=(), kind="unblock", ttl=self.NOTICE_SESSION_TTL,
                        )
                if tick % 60 == 0:
                    for sid in list(self._extra_counts.keys()):
                        counts = self._extra_counts[sid]
                        recent = any(
                            any(ts >= now - 7 * 24 * 3600 for ts, *_ in q)
                            for q in counts.values()
                        )
                        if not recent:
                            self._extra_counts.pop(sid, None)
            except asyncio.CancelledError:
                return
            except Exception:
                logger.exception("[AntiHarass] prune loop error")

    # ---- 持久化 ----

    def _load_persist(self):
        try:
            if self._persist_path and os.path.exists(self._persist_path):
                with open(self._persist_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if not isinstance(data, dict):
                    logger.warning("[AntiHarass] 持久化文件格式无效（非 dict），已忽略")
                    return
                now = time.time()
                loaded = 0
                for key, until in data.items():
                    try:
                        until_f = float(until)
                    except (TypeError, ValueError):
                        continue
                    if until_f <= now:
                        continue
                    parts = str(key).split("|")
                    if len(parts) == 3:
                        self.harass._ignored[(parts[0], parts[1], parts[2])] = until_f
                        loaded += 1
                logger.info(f"[AntiHarass] 已加载 {loaded} 条持久化屏蔽")
        except Exception as e:
            logger.warning(f"[AntiHarass] 加载持久化失败: {e}")

    def _save_persist(self):
        tmp_path = None
        try:
            if not self._persist_path:
                return
            os.makedirs(os.path.dirname(self._persist_path), exist_ok=True)
            now = time.time()
            data = {}
            for (sid, uid, kind), until in list(self.harass._ignored.items()):
                if until > now:
                    # 永久屏蔽（inf）转大数持久化（json 不支持 Infinity）
                    data[f"{sid}|{uid}|{kind}"] = until if until != float("inf") else now + 10 * 365 * 24 * 3600
            tmp_path = f"{self._persist_path}.{os.getpid()}.{time.time_ns()}.tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp_path, self._persist_path)
            tmp_path = None
            self._persist_dirty = False
        except Exception as e:
            logger.warning(f"[AntiHarass] 保存持久化失败: {e}")
        finally:
            if tmp_path:
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass

    async def _persist_loop(self):
        while True:
            try:
                await asyncio.sleep(60)
                # 脏标记：仅屏蔽名单有变更时才落盘（同步写放到线程，避免阻塞事件循环）
                if self._persist_dirty:
                    await asyncio.to_thread(self._save_persist)
            except asyncio.CancelledError:
                return
            except Exception:
                logger.exception("[AntiHarass] persist loop error")

    # ---- 消息入口 ----

    @on.im_message(priority=Priority.HIGH)
    async def handle_msg(self, event: KiraMessageEvent, *_):
        if getattr(self, "_standby", False):
            return
        sid = event.session.sid
        # === 系统事件/框架提醒不计骚扰：publish_notice 注入的提醒（is_notice=True，
        #     nickname="system"，群聊 user_id="unknown"/私聊=session id，is_mentioned=True）
        #     与系统触发事件（user_id 以 system_ 前缀开头）既不是用户骚扰信号，
        #     也不应触发忽略逻辑——此前会反馈循环（提醒被计为 at 再触发新提醒）。
        #     注意：真实 QQ 戳一戳也是 is_notice 事件（sender 为真实用户），
        #     因此不能仅凭 is_notice 一刀切，必须叠加系统指纹判定 ===
        try:
            if self._is_system_event(event):
                logger.debug(f"[AntiHarass] 系统事件/提醒跳过骚扰统计: {sid}")
                return
        except Exception:
            pass
        # === 拉黑拦截：被屏蔽的用户/会话消息完全不进 LLM（不 buffer/flush/不触发） ===
        try:
            _uid = str(event.message.sender.user_id) if event.message.sender else "unknown"
            if self.harass.is_blocked(sid, _uid, time.time()):
                logger.debug(f"[AntiHarass] 拉黑拦截: {sid} 用户 {_uid} 的消息不进 LLM")
                try:
                    if not event.discard(True):
                        event.stop()
                except Exception:
                    event.discard()
                return
        except Exception:
            pass
        # === poke 屏蔽拦截：poke 单独屏蔽不拉黑普通消息（is_blocked 跳过 poke），
        #     但戳一戳事件本身要精确拦截：被屏蔽用户的 poke 事件不进 LLM ===
        try:
            if self._detect_kind(event) == "poke" and \
               self.harass.is_ignored(sid, _uid, "poke", time.time()):
                logger.debug(f"[AntiHarass] poke屏蔽拦截: {sid} 用户 {_uid} 的戳一戳不进 LLM")
                try:
                    if not event.discard(True):
                        event.stop()
                except Exception:
                    event.discard()
                return
        except Exception:
            pass
        # 注意：不在此记录 _last_ignore_sid（旧实现）。ignore tag 是 LLM 回复的
        # 输出，on_llm_response 已记录本次回复所属会话；handle_msg 里记录会被
        # 任意新消息（含不触发 LLM 的围观消息）覆盖，造成 tag 作用到错误会话的竞态。
        # 唤醒词检测（区分真 @ 与唤醒词命中：框架在循环前已标记真 @）
        _was_mentioned = bool(getattr(event, "is_mentioned", False))
        for m in getattr(event.message, "chain", []):
            if isinstance(m, Text) and any(w in m.text for w in self.waking_words):
                event.message.is_mentioned = True
                if not _was_mentioned:
                    event._wake_source = "keyword"
                break
        if _was_mentioned:
            event._wake_source = "at"
        now = time.time()
        user_id = str(event.message.sender.user_id) if event.message.sender else "unknown"
        current_key = self._notice_key(event.message)

        # 核心检测（戳/at/关键词/引用）
        # === 空通知事件过滤：QQ 戳一戳别人等系统通知（message_id=None、零内容元素）。
        #     完全不进评分/前文/判定/顺延/骚扰统计（群聊/私聊一致）；poke bot 事件框架会构造 [Poke ...] 文本
        #     （chain 非空）→ 保留（原生唤醒/骚扰语义）；[System: ...] 系统提示、图片/语音/贴纸
        #     等真实消息内容 → 链非空 → 保留 ===
        try:
            if getattr(event, "is_notice", False):
                _chain = list(getattr(getattr(event, "message", None), "chain", None) or [])
                if not _chain:
                    logger.debug(f"[AntiHarass] 空通知事件忽略(无内容): {event.session.sid}")
                    try:
                        if not event.discard(True):
                            event.stop()
                    except Exception:
                        event.discard()
                    return
        except Exception:
            pass

        kind = self._detect_kind(event)
        if kind:
            notice = self.harass.check(sid, kind, user_id, now)
            if notice:
                await self._send_notice(sid, notice, keys=(current_key,), kind="harass")

        # 额外信号（user_msgs/session_msgs 群聊与私聊都可检测，各自独立开关/参数：
        # 群聊走 detect_user_msgs/session_msgs + user/session_msgs_* 参数；
        # 私聊走 dm_detect_user_msgs/session_msgs + dm_* 参数，默认关。
        # bot_speech 仅群聊（私聊 bot 发言频率由自身主动逻辑控制，不构成骚扰信号）。
        _is_group = bool(getattr(event, "is_group_message", lambda: True)())
        if _is_group:
            if self.detect_user_msgs and not self.harass.is_whitelisted(sid, user_id) and not self.harass.is_ignored(sid, user_id, "user_msgs", now):
                dq = self._extra_counts[sid]["user_msgs"]
                dq.append((now, user_id, current_key))
                n = sum(1 for ts, u, _k in dq if ts >= now - self.user_msgs_window and u == user_id)
                if n >= self.user_msgs_threshold:
                    keys = tuple({k for ts, u, k in dq if ts >= now - self.user_msgs_window and u == user_id})
                    dq.clear()
                    await self._send_notice(sid, self._build_extra_notice("user_msgs", user_id, n, self.user_msgs_window, self.user_msgs_threshold), keys=keys, kind="user_msgs")
            if self.detect_session_msgs and not self.harass.is_whitelisted(sid, user_id) and not self.harass.is_ignored(sid, user_id, "session_msgs", now):
                dq = self._extra_counts[sid]["session_msgs"]
                dq.append((now, user_id, current_key))
                n = sum(1 for ts, _u, _k in dq if ts >= now - self.session_msgs_window)
                if n >= self.session_msgs_threshold:
                    keys = tuple({k for ts, _u, k in dq if ts >= now - self.session_msgs_window})
                    dq.clear()
                    await self._send_notice(sid, self._build_extra_notice("session_msgs", user_id, n, self.session_msgs_window, self.session_msgs_threshold), keys=keys, kind="session_msgs")
        else:
            # 私聊：独立开关（默认关），避免正常私聊被误判——用户开启后才统计
            if self.dm_detect_user_msgs and not self.harass.is_whitelisted(sid, user_id) and not self.harass.is_ignored(sid, user_id, "user_msgs", now):
                dq = self._extra_counts[sid]["user_msgs"]
                dq.append((now, user_id, current_key))
                n = sum(1 for ts, u, _k in dq if ts >= now - self.dm_user_msgs_window and u == user_id)
                if n >= self.dm_user_msgs_threshold:
                    keys = tuple({k for ts, u, k in dq if ts >= now - self.dm_user_msgs_window and u == user_id})
                    dq.clear()
                    await self._send_notice(sid, self._build_extra_notice("user_msgs", user_id, n, self.dm_user_msgs_window, self.dm_user_msgs_threshold), keys=keys, kind="user_msgs")
            if self.dm_detect_session_msgs and not self.harass.is_whitelisted(sid, user_id) and not self.harass.is_ignored(sid, user_id, "session_msgs", now):
                dq = self._extra_counts[sid]["session_msgs"]
                dq.append((now, user_id, current_key))
                n = sum(1 for ts, _u, _k in dq if ts >= now - self.dm_session_msgs_window)
                if n >= self.dm_session_msgs_threshold:
                    keys = tuple({k for ts, _u, k in dq if ts >= now - self.dm_session_msgs_window})
                    dq.clear()
                    await self._send_notice(sid, self._build_extra_notice("session_msgs", user_id, n, self.dm_session_msgs_window, self.dm_session_msgs_threshold), keys=keys, kind="session_msgs")

    @on.llm_response(priority=Priority.HIGH)
    async def on_llm_response(self, event: KiraMessageBatchEvent, resp, *_):
        if getattr(self, "_standby", False):
            return
        sid = None
        try:
            sid = str(event.sid)
        except Exception:
            sid = None
        # 必须在每一步（含 tool_calls 中间步）设置 contextvar：tag 处理器沿任务链读取
        # 当前响应会话；否则继承旧 sid 会把 ignore 作用到错误会话。
        if sid:
            try:
                _RESP_SID.set(sid)
            except Exception:
                pass
        if getattr(resp, "tool_calls", None):
            return
        if sid:
            now = time.time()
            if len(self._ignore_ctx) > 512:
                for k, exp in list(self._ignore_ctx.items()):
                    if exp <= now:
                        self._ignore_ctx.pop(k, None)
            self._ignore_ctx[sid] = now + 300
            self._last_ignore_sid = sid

    def _consume_ignore_sid(self, sid: Optional[str]) -> Optional[str]:
        """从 _ignore_ctx 解析 ignore tag 应作用的会话：
        非空 sid 命中未过期条目 → 返回该 sid（顺手清理过期条目）；
        否则全局扫描，仅当未过期条目唯一时返回其 sid（多条=无法安全定位，放弃）。"""
        now = time.time()
        if sid:
            exp = self._ignore_ctx.get(sid)
            if exp is not None:
                if exp > now:
                    return sid
                self._ignore_ctx.pop(sid, None)
        alive = []
        for k, exp in list(self._ignore_ctx.items()):
            if exp <= now:
                self._ignore_ctx.pop(k, None)
            else:
                alive.append(k)
        return alive[0] if len(alive) == 1 else None

    @on.llm_request(priority=Priority.HIGH)
    async def on_llm_request(self, event: KiraMessageBatchEvent, req: LLMRequest, *_):
        if getattr(self, "_standby", False):
            return
        # 通知只随真实 LLM 请求注入；不 publish_notice / 不产生额外唤醒
        try:
            sid = getattr(event, "sid", None) or getattr(getattr(event, "session", None), "sid", None)
            if sid is not None:
                sid = str(sid)
                batch_keys = {self._notice_key(m) for m in (getattr(event, "messages", None) or [])}
                items = self._drain_notices(sid, batch_keys)
                if items:
                    text = "\n".join(n.get("text", "") for n in items if n.get("text"))
                    if not self._inject_notice(req, text):
                        self._requeue_notices(sid, items)
        except Exception:
            logger.exception("[AntiHarass] 通知注入异常（已自捕获）")
        # 动态工期说明：manage_ignore 的 duration 默认值取自当前配置（不写死）
        self._update_tool_hint(req)
        # 主动屏蔽工具开关：关闭时从 tool_set 移除 manage_ignore（bot 不再能主动屏蔽）
        if not self.enable_manage_ignore:
            self._filter_tools(req.tool_set, ["manage_ignore"], "exact")
            logger.debug("[AntiHarass] manage_ignore 工具已禁用（enable_manage_ignore=false）")

    @on.llm_request(priority=-90)
    async def ensure_notice(self, event: KiraMessageBatchEvent, req: LLMRequest, *_):
        if getattr(self, "_standby", False):
            return
        try:
            self._ensure_notice(req)
        except Exception:
            pass

    def _update_tool_hint(self, req):
        """动态更新 manage_ignore 工具描述：把 duration 默认时长从配置读出（不写死）。

        框架在 ON_LLM_REQUEST 钩子后会重新 request.tools = tool_set.to_list()，
        因此修改工具实例的参数描述会真实生效；实例被 tool_mgr 持有，配置热重载
        后每次请求自动反映最新值。
        """
        try:
            tool_set = getattr(req, "tool_set", None)
            if not tool_set:
                return
            tool = tool_set.get("manage_ignore")
            if tool is None:
                return
            default_d = self.default_ignore_duration
            params = getattr(tool, "parameters", None)
            if not isinstance(params, dict):
                return
            dur = params.get("properties", {}).get("duration")
            if isinstance(dur, dict):
                dur["description"] = (
                    f"屏蔽时长（秒）。留空/0=用默认时长（当前配置 {default_d} 秒）；-1 表示永久（未设最大时长限制时；有上限则按最大允许值）"
                )
        except Exception:
            pass

    def _filter_tools(self, tool_set, blacklist, mode: str):
        """按黑名单过滤 ToolSet（BaseTool 实例，tool.name + remove）。"""
        if not blacklist or not tool_set or not getattr(tool_set, "tools", None):
            return
        to_remove: list[str] = []
        for tool in list(tool_set.tools):
            name = getattr(tool, "name", None) or ""
            if not name:
                continue
            if mode == "partial":
                if any(kw in name for kw in blacklist):
                    to_remove.append(name)
            else:
                if name in blacklist:
                    to_remove.append(name)
        if to_remove:
            tool_set.remove(*to_remove)
            logger.debug(f"[AntiHarass] 已从 tool_set 移除工具: {to_remove}")

    @on.message_sent(priority=Priority.LOW)
    async def on_message_sent(self, event, action=None, result=None, *_):
        if getattr(self, "_standby", False):
            return
        if not self.detect_bot_speech:
            return
        # bot_speech 仅群聊：私聊 bot 发言频率由自身主动逻辑控制，不构成骚扰信号
        if not getattr(event, "is_group_message", lambda: True)():
            return
        # 失败发送不计入 bot 发言条数（3.5.2 result.ok）
        if result is not None and not bool(getattr(result, "ok", True)):
            return
        try:
            sid = str(event.session.sid)
        except Exception:
            return
        if self.harass.is_whitelisted(sid):
            return
        now = time.time()
        if not self.harass.is_ignored(sid, "bot", "bot_speech", now):
            self._extra_counts[sid]["bot_speech"].append((now, "bot", ""))
            n = sum(1 for ts, _u, _k in self._extra_counts[sid]["bot_speech"] if ts >= now - self.bot_speech_window)
            if n >= self.bot_speech_threshold:
                self._extra_counts[sid]["bot_speech"].clear()
                await self._send_notice(sid, self._build_extra_notice("bot_speech", "bot", n, self.bot_speech_window, self.bot_speech_threshold), keys=(), kind="bot_speech", ttl=self.NOTICE_SESSION_TTL)

    def _is_system_event(self, event) -> bool:
        """判定框架系统事件/提醒（publish_notice 注入、system_ 触发的主动消息）。

        指纹（任一命中）：
        - sender.user_id 以 "system_" 开头（system_proactive_dm/system_scheduled 等）
        - sender.nickname == "system" 且 message_id == "system_message"
        - is_notice=True 且发送者是系统指纹（nickname=="system" 或 user_id 空/"unknown"）
          ——真实 QQ poke 等 notice 的 sender 是真实用户，不受影响
        """
        try:
            msg = getattr(event, "message", None)
            sender = getattr(msg, "sender", None) or getattr(event, "sender", None)
            uid = str(getattr(sender, "user_id", "") or "")
            nick = str(getattr(sender, "nickname", "") or "")
            if uid.startswith("system_"):
                return True
            mid = str(getattr(event, "message_id", "") or getattr(msg, "message_id", "") or "")
            if nick == "system" and mid == "system_message":
                return True
            if getattr(event, "is_notice", False) and (nick == "system" or uid in ("", "unknown")):
                return True
        except Exception:
            pass
        return False

    def _detect_kind(self, event) -> Optional[str]:
        # 双保险：系统触发事件（system_ 前缀 user_id）不参与任何信号检测
        try:
            _sender = getattr(getattr(event, "message", None), "sender", None) or getattr(event, "sender", None)
            if str(getattr(_sender, "user_id", "") or "").startswith("system_"):
                return None
        except Exception:
            pass
        if getattr(event, "is_notice", False):
            raw = getattr(event, "raw_message", None)
            if isinstance(raw, dict) and raw.get("notice_type") == "notify" and raw.get("sub_type") == "poke":
                return "poke"
            return None
        # 私聊消息：框架（qq.py 私聊路径）is_mentioned 写死 True（私聊=天然提及，
        # 无 @ 概念），at/关键词/引用检测对私聊无意义——会把正常私聊误判成骚扰。
        # 只保留上述 poke 检测，其余 kind 对私聊一律不检测。
        if not getattr(event, "is_group_message", lambda: True)():
            return None
        for m in getattr(event.message, "chain", []):
            if isinstance(m, Reply):
                return "reply"
        if getattr(event.message, "is_mentioned", False) or getattr(event, "is_mentioned", False):
            # 区分 at 与关键词唤醒：宿主 handle_msg 已标记 _wake_source
            src = getattr(event, "_wake_source", None)
            if src == "keyword":
                return "keyword"
            return "at"
        return None

    def _build_extra_notice(self, kind: str, user_id: str, n: int, window: float, threshold: int) -> str:
        """时长建议动态取配置允许的最大值（extra_max_duration，未启钳制时回落
        extra_default_duration）；不教 -1（永久仅在 hint 中说明，避免绕过钳制）。
        bot_speech + bot_speech_block_session 开启：教会话级拉黑标签（输入=拉黑当前会话）；
        关闭则仅提醒。user_msgs/session_msgs 教定向 + 全拉黑两选项。"""
        label = {"bot_speech": "you spoke", "user_msgs": f"user {user_id} sent",
                 "session_msgs": "this session received"}[kind]
        dur = self.extra_max_duration if self.extra_max_duration > 0 else self.extra_default_duration
        if kind == "bot_speech":
            if self.bot_speech_block_session:
                return (
                    f"[System: you spoke {n} messages in {int(window)}s (threshold {threshold}). "
                    f"Reply with <ignore>all|duration:{dur}</ignore> to block this session "
                    f"(all messages stop entering the LLM, restore after {dur}s), "
                    f"or <ignore>none</ignore> to do nothing.]"
                )
            return (
                f"[System: you spoke {n} messages in {int(window)}s (threshold {threshold}). "
                f"Consider slowing down and only reply when mentioned.]"
            )
        return (
            f"[System: {label} {n} messages in {int(window)}s (threshold {threshold}). "
            f"Reply with <ignore>user:{user_id}|type:{kind}|duration:{dur}</ignore> to block, "
            f"or <ignore>user:{user_id}|duration:{dur}</ignore> to fully block, "
            f"or <ignore>none</ignore> to do nothing. Ignore lasts {dur}s (max allowed).]"
        )

    async def _send_notice(self, sid: str, text: str, keys=None, kind: str = "", ttl: float = 0.0):
        """只入 pending 队列；由下一次真实 on_llm_request 注入，不 publish_notice。"""
        try:
            _preview = str(text).replace("\n", " ")[:160]
            logger.info(
                f"[AntiHarass] 通知已触发并挂起 session={sid} kind={kind or 'notice'} "
                f"trigger={len(keys or ())}（不唤醒，随下次真实批次注入）: {_preview}"
            )
        except Exception:
            pass
        self._queue_notice(sid, text, keys=keys, kind=kind, ttl=ttl)

    # ---- XML tag ----

    @register.tag(name="ignore", description="拉黑用户：屏蔽后该用户/会话的所有消息不再进入（含戳一戳/at/关键词/引用/刷屏）。输出 <ignore>user|duration:N</ignore> 拉黑目标用户，<ignore>all|duration:N</ignore> 拉黑所有用户，<ignore>user|type:poke|duration:N</ignore> 只屏蔽戳一戳（其他形式正常），<ignore>none</ignore> 不屏蔽。duration 为秒，留空用默认值，-1 表示永久（未设最大时长限制时；有上限则按最大允许值）。", parent=None)
    async def handle_ignore(self, value: str, **kwargs) -> list:
        if getattr(self, "_standby", False):
            return []
        value = (value or "").strip()
        if not value or value.lower() == "none":
            return []
        # 记录本次 tag 所属会话上下文（框架若透传 event 则最准，防跨会话竞态）
        _ev = kwargs.get("event")
        if _ev is not None:
            try:
                _sid = str(_ev.session.sid)
                if _sid:
                    _RESP_SID.set(_sid)
            except Exception:
                pass
        parts = [p.strip() for p in value.split("|")]
        target = parts[0].lower()
        kind = "all"
        duration = 0
        for p in parts[1:]:
            if p.startswith("type:"):
                kind = p.split(":", 1)[1].strip() or "all"
            elif p.startswith("duration:"):
                try:
                    duration = int(p.split(":", 1)[1])
                except (ValueError, IndexError):
                    duration = 0
        # 消费：上下文 sid 优先（须命中未过期记录）；上下文缺失/不匹配时仅当
        # _ignore_ctx 唯一存活时才回退，绝不猜已被覆盖的 _last_ignore_sid
        sid_ctx = _RESP_SID.get()
        sid = sid_ctx if sid_ctx and sid_ctx in self._ignore_ctx else self._consume_ignore_sid(None)
        if sid is None:
            return []
        if kind != "all" and kind not in ALL_KINDS:
            logger.warning(f"[AntiHarass] 未知 type 参数，忽略该 ignore 标签: {kind!r}")
            return []
        # 固定时长优先；-1 = 永久屏蔽（透传）；0/空 = 用默认时长
        if self.fixed_duration > 0:
            duration = self.fixed_duration
        elif duration < 0:
            pass  # -1 永久，交给 apply_ignore 处理
        elif duration == 0:
            duration = self.default_ignore_duration
        if duration > 0 and self.max_duration > 0:
            duration = min(duration, self.max_duration)
        uid = "*" if target == "all" else (target[5:] if target.startswith("user:") else target)
        # kind=all 时展开全部 7 类（4 核心 + 3 额外信号，与 apply_ignore/unblock 一致）——拉黑语义：all 含 poke
        kinds = ALL_KINDS if kind == "all" else (kind,)
        if uid == "user" or not uid:
            # 无具体 user ID：先定位唯一/最近触发者，再对该用户应用全部 kinds
            # （旧实现按每种 kind 各自反查，可能一次误拉黑多个用户）
            last_uid = self.harass._last_trigger_user(sid, "all" if kind == "all" else kind)
            if last_uid:
                for k in kinds:
                    self.harass.apply_ignore(sid, last_uid, k, duration)
            else:
                logger.warning(f"[AntiHarass] 无法确定目标用户，未屏蔽: {sid} {kind}")
        else:
            for k in kinds:
                self.harass.apply_ignore(sid, uid, k, duration)
        logger.info(f"[AntiHarass] 屏蔽: {uid} {kind} {duration}s")
        return []

    # ---- 工具接口 ----

    @register.tool(
        name="manage_ignore",
        description="管理骚扰屏蔽：屏蔽某个用户/会话/某种唤醒方式，或提前解除屏蔽。bot 觉得被骚扰、或人设要求时调用。",
        params={
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["block", "unblock", "list"],
                           "description": "block=屏蔽，unblock=解除屏蔽，list=查看当前屏蔽列表"},
                "target_type": {"type": "string", "enum": ["user", "session", "all"],
                                "description": "屏蔽对象：user=某个用户，session=某个会话，all=全局"},
                "target_id": {"type": "string",
                              "description": "目标 ID：target_type=user 时是用户 ID，=session 时是会话 ID，=all 时留空"},
                "block_type": {"type": "string", "enum": ["poke", "all"],
                               "description": "屏蔽类型：poke=只屏蔽戳一戳（其他形式正常），all=拉黑（该用户/会话所有消息不再进入，含戳一戳）", "default": "all"},
                "duration": {"type": "integer",
                             "description": "屏蔽时长（秒）。留空用默认；-1 永久", "default": 0},
            },
            "required": ["action", "target_type"],
        },
    )
    async def manage_ignore(self, event, action: str, target_type: str, target_id: str = "",
                            block_type: str = "all", duration: int = 0) -> str:
        if getattr(self, "_standby", False):
            return "S/Z 新版聊天插件已接管防骚扰功能，本插件待命中"
        try:
            sid = str(event.session.sid)
        except Exception:
            sid = str(getattr(event, "sid", ""))
        if action not in ("block", "unblock", "list"):
            return f"未知 action: {action}"
        if block_type not in ("poke", "all"):
            return "block_type 仅支持 poke / all"
        if target_type not in ("user", "session", "all"):
            return f"未知 target_type: {target_type}"
        if action == "list":
            return self.harass.list_ignored(sid)
        if action == "unblock":
            if target_type == "all":
                return "请指定要解除的用户或会话"
            if target_type == "session":
                # 会话级屏蔽的存储键是 (sid, "*", kind)——按 target_id 解永远匹配不上，
                # 必须用 "*" 逐类解除
                n = self.harass.unblock_count(sid, "*", ALL_KINDS if block_type == "all" else (block_type,))
                result = f"已解除会话 {sid} 的屏蔽（{n} 条）" if n else "未找到该会话的屏蔽"
                logger.info(f"[AntiHarass] 解除屏蔽(工具): session {sid} {block_type} → {result}")
                return result
            if not str(target_id or "").strip():
                return "请提供 target_id"
            result = self.harass.unblock(sid, target_id, block_type)
            logger.info(f"[AntiHarass] 解除屏蔽(工具): {target_type} {target_id} {block_type} → {result}")
            return result
        # -1 = 永久屏蔽（工具描述约定），透传不覆盖；0/空 = 用默认时长
        if self.fixed_duration > 0:
            duration = self.fixed_duration
        elif duration < 0:
            pass  # -1 永久，交给 apply_ignore 处理
        elif duration == 0:
            duration = self.default_ignore_duration
        if duration > 0 and self.max_duration > 0:
            duration = min(duration, self.max_duration)
        if target_type == "all":
            # 全局屏蔽：作用于所有会话（与 s/z 版一致，键 (sid="*", user="*")）
            result = self.harass.apply_ignore("*", "*", block_type, duration)
            logger.info(f"[AntiHarass] 屏蔽(工具): all {block_type} {duration}s → {result}")
            return result
        if target_type == "session":
            result = self.harass.apply_ignore(sid, "*", block_type, duration)
            logger.info(f"[AntiHarass] 屏蔽(工具): session {sid} {block_type} {duration}s → {result}")
            return result
        if not str(target_id or "").strip():
            return "请提供 target_id"
        result = self.harass.apply_ignore(sid, target_id, block_type, duration)
        logger.info(f"[AntiHarass] 屏蔽(工具): user {target_id} {block_type} {duration}s → {result}")
        return result
