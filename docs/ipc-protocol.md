# Agent Notifier — 本地 IPC 协议（notifierd）

本文档描述 **任意 Agent / 插件** 与 **`notifierd`** 之间的本机通信协议。`notifierd`
是管理设备链路并渲染状态的进程；任何程序只要按本协议发一行 JSON，就能驱动状态灯。
槽位数由设备上报的 `hello.slots` 决定（最多 8）。多槽位时每个槽位对应一个 Agent；
单槽位设备（ESP32-C3 单灯版）把唯一槽位当作全部 Agent 的汇总灯。每个 Agent 可以
设置自己的**主题色**。

- 协议版本：`ipc: 1`（`daemon.json` / `status` 回复里的 `ipc` 字段）
- 实现版本：`agent-notifier 4.2.0`
- 适用范围：本机任意语言、任意 Agent、任意脚本
- 参考实现：`sdk/python/agent_notifier.py`、`plugin/index.js`、`examples/`
- 守护进程自身的后台运行/登录自启见
  [daemon-service.md](daemon-service.md)；配色组合见 [themes.md](themes.md)

> 与 2.x 的关系：2.x 的插件直接拉起 `bridge/notifier_bridge.py`，由它独占 BLE。
> 3.0 把 BLE 交给常驻的 `notifierd`，插件变成普通 IPC 生产者。2.x 的
> `--stdio` 接口仍由 `bridge/notifier_bridge.py` 兼容转发（见 §8）。

---

## 1. 角色

```
   任意 Agent 插件 / 脚本 / 钩子
             │  本机 IPC（TCP / UDP / HTTP / stdin）
             ▼
        notifierd  ── 槽位 0..N-1 ── 设备命令 ──▶  状态灯
```

- 生产者**不接触设备链路**：不扫描、不连接、不需要 bleak。
- 每个生产者（更准确地说，每个逻辑 `agent`）占用一个槽位；槽位数和布局由
  设备上报的能力决定。
- 生产者可以随时来去；连接关闭（或 TTL 到期）时它贡献的状态会自动消失，槽位
  随即空出。
- 最多同时显示**设备槽位数**个来源（当前上限 8）；超出槽位的来源仍会参与全局
  `state` 聚合，但没有槽位显示（`status.sources[].slot` 为 `null`）。
- 每个槽位的颜色由该 Agent 的**主题色**决定，状态只改变动画；**`error` 例外，
  永远用红色**。

---

## 2. 端点与发现

`notifierd` 默认只监听回环地址 `127.0.0.1`。

| 传输 | 默认地址 | 分帧 | 适合 |
|---|---|---|---|
| TCP | `127.0.0.1:7521` | 一行一个 JSON，`\n` 结尾 | 长期连接（插件、SDK） |
| UDP | `127.0.0.1:7521` | 一个数据报一条消息 | 一次性、可丢的状态心跳 |
| HTTP | `127.0.0.1:7522` | `POST /state` | curl、浏览器、任何 HTTP 客户端 |
| stdin | 仅 `--stdio` 时 | 一行一个 JSON | 管道、2.x 兼容 |
| 文件 | 仅 `--watch PATH` 时 | 整个文件一个 JSON | 轮询式老集成 |

端口都可以改：`--port`、`--udp-port`、`--http-port`；`--no-udp` / `--no-http` 可关闭。
`--port 0` 让系统分配临时端口（测试用）。

> `start` / `stop` / `restart` / `install` 是 **命令行** 生命周期命令，不是 IPC 操作；
> 后台运行、登录自启和日志见 [daemon-service.md](daemon-service.md)。

### 2.1 发现文件

启动成功后，守护进程写：

```
$DSH_HOME/agent-notifier/daemon.json        # DSH_HOME 缺省为 ~/.dsh
```

```json
{
  "service": "agent-notifier",
  "version": "4.2.0",
  "ipc": 1,
  "pid": 4242,
  "host": "127.0.0.1",
  "tcp_port": 7521,
  "udp_port": 7521,
  "http_port": 7522,
  "device": "AgentNotifier",
  "leds": 4,
  "ble": true,
  "dry_run": false,
  "preset": "brand",
  "autostart": true,
  "started_at": "2026-12-09T08:00:00+00:00",
  "runtime_dir": "C:\\Users\\you\\.dsh\\agent-notifier",
  "state_file": "C:\\Users\\you\\.dsh\\agent-notifier\\state.json",
  "themes_file": "C:\\Users\\you\\.dsh\\agent-notifier\\themes.json"
}
```

