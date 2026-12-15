# 给任意 Agent 接入状态灯

目标：让你的 Agent（或它的插件、钩子、脚本）在关键生命周期节点调用一次状态灯，
**不需要懂设备连接**。所有状态都发给本机的 `notifierd`，由它统一驱动状态灯。

---

## 30 秒接入

先确认守护进程在跑：

```powershell
python daemon\notifierd.py status
```

没有输出/报错就先启动。它是独立进程，推荐一次装成登录自启：

```powershell
python daemon\notifierd.py install     # 写登录自启 + 现在启动
# 或只本次运行：
python daemon\notifierd.py start
```

然后：

```powershell
python tools\notify.py busy  --source my-agent --agent my-agent
python tools\notify.py done  --source my-agent --agent my-agent
python tools\notify.py error --source my-agent --agent my-agent
python tools\notify.py idle  --source my-agent --agent my-agent

# 常见 Agent 已经内置颜色（claude/codex/gemini/copilot/cursor/dsh/...）
# 需要自定义时（按 agent 持久化，重启还在）：
python tools\notify.py theme --agent my-agent --color "#00FF88"

# 整套换配色组合：brand / neon / pastel / contrast
python tools\notify.py presets
python tools\notify.py theme --preset neon
```

你的 Agent 会占用一个槽位（槽位数由设备上报，最多 8 个），`busy/ask/auth` 都用
这个主题色，靠动画区分；**`done` 始终绿色、`error` 始终红色**。就这么多。

> `done` / `error` 默认 15 秒后该像素回到暗呼吸；`busy` 会一直保持，直到你发下一条
> 状态或断开连接。

---

## 生命周期该发什么

| Agent 事件 | 发什么 | 说明 |
|---|---|---|
| 回合开始、开始思考、开始调工具 | `busy` | 保持连接更稳；一次性命令要带 `persist` |
| 等待用户批准工具调用 | `auth` | 该像素急闪；批准/拒绝后改回 `busy` 或 `idle` |
| 用 `ask_user_question` 提问 | `ask` | 用户回答后改回 `busy` 或 `idle` |
| 回合正常结束 | `done` | **绿色**；15 秒后该像素自动回 idle |
| 回合异常结束 | `error` | **红色**；15 秒后回 idle |
| 空闲、退出 | `idle`，或直接断开连接 | 断开连接最干净：释放槽位 |
| 用户要求关灯 | `off` | 全局锁存，所有像素熄灭，下一条状态或 `--ttl-ms` 解除 |

原则：

1. **长驻插件保持一条 TCP 连接**，进程退出 socket 关闭，状态和槽位自动释放；
2. **一次性命令必须 `persist:true`**（CLI 默认已带），否则进程退出即消失；
3. 拿不准时加 `--ttl-ms` 兜底，避免 Agent 崩溃后灯卡住；
4. 每个 Agent 一个槽位，互不覆盖；超出设备槽位数的来源仍会出现在
   `status.sources` 里，但没有槽位显示（`slot: null`）。
5. 长连接可以先发 `{"op":"release","source":"…"}` 释放槽位而不断开连接；下一条
   `state` 会重新占位。单纯发 `idle` 不会释放槽位。

---

## 方式一：命令行（任何语言/任何钩子）

```powershell
python tools\notify.py busy  --source cursor --agent cursor --detail "editing main.py"
python tools\notify.py auth  --source cursor --agent cursor --count 1
python tools\notify.py ask   --source cursor --agent cursor --count 2
python tools\notify.py done  --source cursor --agent cursor
python tools\notify.py error --source cursor --agent cursor --hold-ms 30000
python tools\notify.py idle  --source cursor --agent cursor
python tools\notify.py off
python tools\notify.py status
python tools\notify.py watch        # 订阅事件，调试用
python tools\notify.py presets      # 四套预置配色组合
python tools\notify.py theme --preset neon
python tools\notify.py theme --agent cursor --color "#FF00AA"
```

常用参数：

```
--source NAME     连接/生产者名（默认 cli）
--agent NAME      逻辑 Agent 名（主题色的键），默认等于 --source
--color #RRGGBB   theme 命令的颜色
--preset NAME     theme 命令：切换整套配色组合（brand/neon/pastel/contrast/none）
--clear           theme 命令：清掉所有显式覆盖
--reset           theme 命令：删除某个 Agent 已保存的颜色
--count N         auth/ask 的待处理数量
--hold-ms N       done/error 保持时长
--ttl-ms N        自动过期，防卡死
--udp             UDP 发完即走（默认 60 s 过期）
--start-daemon    守护进程没跑时自动拉起
--best-effort     守护进程不可用时也返回 0（适合钩子）
--port N          非默认端口
```

钩子里建议加 `--best-effort`，这样灯坏了不会让你的 Agent 失败：

