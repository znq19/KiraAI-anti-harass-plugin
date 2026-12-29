# KiraAI_anti_harass_plugin/防骚扰 v1.1.6

[![Ask DeepWiki](https://deepwiki.com/badge.svg)](https://deepwiki.com/znq19/KiraAI_anti_harass_plugin)

# — 让 AI 学会“拒绝骚扰”

> 一个独立的骚扰屏蔽插件：检测戳一戳、连续 at、连续关键词、引用唤醒、刷屏等骚扰信号，通知 bot，由 bot 用 XML 自主决策屏蔽谁、屏蔽多久。屏蔽名单持久化，重启不丢。

---

## 🎯 定位

本插件是从 **KiraAI_sustained_chat_plugin（s 版）** 与 **KiraAI_Default-Chat-Z（z 版）** 新版本中**拆出的独立防骚扰插件**。

- **与 s/z 新版本互斥**：s/z 新版本内置了同等的骚扰感知能力并接管，因此**不要**同时安装本插件与 s/z 新版本，否则会冲突。
- **适用场景**：如果你用的是**旧版** s/z（不含骚扰感知），或想单独给其他聊天插件补上防骚扰能力，就装本插件。
- 若同时安装，s/z 新版本会检测到本插件并自动停用接管；本插件检测到 S/Z 新版已启用时也会自动待命/停用（任意加载顺序与热启用均互斥）。

---

## 🚨 6 类信号检测（各自独立开关）

| 信号 | 检测方式 | 默认开关 |
|------|----------|----------|
| **戳一戳** | 时间窗内被戳次数达阈值 | ✅ 开 |
| **连续 at** | 时间窗内被 @ 次数达阈值 | ✅ 开 |
| **连续关键词** | 时间窗内命中唤醒词次数达阈值 | ⬜ 关 |
| **引用唤醒** | 时间窗内被引用回复次数达阈值 | ⬜ 关 |
| **bot 发言条数** | 时间窗内 bot 自己发言条数达阈值（防自己刷屏） | ⬜ 关 |
| **单用户消息条数** | 时间窗内某用户消息条数达阈值（防刷屏轰炸） | ⬜ 关 |
| **会话消息条数** | 时间窗内某会话消息条数达阈值（防群刷屏） | ⬜ 关 |

每个信号都有独立的**窗口时长**、**次数阈值**、**累计范围**（`per_user` 按单用户 / `all` 按会话）可配置。

检测到信号后，通知进入 pending 队列，**随下一次真实 LLM 请求注入 user_prompt**（不 publish_notice、不唤醒、不占批次消息条数、不出现在 QQ），由 bot 决定是否屏蔽。

---

## 🧠 XML 决策

bot 收到通知后，用 XML tag 输出决策：

```xml
<ignore>user:X|type:Y|duration:N</ignore>   <!-- 屏蔽用户 X 的 Y 类骚扰 N 秒 -->
<ignore>all|type:Y|duration:N</ignore>     <!-- 屏蔽所有用户的 Y 类骚扰 -->
<ignore>none</ignore>                        <!-- 不屏蔽 -->
```

- `type` 取值：`poke` / `at` / `keyword` / `reply` / `bot_speech` / `user_msgs` / `session_msgs` / `all`
- `duration` 留空用默认值（180s）；`-1` 表示永久

---

## 🛠️ manage_ignore 工具

bot 可主动调用 `manage_ignore` 工具管理屏蔽名单，无需等通知：

| 动作 | 说明 |
|------|------|
| **block** | 屏蔽某个用户 / 会话 / 全局，可指定唤醒方式与时长 |
| **unblock** | 提前解除某个用户 / 会话的屏蔽 |
| **list** | 查看当前屏蔽列表 |

```json
manage_ignore(action="block", target_type="user", target_id="123456", block_type="all", duration=300)
```

---

## ⚙️ 屏蔽参数

| 参数 | 默认 | 说明 |
|------|------|------|
| **默认屏蔽时长** | 180s | bot 不指定时长时使用的屏蔽时长 |
| **固定时长** | 0（不启用） | >0 时所有屏蔽都用该值，忽略 bot 传的时长 |
| **最大时长钳制** | 0（不限制） | >0 时 bot 传的时长超过则钳制 |
| **到期通知** | ✅ 开 | 屏蔽到期自动解除时通知 bot |
| **持久化** | ✅ 开 | 屏蔽名单保存到 data 目录，重启不丢 |

---

## 📦 安装方法

1. 将本插件文件夹放入 `data/plugins/`
2. 在 WebUI 插件设置中配置检测开关、阈值、屏蔽参数
3. 重启 KiraAI 或禁用/启用插件使配置生效
4. **注意**：若同时使用 s/z 新版本聊天插件，请停用本插件（聊天插件已内置同能力并接管）

---

## 📝 版本信息

- 当前版本：v1.1.5
- 兼容 KiraAI：v2.29.6+
- 作者：znq19

<details>
<summary>更新日志</summary>

### v1.1.6

- **通知触发日志**：骚扰 / 额外信号 / 到期解除等通知生成并挂起时打一条 INFO（`[AntiHarass] 通知已触发并挂起 session=... kind=... trigger=N（不唤醒，随下次真实批次注入）`），让用户知道触发了但不会唤醒 LLM。

### v1.1.5

- **防骚扰通知不再成为额外唤醒**：移除 `_send_notice` 的 `publish_notice(is_mentioned=True)`；通知只入 per-session pending 队列，随下一次真实 LLM 请求通过 `on_llm_request` 注入 `req.user_prompt`（`persist=False, render_template=False`），不产生 IM 事件、不出现在 QQ、不占批次消息条数、不落库。
- **通知按批次搭车**：核心骚扰（poke/at/keyword/reply）绑定触发消息 key；`user_msgs` / `session_msgs` 在阈值触发时收集窗口内消息 key；仅当当前 flush 批次仍包含触发消息时才注入，不在批次里就丢弃。
- **会话状态通知**：`bot_speech` 与 `notify_unblock` 无触发消息，使用 5 分钟短 TTL；仍不唤醒。pending 上限 32/会话、过期清理；注入失败按原对象回队保留触发 key；新增 `-90` `ensure_notice` 低位复核，防 KSM/CC 重建 `user_prompt` 后丢失。
- 版本 1.1.4 → 1.1.5

### v1.1.4
- **兼容 KiraAI 3.5.2**：`<ignore>` 标签改为 root 注册（根级与 `<msg>` 内两种写法均可执行；此前根级写法会被框架忽略导致屏蔽不生效）；`on_llm_response` 正确设置 `_RESP_SID` contextvar，跨会话 ignore 定位在真实并发回复下生效（回退只允许唯一存活候选，不再依赖会被覆盖的 `_last_ignore_sid`）。
- **与 S/Z 新版聊天插件互斥修复**：改用 `PluginManager.list_plugins()/is_plugin_enabled()` 正确识别 `sustained-chat` / `default-chat（z）`；检测到 S/Z 已启用时自动待命并延后停用，新增 `ON_LOADED` 复查与钩子待命守卫，热启用/加载顺序无关，避免重复检测/重复屏蔽。
- **内存/性能**：`is_blocked` 改 O(1) 字典查找；`HarassDetector.prune()` 接入定时回收（过期屏蔽 + 7 天无活动计数/最近触发者），`_ignore_ctx` 定期清理并上限 512；`notify_unblock` 到期通知真正生效（按会话合并、跳过全局通配）。
- **白名单**：额外信号（user_msgs/session_msgs/bot_speech）同样豁免白名单；`is_ignored`/`is_blocked` 白名单一致。
- **其它**：`on_message_sent` 不再统计失败发送（`result.ok=False`）；持久化原子写（临时文件 + `os.replace`）并校验坏数据；阈值/窗口/时长配置钳制非法值；schema 补齐四类信号的累计范围（`*_scope`）配置。

### v1.1.3
- **修复 `_last_ignore_sid` 跨会话竞态**：改为 sid 维度记录（`_ignore_ctx: sid→过期时间`，300s 有效）+ 响应会话上下文变量（contextvars）；ignore tag 消费时上下文 sid 优先、唯一存活条目回退，多会话并发回复不再把屏蔽打到错误会话（`_last_ignore_sid` 兼容保留）
- **系统事件与提醒不再计为骚扰信号、也不可被忽略**：框架 publish_notice 注入的提醒（is_notice=True、nickname="system"、群聊 user_id="unknown"/私聊=session id、is_mentioned=True）与系统触发事件（user_id 以 `system_` 前缀开头）在 handle_msg 入口直接跳过；`_detect_kind` 加 system_ 前缀双保险。真实 QQ poke 的 is_notice 事件（sender 为真实用户）不受影响——此前提醒会被计为 at 形成"提醒→再提醒"反馈循环
- **修复 manage_ignore 解除 session 屏蔽永不生效**：session 级屏蔽存储键是 `(sid, "*", kind)`，解除时误用 target_id 当用户键永远匹配不上；现按 `"*"` 逐类解除
- **修复 "all" 解除屏蔽遗漏额外信号类**：`apply_ignore`/`unblock`/ignore tag 三处 "all" 展开统一为 `ALL_KINDS`（poke/at/keyword/reply + bot_speech/user_msgs/session_msgs），此前 unblock("all") 只解 4 核心类，tag 屏蔽的额外信号类解不掉
- **新增与 S/Z 版插件共存提示**：加载时检测到已启用的 sustained_chat / Default-Chat-Z 插件则 warning 提示只启用其一（检测失败不影响加载）
- **持久化改脏标记 + 异步写**：屏蔽名单有变更才置脏，`_persist_loop` 仅在脏时经 `asyncio.to_thread` 落盘（不阻塞事件循环）；shutdown 时若脏最后同步写一次
- 版本 v1.1.2 → v1.1.3

### v1.1.2
- **-1 永久不再绕过钳制**：设置最大时长限制（max_duration/extra_max_duration>0）后，bot 输入 -1 按最大允许值执行（不再永久）；仅未启用上限时 -1 才真正永久；allow_bot_duration=False 时 -1 也强制默认时长。hint 已同步更新
- **白名单豁免**：`harass_whitelist_users` / `harass_whitelist_sessions` 中的用户/会话不受任何屏蔽影响（消息照常进入 LLM）——原先白名单仅挡检测不挡屏蔽

- **额外信号独立钳制配置**：user_msgs / bot_speech / session_msgs 不再兜落 poke 配置，新增 `extra_max_duration`（默认 300，0=不钳制）/ `extra_allow_bot_duration`（默认开）——bot 自设时长钳到上限，关闭则强制默认时长
- **通知动态教"允许最大值"**：额外信号通知里建议的 duration 动态取 `extra_max_duration`（未启钳制回落 `extra_default_duration`）；不再教 `-1`（永久仅在 hint 中说明，避免绕过钳制）
- **bot_speech 开关**：新增 `bot_speech_block_session`（默认开）——检测到 bot 发言过多时，通知教会话级拉黑标签 `<ignore>all|duration:N</ignore>`（输入 = 拉黑当前会话，所有消息停止进入 LLM，N 秒后自动恢复）；关闭则仅提醒（bot 自觉）
- **hint 补全**：`<ignore>` 标签描述补"-1 表示永久"；通知补"fully block"（全拉黑）选项
- 版本 v1.1.1 → v1.1.2

### v1.1.1

- **过滤空通知事件（QQ 戳一戳别人等系统通知）**：框架把所有 notice（poke 别人/运气王/头衔/荣誉/进退群/管理员等）以"message_id=None、零内容"的消息事件广播给插件，此前会被误判为 poke 等骚扰信号（计数/通知误报）并参与评分
- 修复后：`is_notice` 且消息链完全为空 → 丢弃，不进骚扰计数/通知；有内容的保留（poke bot 的 `[Poke …]` 文本仍正常触发 poke 信号，`[System: …]` 系统提示与真实消息不受影响）

### v1.1.0

- **修复私聊消息被误判为 at 骚扰（严重）**：框架 qq.py 私聊消息构造时 `is_mentioned=True` 写死（私聊=天然提及，无 @ 概念），而 `_detect_kind` 未区分群私——私聊每条消息都被统计成 at，60s 3 条即触发"User X at you"系统提示，bot 可能据此回复拉黑 tag。现 `_detect_kind` 对私聊只保留 poke 检测（at/关键词/引用对私聊无意义），私聊不再误判
- **私聊额外信号独立开关/参数（默认关）**：`dm_detect_user_msgs` / `dm_detect_session_msgs` + `dm_user_msgs_*` / `dm_session_msgs_*` 参数（section_detect / section_thresholds）；群聊 signal 统计不受影响；bot_speech 仅群聊
- **私聊 bot 可主动拉黑**：额外信号通知带 `<ignore>user:{uid}|type:{kind}|duration:N</ignore>`（定向屏蔽该信号）与全拉黑选项；`<ignore>` tag 支持内嵌用户 ID + `type:` 解析
- **验证**：私聊 3 条消息不再被判 at；私聊开关默认关、开启后达阈值触发；拉黑链（is_blocked）私聊用户生效（消息被 discard）；回归 6/6+e2e 通过

### v1.0.5

- **代码精简**：移除全量 chat_enhance.py 拷贝（890 行），改为独立轻量模块 harass_detect.py（259 行）——只保留本插件实际使用的 HarassDetector + 安全转换辅助，维护更容易、体积减半
- **修复 allow_bot_duration=False 语义**：bot 不允许自设屏蔽时长时强制用默认时长（之前仍采用建议值）

### v1.0.4

- 同步 chat_enhance.py：私聊独立 PresenceThrottle、score_gate 路由修复

### v1.0.1

- 拉黑语义：屏蔽=该用户/会话所有消息不再进入（含戳一戳/at/关键词/引用/刷屏）；type:poke 单独屏蔽只挡戳一戳
- 累计评分：用户消息 +1、bot 回复 -5，攒到阈值补触发一次后清零（必补）

**首个独立版本**

- 从 s/z 新版本拆出完整骚扰屏蔽能力
- 6 类信号检测（戳/at/关键词/引用/bot 发言/单用户消息/会话消息），各自独立开关
- XML 决策（`<ignore>user:X|type:Y|duration:N</ignore>` / `<ignore>none</ignore>`）
- `manage_ignore` 工具（block/unblock/list）
- 屏蔽参数：默认 180s、固定时长、最大时长钳制、到期通知、持久化
- 与 s/z 新版本互斥（聊天插件内置同能力并接管）

</details>

## 🙏 致谢

本插件的存在感节流（回少提高/回多降低）、休眠时段（起夜概率 + 维持期）等机制，在设计上参考并致敬了 **NoriEngine Chat**（[skyzhishui/kira-ai-plugin-noriengine-chat](https://github.com/skyzhishui/kira-ai-plugin-noriengine-chat)）的评分引擎思路——它率先用"存在感抑制 + 时段调度"让 KiraAI 在群聊中也有了心跳包的感受，监听全局消息成为可能，融合版在此基础上把语义判断交还给 LLM，规则只做节流与状态管理。感谢 skyzhishui 的先行探索。