`preset` 是当前配色组合（§4.5）；`autostart` 表示当前用户的登录自启项是否存在
（由 `notifierd.py install/uninstall` 管理，见 [daemon-service.md](daemon-service.md)）。

客户端应：先读发现文件 → 取 `tcp_port`；读不到再用默认 7521。守护进程正常退出
时会删除该文件；崩溃留下的旧文件不影响连接（连不上就回退默认端口）。

### 2.2 环境变量

| 变量 | 作用 |
|---|---|
| `DSH_HOME` | 状态/发现/日志目录的根（`$DSH_HOME/agent-notifier`） |
| `AGENT_NOTIFIER_HOME` | 同 `DSH_HOME` 的备用名 |
| `AGENT_NOTIFIER_RUNTIME_DIR` | 直接指定运行目录 |
| `AGENT_NOTIFIER_PORT` | 覆盖 TCP 端口（客户端与守护进程都认） |
| `AGENT_NOTIFIER_SOURCE` | CLI 的默认来源名 |
| `AGENT_NOTIFIER_PYTHON` | `spawn_daemon()` 使用的 Python |
| `AGENT_NOTIFIER_STARTUP_DIR` | 登录自启目录（`--startup-dir` 优先），用于自定义安装位置 |

### 2.3 单实例

TCP 端口就是互斥锁：第二个 `notifierd` 绑定失败 → 探测到端口上是同类守护进程 →
打印 `already running (pid …)` 并以 **0** 退出。因此插件/脚本可以放心地“先探测、
再拉起”，不会出现两个进程抢 BLE。

---

## 3. 消息格式

一行 = 一个**扁平 JSON 对象**（不允许跨行）。UTF-8，`\n` 结尾。

为方便 shell，也接受**裸模式名**：一行只有 `busy` / `auth` 等，等价于
`{"state":"busy"}`。HTTP 的 body 同样可以是裸模式名。

### 3.1 `state` — 主消息

```json
{"op":"state","state":"busy","source":"cursor:1234","agent":"cursor","count":0,"hold_ms":0}
```

| 字段 | 必填 | 类型 | 说明 |
|---|---|---|---|
| `op` | 否 | string | `"state"`；也可省略，直接用 `state`/`mode` 字段 |
| `state` | ✅ | string | `idle` `busy` `done` `ask` `auth` `error` `off` |
| `mode` | — | string | `state` 的别名（2.x 写法） |
| `source` | 否 | string | 连接/生产者 id，最长 80 字节；同一 id 重复出现会接管旧值 |
| `agent` | 否 | string | 逻辑 Agent 名（**主题色的键**）；缺省等于 `source`。同一 Agent 的多个连接共享颜色 |
| `count` | 否 | int | 待处理事项数，仅 `auth`/`ask` 有意义；负数按 0 |
| `hold_ms` | 否 | int | `done`/`error` 保持时长；缺省用 `--default-hold-ms`（15000） |
| `ttl_ms` | 否 | int | 该来源多久没消息就自动移除；0/缺省 = 不自动过期 |
| `detail` | 否 | string | 自由文本，仅日志/`status`，固件不用 |
| `persist` | 否 | bool | **一次性进程必填**：状态与本次连接解绑（见 §4.2） |
| `ack` | 否 | bool | 要求回执；一般不用 |

每个来源先分配一个空闲槽位（`0..N-1`，`N` 为设备槽位数）；槽位到灯效区域的
映射由设备布局决定。`state` 的语义（槽位颜色 = 该 Agent 的主题色，动画区分状态）：

| 值 | 动画 | 何时发 |
|---|---|---|
| `auth` | 主题色急闪三下 | 工具等待用户点“允许” |
| `ask` | 主题色双闪 | `ask_user_question` 等待回答 |
| `busy` | 主题色脉冲 | 回合在跑（思考、调工具都算） |
| `error` | **红色**双闪（忽略主题色） | 回合失败；`hold_ms` 后自动回 idle |
| `done` | **绿色**渐强渐弱后暗色保持 | 回合正常结束；`hold_ms` 后自动回 idle |
| `idle` | 主题色暗呼吸 | 空闲 |
| `off` | 熄灭 | 手动关灯（全局锁存，见 §4.4） |