```powershell
python tools\notify.py busy --source my-agent --best-effort | Out-Null
```

---

## 方式二：Python SDK（推荐给 Python 插件）

```python
import sys
sys.path.insert(0, r"C:\path\to\agent-notifier\sdk\python")

from agent_notifier import Notifier

def run_turn():
    ...

with Notifier("my-agent", agent="my-agent") as light:   # 一条持久连接 + 逻辑 Agent 名
    light.theme("#00FF88")            # 可选：设置/更新身份色（持久化）
    light.busy()
    try:
        run_turn()
    except Exception as exc:
        light.error(detail=str(exc)[:120])
        raise
    else:
        light.done()
# 离开 with 时连接关闭，该槽位自动释放
```

其它 API：

```python
light.state("auth", count=1)       # 任意模式
light.idle()
light.status()                     # 守护进程状态（含 slots/themes/preset）
light.brightness(64)
light.color(255, 0, 0)
light.theme("#00FF88", agent="cursor")   # 给别的 Agent 设色
light.reset_theme(agent="cursor")
light.preset("neon")               # 切换整套配色组合
light.preset(None)                 # 不加参数 = 查看所有组合
light.clear_themes()               # 清掉所有显式覆盖

for event in light.subscribe():    # 订阅状态/BLE 事件
    print(event)
```

一次性进程（比如 CI 脚本）用 `persist=True`：

```python
Notifier("build", agent="build").state("busy", persist=True, ttl_ms=600_000)
```

`Notifier(..., auto_spawn=True)` 会在守护进程没跑时尝试拉起一个。

---

## 方式三：裸 TCP（Node / TypeScript）

```js
import net from 'node:net'

const source = 'my-agent'
const agent = 'my-agent'       // 主题色的键；同一 Agent 重连换 source 也认这个
const socket = net.connect({ host: '127.0.0.1', port: 7521 })

function send(state, extra = {}) {
  socket.write(JSON.stringify({ op: 'state', state, source, agent, ...extra }) + '\n')
}

socket.on('connect', () => {
  socket.write(JSON.stringify({ op: 'theme', agent, color: '#00FF88' }) + '\n')
  send('busy')
  // ... turn runs ...
  send('done', { hold_ms: 15000 })
})

socket.on('close', () => {
  // Reconnect with backoff if the daemon restarts.
})
```

一次性发送（发完就退出）必须 `persist`：

```js
const s = net.connect(7521, '127.0.0.1', () => {
  s.end(JSON.stringify({ state: 'done', source: 'hook', agent: 'hook', persist: true }) + '\n')
})
```

端口可以从 `%DSH_HOME%\agent-notifier\daemon.json` 的 `tcp_port` 读取；读不到用
7521。

---

## 方式四：裸 TCP（PowerShell）

```powershell
function Set-AgentLight {
    param(
        [Parameter(Mandatory)][ValidateSet('idle','busy','done','ask','auth','error','off')]
        [string]$State,
        [string]$Source = 'pwsh',
        [string]$Agent = 'pwsh',
        [int]$Count = 0,
        [int]$Port = 7521
    )
    $payload = @{ op='state'; state=$State; source=$Source; agent=$Agent; count=$Count; persist=$true } |
        ConvertTo-Json -Compress
    $client = [System.Net.Sockets.TcpClient]::new('127.0.0.1', $Port)
    try {
        $stream = $client.GetStream()
        $writer = [System.IO.StreamWriter]::new($stream, [System.Text.UTF8Encoding]::new($false))
        $writer.AutoFlush = $true
        $writer.WriteLine($payload)
    } finally {
        $client.Close()
    }
}

Set-AgentLight busy
# ... run your work ...
Set-AgentLight done
```

---

## 方式五：HTTP（curl / 任何 HTTP 客户端）

```powershell
curl.exe -s -X POST http://127.0.0.1:7522/state `
  -d "{\"state\":\"busy\",\"source\":\"curl\",\"agent\":\"curl\",\"ttl_ms\":600000}"
curl.exe -s -X POST http://127.0.0.1:7522/state `
  -d "{\"op\":\"theme\",\"agent\":\"curl\",\"color\":\"#00FF88\"}"