> `done` 固定绿色、`error` 固定红色，都不使用主题色；成功/失败在任何槽位上都一眼
> 可见，主题色只负责“是哪个 Agent”。

### 3.2 其它操作

| `op` | 字段 | 回复 | 说明 |
|---|---|---|---|
| `register` | `source`, `agent`, `client` | 仅当 `ack:true` | 声明连接的名字；状态消息也可自带 |
| `theme` | `agent`, `color`（或 `reset`/`clear`） | `{"ok":true,"agent":…,"color":"#RRGGBB"}` | **设置/取消某个 Agent 的主题色**（§4.5） |
| `preset` | `name`（或 `list:true`） | `{"ok":true,"current":…,"presets":[…]}` | **查看/切换整套配色组合**（§4.5） |
| `slotmap` | `map`，或 `agent`+`slot`，或 `clear:true` | `{"ok":true,"slot_map":…,"conflicts":[…]}` | **固定 agent → 槽位**，立即生效并写入 `slots.json` |
| `ping` | — | `{"pong":true,"t":…,"state":"…"}` | 刷新连接上所有来源的 TTL |
| `status` | — | 完整状态（§3.3） | 调试/探活 |
| `subscribe` | — | `{"ok":true,"event":"subscribed",…}` | 之后持续推送 `{"event":"state"}` / `{"event":"ble"}` |
| `brightness` | `level` 0–255 | `{"ok":true,"queued":…}` | 直接转发给板子 |
| `color` | `r`,`g`,`b` | 同上 | 点灯测试（固件只亮约 25 ms，所有像素） |
| `board` | `command` | 同上 | 透传 `status`/`ping` 给板子 |
| `release` | `source` | 仅 `ack:true` 时回复 | 只移除该来源并释放槽位，**不关闭连接**；之后可再发 `state` 重新占位 |
| `shutdown` | — | `{"ok":true,"shutdown":true}` | 停掉守护进程（等价 `notifierd.py stop`） |
| `bye` | — | `{"ok":true}` | 关闭本条连接 |

`theme` 的 `color` 接受 `"#RRGGBB"`、`"RRGGBB"`、十进制 `0xRRGGBB` 整数，或
`[r,g,b]`。主题色按 `agent` 持久化到 `themes.json`，重启守护进程后仍然有效；
`{"op":"theme","agent":"cursor","reset":true}` 删除该 Agent 已保存的颜色，
`{"op":"theme","clear":true}` 一次清掉所有显式覆盖。两者都会回落到当前 preset
（见 §4.5），而不是固定回落到槽位默认色。

`preset` 的 `name` 接受 `brand`/`neon`/`pastel`/`contrast`，以及 `none`/`off`
表示关闭 preset；`default` 等同 `brand`。省略 `name` 或带 `"list":true` 时只
列出现有组合、当前选择和每个已知 Agent 的颜色。未知名字返回
`{"ok":false,"error":"unknown preset …"}`。

`slotmap` 支持四种写法：

```json
{"op":"slotmap","map":{"dsh":0,"claude":1}}   // 整体替换
{"op":"slotmap","agent":"claude","slot":1}     // 固定一个
{"op":"slotmap","agent":"claude","slot":null}  // 取消一个
{"op":"slotmap","clear":true}                  // 全部自动
```

槽号从 0 开始，最多 `MAX_SLOTS`（8）。映射按 `agent` 匹配，其次按 `source`
精确匹配；未映射的来源按到达顺序填剩余槽位。两个 agent 抢同一槽时先到者占用，
另一个回退到空槽，并出现在 `status.slot_conflicts`。守护进程把映射持久化到
`slots.json`，重启后继续生效。

回复都是一行 JSON，只有需要回执的操作才会产生回复（`status`/`ping`/`subscribe`
总是回复）。`state` 默认**不回复**，带 `"ack":true` 才回
`{"ok":true,"state":"busy","source":"…"}`。`release` 带 `"ack":true` 时回
`{"ok":true,"released":true,"source":"…"}`（来源本来就不存在时 `released:false`）；
有 owner 的来源只能由所属连接释放，其他连接会收到
`{"ok":false,"error":"source belongs to another connection"}`。

`brightness`/`color`/`board` 在 BLE 未连接时回
`{"ok":false,"error":"board not connected"}`。

### 3.3 `status` 回复

```json
{
  "service": "agent-notifier",
  "version": "4.2.0",
  "ipc": 1,
  "pid": 4242,
  "uptime_ms": 123456,
  "state": {"state": "auth", "count": 1, "hold_ms": 0, "detail": "1 pending (dsh:pc:1234)"},
  "leds": 4,
  "slots": [
    {"slot": 0, "number": 1, "source": "dsh:pc:1234", "agent": "dsh", "color": "#00BEDC",
     "state": "auth", "hold_left_ms": 0, "count": 1},
    {"slot": 1, "number": 2, "source": "cursor-1", "agent": "cursor", "color": "#FF00AA",
     "state": "busy", "hold_left_ms": 0, "count": 0},
    {"slot": 2, "number": 3, "source": null, "agent": null, "color": "#FF8C00",
     "state": "off", "hold_left_ms": 0, "count": 0},
    {"slot": 3, "number": 4, "source": null, "agent": null, "color": "#3C78FF",
     "state": "off", "hold_left_ms": 0, "count": 0}
  ],
  "themes": {"cursor": "#FF00AA"},
  "theme": {
    "preset": "brand",
    "presets": ["brand", "neon", "pastel", "contrast"],
    "preset_title": "Brand-inspired agent colours",
    "overrides": {"cursor": "#FF00AA"}
  },
  "preset": "brand",
  "presets": ["brand", "neon", "pastel", "contrast"],
  "slot_map": {"dsh": 0, "claude": 1},
  "slot_conflicts": [],
  "slots_file": "C:\\Users\\you\\.dsh\\agent-notifier\\slots.json",
  "autostart": true,
  "sources": [
    {"source": "dsh:pc:1234", "agent": "dsh", "slot": 0, "state": "auth",
     "count": 1, "age_ms": 1200, "since_ms": 1200, "hold_left_ms": 0,
     "preferred_slot": 0,
     "ttl_ms": 0, "owned": true}
  ],
  "off": false,
  "clients": 1,
  "ipc_endpoints": {"tcp": 7521, "udp": 7521, "http": 7522, "host": "127.0.0.1"},
  "ble": {
    "enabled": true, "dry_run": false, "connected": true,
    "device": "AgentNotifier", "name": "AgentNotifier",
    "address": "14:C1:9F:28:90:36", "mtu": 247,
    "fw": "agent-notifier/4.1.0", "board": "matrix8x8",
    "family": "matrix", "profile": "matrix-4slot", "slots": 4,
    "slots_mismatch": false, "expected_slots": 4,
    "board_gpio": 14, "leds": 4, "pixels": 64,
    "error": "",
    "desired": {"cmd": "frame", "a": [1, 1, 0, 0], "m": [5, 2, 0, 0],
                "c": [48860, 16711850, 16747520, 3963135],
                "h": [0, 0, 0, 0], "n": [1, 0, 0, 0]},
    "last_sent": {"cmd": "frame", "...": "same shape"},
    "last_sent_age_ms": 3000000,
    "last_rx_age_ms": 42,
    "last_ack": {"ack": "frame", "ok": true, "seq": 4, "t": 12345},
    "board_status": {"mode": 5, "count": 1, "hold_ms": 0, "brightness": 255,
                     "gpio": 14, "boot": 2670235700, "uptime_ms": 23456,
                     "leds": 4, "pixels": 64, "slots": 4,
                     "a": [1, 1, 0, 0], "pos": [[2, 2], [5, 5], [-1, -1], [-1, -1]],
                     "m": [5, 2, 0, 0], "c": [48860, 16711850, 16747520, 3963135],
                     "h": [0, 0, 0, 0], "n": [1, 0, 0, 0]},
    "last_pong": null
  },
  "dry_run": false,
  "state_file": "C:\\Users\\you\\.dsh\\agent-notifier\\state.json",
  "last_change_age_ms": 1200
}
```