curl.exe -s http://127.0.0.1:7522/status
```

`POST /state`、`POST /notify` 都可以；body 是 §3.1 的 state 消息或裸模式名。
带 `Content-Type: application/json` 更规范。HTTP 没有“连接生命周期”，所以状态默认
一直保留，建议带 `ttl_ms`。

---

## 给 DSH 写插件

仓库里的 `plugin/index.js` 就是参考实现：

1. 监听 `session/event`（`turn/start`、`turn/end`）和 `agent/status`；
2. 监听 `approval/request`、`user-questions/request` 两个 waterfall，只观察不回答；
3. 把多会话折叠成一个状态（`auth > ask > busy > error > done > idle`），活跃时占
   一个槽位；空闲满 `idleReleaseMs`（缺省 120000 ms）后发 `release` 释放槽位；
4. 用一条 TCP 连接发给 `notifierd`，每 2 秒重算一次 `done/error` 是否过期；
5. 空闲释放后连接保持，下一轮 `busy`/`ask`/`auth` 会立即重新占位；插件卸载时
   发 `idle` 并关闭连接，槽位释放。

插件配置里可以写 `agent`（逻辑名，默认 `dsh`）和 `color`（主题色，例如
`"#00BEDC"`），插件会在连接时把颜色同步给守护进程。`color` 留空时使用内置
`brand` 组合里 DSH 的青色，不需要额外配置。`idleReleaseMs` 控制空闲多久后释放
槽位，缺省 `120000`（2 分钟），设为 `0` 可关闭自动释放。

推荐先 `python daemon\notifierd.py install` 让守护进程独立常驻，再启用插件；
插件只作为 IPC 生产者，卸载插件不会停掉守护进程，也不会影响其它 Agent 的槽位。
插件在连不上守护进程时仍会兜底拉起一个分离的实例（`spawnDaemon: false` 可关）。

关键点：**不要自己连蓝牙**。DSH 里 BLE 只允许一个中心设备，让 `notifierd` 独占。

---

## 接 Claude Code

`examples/claude_code_hook.py` 已经把 Claude Code 的钩子事件映射好了：它从钩子
stdin 里读 `session_id`，每个会话各占一格（source 形如 `claude-code:1a2b3c4d`），
共用逻辑 Agent `claude` 的一个主题色；每个状态都带 TTL，会话崩了格子会自己放掉，
空闲太久也会释放、下一回合再补占。

在 `~/.claude/settings.json` 的 `hooks` 里按事件调它（都加 `"async": true`，
事件对应表见脚本头部注释）：

```powershell
python examples\claude_code_hook.py busy   # UserPromptSubmit / PostToolUse / PermissionDenied
python examples\claude_code_hook.py done   # Stop
```

主题色默认留空，直接使用内置 `brand` 组合里的 Claude 陶土橙（`#D97757`）；
要强制某个颜色，改脚本里的 `COLOR` 常量，一处生效。

---

## 多 Agent 与 `source` / `agent`

- `source` 是**连接/生产者 id**：同一个 `source` 再次出现会接管旧值。
- `agent` 是**逻辑 Agent 名**，也是主题色的键；同一 Agent 重连、换进程，颜色不变。
  缺省等于 `source`。
- 每个来源按到达顺序占用 0–3 号槽位；断开或 TTL 到期后释放，后来者补位。
- 超出设备槽位数的来源仍会被记录，但没有槽位显示（`status.sources[].slot == null`）。

建议命名：

```
source: dsh:<主机名>:<pid>       agent: dsh
source: cursor-1                 agent: cursor
source: claude-code              agent: claude
source: build-42                 agent: build
```

`notify.py status` 里：

- `slots`：当前槽位各自显示的来源、状态、颜色；
- `sources`：所有来源（含没有槽位的）及其 `slot`、状态和年龄；
- `themes`：已保存的 `agent -> #RRGGBB`。

某个 Agent 卡住不更新时，可以 `notify.py idle --agent <它>` 或等 `ttl_ms`；要清掉
它的身份色用 `notify.py theme --agent <它> --reset`。

---

## 调试你的接入

```powershell
# 当前槽位 + 每个来源 + 已保存主题色
python tools\notify.py status

# 只看槽位（用 jq 时）
python tools\notify.py status | ConvertFrom-Json | Select-Object -ExpandProperty slots

# 实时事件流（另开一个窗口）
python tools\notify.py watch

# 守护进程日志 / 状态镜像 / 主题色
Get-Content "$env:USERPROFILE\.dsh\agent-notifier\notifierd.log" -Tail 30
Get-Content "$env:USERPROFILE\.dsh\agent-notifier\state.json"
Get-Content "$env:USERPROFILE\.dsh\agent-notifier\themes.json"

# 完全不接硬件验证 IPC/槽位/主题色
python daemon\notifierd.py start --dry-run --port 0 --runtime-dir .\runtime-test --no-log-file
python tools\notify.py busy --source a --agent claude --runtime-dir .\runtime-test
python tools\notify.py theme --preset neon --runtime-dir .\runtime-test
python tools\notify.py status --runtime-dir .\runtime-test
python daemon\notifierd.py stop --runtime-dir .\runtime-test
```

如果 `status` 显示 `ble.connected=false`，问题在守护进程到设备那一段，不在你的
插件：看 `ble.error`，见 README 排障表。