> 示例只列出前 2 个有来源的槽位；`slots` 行数 = 当前槽位数（默认跟随设备
> `hello.slots`，最多 8），空槽也在里面。`ble.profile` 等字段由设备固件上报，
> 不同设备可以有不同的值和布局。
>
> `slot_map` 是 agent → 槽位的当前映射；`sources[].preferred_slot` 是该来源
> 希望去的槽位（没有映射为 `null`），`slot` 是实际槽位；两者不同就是冲突。

- `slots` 行数 = 守护进程当前槽位数（默认由板子的 `hello.slots` 决定，`--leds N` 可钉住）；
  空槽是 `source: null`、`state: "off"`，
  和“全局 `off` 把所有槽位压黑”是两回事（后者 `slots[].source` 仍在）。
- **只有 1 个槽位时**，未固定槽位的来源按 `auth > ask > busy > error > done > idle`
  竞争这唯一槽位，同级按到达顺序；`done`/`error` 到期后按 `idle` 重新选择。
  用 `slot_map` 固定到槽 0 的活跃来源优先。其他来源仍在 `sources` 中，
  但在 `slots` 里没有位置（`slot: null`）。
- `themes` 是**显式覆盖**（`themes.json` 的 `themes` 字段），不包含 preset 自动给出的
  颜色；`theme.preset` 是当前组合，`theme.overrides` 与 `themes` 内容相同。
  某个 Agent 最终颜色看 `slots[].color`，解析顺序见 §4.5。
- `preset` / `presets` 是顶层短字段（`theme.preset` / `theme.presets` 是同一信息的
  详细版），方便只关心组合名的客户端。
- `autostart` 表示当前用户的登录自启项是否存在（由 `notifierd.py install/uninstall`
  管理；与本次进程是否由自启拉起无关）。
- `sources[].slot` 为 `null` 表示超出设备槽位数、没有槽位可用的来源（单灯版未轮到显示的来源也在此列）。
- `ble.family` / `ble.slots` / `ble.profile` 来自设备的 `hello`（具体字段由设备
  固件定义）；4.0 及更早固件没有
  `family`/`slots`，此时 `slots` 退回 `leds`、`profile` 为 `null`。
- `ble.slots_mismatch=true`：设备报的槽位数和守护进程当前驱动的数量不一样。连上时
  守护进程默认**自动按设备调整**（2 槽固件就只发 2 个元素）；显式 `--leds N` 则钉住 N，
  日志打 `keeping --leds N`。设备槽位超过上限 8 时打 `capped at 8`，`slots_mismatch`
  保持 `true` 以便看出只驱动了一部分。
- `ble.desired` / `last_ack` 是 `frame` 命令；数组长度 = 本守护进程的槽位数。

`ble.connected=false` 时看 `ble.error`：`board not in range`、`scan failed: …`、
`bleak is required: python -m pip install bleak` 等。

### 3.4 事件（`subscribe`）

`{"op":"subscribe"}` 先回一行 `{"ok":true,"event":"subscribed","state":{…}}`，之后只在
**客户端看得见的东西变了**时推送：

```json
{"event":"state","state":"auth","count":1,"modes":[5,2,0,0],
 "slots":[{"slot":0,"number":1,"source":"dsh:pc:1234","agent":"dsh","color":"#00BEDC",
           "state":"auth","hold_left_ms":0,"count":1}, …],
 "sources":[{"source":"dsh:pc:1234","agent":"dsh","slot":0,"state":"auth","count":1,
             "age_ms":1200,"since_ms":1200,"hold_left_ms":0,"ttl_ms":0,"owned":true}, …]}
```

- `slots` / `sources` 与 `status` 里的同名数组逐字段一致，是发送时刻的快照。
- 去重看的是 **`frame` + 槽位分配 + 来源列表**，忽略 `hold_left_ms`/`age_ms`/`since_ms`
  这些自己会走的字段：
  - `done`/`error` 的倒计时**不会**每次都推（只有到期转 `idle` 那一下会）；
  - 超出槽位的新来源出现会推：`frame` 不变，但它进了 `sources`（`slot` 为 `null`）；
  - 槽位重排、主题色、`count`、全局 `off` 都会推。
- 链路事件单独推：`{"event":"ble","connected":true,"error":""}`。
- `python tools\notify.py watch` 就是把这个流按行打印。

---

## 4. 聚合语义

`notifierd` 为每个 `source` 保存一条记录、为每个槽位保存一个当前来源。**每个槽位
独立显示**：一个 Agent 等授权不会盖住另一个 Agent 的忙碌；只有全局 `off` 会统一
熄灭所有槽位。§4.1 的优先级只用于 `status.state` 这个兼容性摘要，以及手工发送
旧式 `state` 命令（作用于全部槽位）时。

### 4.1 全局摘要优先级

```
auth > ask > busy > error > done > idle
```

`status.state` 取所有来源里最需要注意的状态，方便只关心一个值的旧客户端。逐槽位
显示不使用这个优先级。

### 4.2 来源、连接与 TTL

| 发送方式 | 状态归属 | 连接关闭时 |
|---|---|---|
| TCP 连接，不带 `persist` | 绑定到该连接 | 自动移除 |
| TCP 连接，带 `"persist":true`（CLI、一次性进程） | 不绑定连接 | **保留** |
| HTTP / UDP（本来就没有连接） | 不绑定 | 保留（可设 `ttl_ms`；UDP 缺省 60 s） |
| `--stdio` | 绑定到 stdin | EOF 时移除 |
| `--watch` | 绑定到文件来源 | 超过 `--stale-after` 移除 |

- **长期运行**的插件/Agent 应保持一条 TCP 连接、不要 `persist`：进程退出/崩溃，
  socket 一关，它贡献的状态和槽位立刻释放，灯不会卡住。
- **一次性命令**（`python tools/notify.py busy --source build`）必须 `persist:true`
  或设置 `ttl_ms`，否则进程退出时状态也跟着消失。CLI 默认已带 `persist`。
- 一次性来源发 `idle`，或它的 `done`/`error` hold 到期后，记录会被移除；长连接来源
  则保留一行（连接关闭才移除）。因此 `sources` 不会随一次性命令无限增长。
- 长连接来源也可以发 `{"op":"release","source":"…"}` 主动放弃自己的槽位而不关闭
  连接；之后再发 `state` 会重新占位（`slot_map` 固定映射仍生效）。DSH 插件在空闲
  持续 `idleReleaseMs`（缺省 120000 ms）后会自动这么做；`idleReleaseMs: 0` 可关闭。
- UDP 默认 `ttl_ms=60000`（`--udp-ttl`），适合“发一下就忘”的心跳。
- 同一个 `source` 从新连接再次出现时，所有权会转移到新连接（老连接稍后断开也
  不会误删）。

### 4.3 `hold_ms`

- 只在**进入** `done`/`error` 的那一刻取一次，之后同一来源重复发同样的状态不会
  续期（插件每 2 秒会重发剩余 `hold_ms`，守护进程会忽略这个递减值）。
- `done`/`error`：固件与守护进程都会计时，到点回到该槽位的 `idle`（主题色暗呼吸）。
- 缺省 15000 ms，`--default-hold-ms` 可改。

### 4.4 `off`

`off` 是**全局锁存**：任何来源发 `off`，所有槽位全部熄灭，忽略其它来源的状态；
下一条非 `off` 的状态消息（任何来源）或 `hold_ms` 到期后解除。

```bash
python tools/notify.py off          # 关灯
python tools/notify.py busy -s me   # 恢复当前来源
```

### 4.5 槽位、主题色与配色组合

- 守护进程把来源按到达顺序分配到第一个空闲槽位，来源断开/TTL 到期后槽位释放，
  等待中的下一个来源会自动补位。
- **主题色按 `agent` 保存**（不是你每次的 `source`）：同一逻辑 Agent 重连、换进程，
  颜色不变。
- 4.2 起守护进程内置四套按 Agent 自动套色的组合（preset）：`brand`（默认）、
  `neon`、`pastel`、`contrast`。颜色解析顺序：

  ```
  显式覆盖（themes.json）
    > 当前 preset 给该 agent 的颜色
      > 当前 preset 的备用调色板[槽位]
        > DEFAULT_THEMES[槽位]（preset 被关闭时）
  ```

  因此常见 Agent（`claude`/`codex`/`gemini`/`copilot`/`cursor`/`dsh`/…）不用发
  `theme` 也有识别色；不认识的 `agent` 按槽位从组合调色板取色。组合列表、别名和
  每套颜色见 [themes.md](themes.md)。
- 接口：

```powershell
python tools\notify.py presets                     # 列出组合
python tools\notify.py theme --preset neon         # 切换整套（持久化）
python tools\notify.py theme --preset none         # 关闭 preset
python tools\notify.py theme --clear --preset brand
python tools\notify.py theme --agent cursor --color "#FF00AA"
python tools\notify.py theme --agent cursor --reset
```

  等价 IPC：

```json
{"op":"preset"}
{"op":"preset","name":"neon"}
{"op":"theme","clear":true}
{"op":"theme","agent":"cursor","color":"#FF00AA"}
{"op":"theme","agent":"cursor","reset":true}
```

- 颜色持久化在 `%DSH_HOME%\agent-notifier\themes.json`（可用 `--themes-file` 改，
  或 `--no-theme-store` 只放内存）。格式为 version 2：
  `{"version":2,"preset":"brand","themes":{"cursor":"#FF00AA"}}`；`themes` 只存显式
  覆盖，preset 本身在代码里。
- 显式覆盖优先于 preset：切换 preset 不会动你手设的颜色；要“整套彻底换”先
  `theme --clear`。
- `busy`/`idle`/`ask`/`auth` 用主题色，靠动画区分；`done` 固定绿色、`error` 固定红色。
- 守护进程启动参数 `--preset NAME` / `--no-preset` 可以钉住初始组合，并会立即写入
  `themes.json`。

### 4.6 `count` 与 `detail`

`auth`/`ask` 的 `count` 是各来源自己上报的值，各槽位显示不受影响；`status.state`
汇总时取该状态来源的 `count` 之和（每个来源至少算 1）。`detail` 由守护进程生成，
形如 `"2 pending (dsh:pc:1, cursor)"`，只用于日志和 `status`，固件会忽略。

---

## 5. 典型时序

### 5.1 一个回合

```
插件 ──▶ {"op":"state","state":"busy","source":"dsh:pc:1234","agent":"dsh"}
      ──▶ {"op":"state","state":"done","source":"dsh:pc:1234","agent":"dsh","hold_ms":15000}
      ◀── 15 s 后该槽位自动回到 idle（固件与守护进程都会计时）
      ──▶ 空闲持续 idleReleaseMs（插件缺省 120 s）后 {"op":"release","source":"dsh:pc:1234"}
      ◀── 槽位释放，连接保持；下一回合的 busy 重新占位
```

守护进程内部把当前槽位合成一条设备命令下发，设备协议见当前硬件的 BLE 文档。

### 5.2 等待授权

```
插件 ──▶ {"op":"state","state":"auth","source":"dsh:pc:1234","agent":"dsh","count":1}
用户点允许
插件 ──▶ {"op":"state","state":"busy","source":"dsh:pc:1234","agent":"dsh"}
```

### 5.3 两个 Agent 同时在线

```
cursor  ──▶ {"state":"auth","source":"cursor-1","agent":"cursor","count":1}
dsh     ──▶ {"state":"busy","source":"dsh:pc:1234","agent":"dsh"}
              → 槽位 0：cursor 主题色急闪；槽位 1：dsh 主题色脉冲（互不覆盖）
cursor  ──▶ {"state":"idle","source":"cursor-1","agent":"cursor"}
              → 槽位 0 暗呼吸；槽位 1 仍在脉冲
dsh 断开连接 → 槽位 1 熄灭，槽位 1 释放
```

### 5.4 一次性命令与主题色

```
python tools\notify.py busy --source build --ttl-ms 600000
# 守护进程收到 persist:true + ttl_ms，10 分钟后自动移除该来源、释放槽位

python tools\notify.py theme --agent build --color "#00FF88"
# 写入 themes.json；下一次该 agent 出现时像素用它
```

---

## 6. 错误与边界

| 情况 | 行为 |
|---|---|
| 空行 / 纯空白 | 忽略 |
| 非 JSON 且不是模式名 | 忽略 |
| JSON 但 `state` 未知 | `ack:true` 时回 `{"ok":false,"error":"unknown state …"}`，否则忽略 |
| 未知 `op` | `ack:true` 时回错误 |
| 单行 > 64 KiB | 该连接被关闭 |
| TCP 连接残留/半开 | 本地 socket 关闭即可；必要时 `--source-ttl` 兜底 |
| HTTP body > 16 KiB | `413` |
| 端口被非 notifierd 程序占用 | 守护进程报错退出（不会误连） |

守护进程不落盘运行状态（只写 `state.json` 镜像，以及 `themes.json` 里的主题色），
重启后从当前连接重新聚合。

---

## 7. 安全模型

- 只绑定 `127.0.0.1`；默认没有认证/加密。
- 任何本机进程都能改灯——这是开发机上的便利工具，不是多用户服务。
- 若要跨机器使用，请自己加 SSH 端口转发或反向代理，并注意这等于把“改灯”权限
  开放给对端。

---

## 8. 与 2.x / 固件的关系

- **BLE 报文扩展了**：3.1 的守护进程发 `{"cmd":"frame","m":[...],"c":[...],"h":[...],"n":[...]}`，
  见 `docs/ble-protocol.md` §5.1；旧固件只认 `state`，所以两边要一起升级。
  手工发送 `{"cmd":"state","state":"…"}` 仍被新固件接受（作用于全部像素）。
- **插件接口变了**：2.x 插件把状态行写到桥的 stdin；3.0 插件写 IPC。旧会话若仍
  拉起 `bridge/notifier_bridge.py --stdio`，该脚本现在只是转发到 IPC 的垫片。
- **配置兼容**：插件配置里的 `bridgePath`/`spawnBridge` 仍被接受（分别是
  `daemonPath`/`spawnDaemon` 的别名）；`port`（串口名）被忽略。
- `subscribe`、`status`、`persist`、`ttl_ms`、`agent`、`theme`、`slots` 是 3.x
  新增；2.x 的 `{"mode":"…","count":…,"hold_ms":…}` 行仍被接受（`mode` 别名）。
- 4.2 新增 `preset`（整套配色组合）、`theme.clear`、`status.theme/preset`，以及
  `notifierd.py start/stop/restart/install/uninstall` 生命周期命令；IPC 版本仍是 1，
  旧生产者无需改动。主题色文件升级为 v2，旧 v1 自动读取。
- 4.2 工作区新增 `slotmap`（agent → 槽位，持久化到 `slots.json`）、
  `status.slot_map` / `slot_conflicts` / `sources[].preferred_slot`；都是增量字段，
  旧客户端忽略即可。

---

## 9. 快速验证

```powershell
# 1) 守护进程在不在（后台运行 + 登录自启见 daemon-service.md）
python daemon\notifierd.py status
python daemon\notifierd.py start       # 没在跑时

# 2) 一次性上报
python tools\notify.py busy --source manual --agent claude
python tools\notify.py done --source manual --agent claude
python tools\notify.py status          # slots / themes / preset / 每个像素的状态

# 3) 主题色与配色组合（按 agent 保存）
python tools\notify.py presets
python tools\notify.py theme --preset neon
python tools\notify.py theme --agent manual --color "#00FF88"
python tools\notify.py theme --agent manual --reset

# 4) 不用 Python：PowerShell 原生 TCP
$c = [System.Net.Sockets.TcpClient]::new('127.0.0.1', 7521)
$w = [System.IO.StreamWriter]::new($c.GetStream()); $w.AutoFlush = $true
$w.WriteLine('{"state":"busy","source":"powershell","agent":"psh","persist":true}')
$c.Close()

# 5) curl
curl.exe -s -X POST http://127.0.0.1:7522/state -d "{\"state\":\"auth\",\"source\":\"curl\",\"agent\":\"curl\",\"count\":1}"
curl.exe -s http://127.0.0.1:7522/status

# 6) 订阅事件
python tools\notify.py watch
```

完整接入指南（各语言、各 Agent 的钩子写法）见
[agent-integration.md](agent-integration.md)。
