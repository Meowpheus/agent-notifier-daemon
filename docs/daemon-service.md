# 守护进程独立运行（notifierd 4.2+）

`notifierd` 是唯一持有状态灯设备链路的进程。4.2 起它不再需要终端窗口、
DSH 会话或插件来“拉起来”：它自己可以后台启动、登录自启、单独停止/重启，
插件/脚本/钩子只是往它的本地 IPC 发消息的普通客户端。

```
       终端 / DSH 插件 / 钩子 / SDK        （随时来去）
                    │  127.0.0.1:7521/7522
                    ▼
        notifierd  ← 独立进程，登录后常驻，独占 BLE
                    │  frame
                    ▼
              状态灯设备
```

---

## 1. 四种运行方式

| 命令 | 行为 |
|---|---|
| `python daemon\notifierd.py` | **前台**运行，Ctrl+C 停止；适合调试、看实时日志 |
| `python daemon\notifierd.py start` | **后台**运行（Windows 用 `pythonw.exe`，无控制台窗口；POSIX 新会话），命令立即返回 |
| `python daemon\notifierd.py install` | 写入**登录自启**项，并立即 `start` 一次 |
| `python daemon\notifierd.py install --no-start` | 只写登录自启项，不现在启动 |

生命周期命令：

```powershell
python daemon\notifierd.py start      # 后台启动（已在跑则打印 already running，退出码 0）
python daemon\notifierd.py status     # 打印 JSON 状态（等价 --status）
python daemon\notifierd.py stop       # 请求优雅退出，并等进程/端口真正消失
python daemon\notifierd.py restart    # stop + start，用于改完代码/换参数
python daemon\notifierd.py install    # 登录自启 + 现在启动
python daemon\notifierd.py uninstall  # 只删登录自启项，不停止当前进程
python daemon\notifierd.py help       # 参数 + 生命周期说明
```

图形界面：

```powershell
python tools\notifier_gui.py          # 状态、槽位、配色、启停、日志
```

Windows 上也可以双击根目录的 `NotifierGUI.bat`，用 `pythonw.exe` 启动、不弹
控制台；`--self-test` 等诊断参数会保留控制台输出。

GUI 只是客户端，关闭窗口不会停止守护进程；需要的话再用 `install` 把守护进程
装成登录自启。Windows 上最小化/关闭窗口会收进系统托盘，双击恢复，右键菜单
可启停守护进程或退出。

`start` / `install` 可以带任何普通守护进程参数，它们会被原样写进启动命令：

```powershell
python daemon\notifierd.py install --device AgentNotifier --preset neon --port 7521
python daemon\notifierd.py restart --dry-run       # 换到无蓝牙调试模式
python daemon\notifierd.py restart --slot-map "dsh=0,claude=1"
```

`--force` 用于 `stop` 超时后强杀（例如进程卡死）：

```powershell
python daemon\notifierd.py stop --force
```

---

## 2. 独立性保证了什么

- **不依赖终端**：`start` 用 `DETACHED_PROCESS`（Windows）或
  `start_new_session`（POSIX）拉起，父进程退出/关闭窗口都不会带走它。
- **不依赖 DSH 插件**：插件连不上守护进程时仍会兜底拉起一个（`spawnDaemon`），
  但那个子进程同样是分离的；正常情况下由 `install` 装好的实例先运行。
- **单实例**：TCP 端口就是互斥锁。第二个实例绑定失败、探测到同类守护进程后打印
  `already running` 并以 0 退出，不会两个进程抢 BLE。
- **登录自启**：`install` 写入当前用户的启动项，不需要管理员权限。
- **可诊断**：进程异常退出时，Python 的 traceback 会留在
  `<runtime-dir>\notifierd.out.log`；正常日志在 `notifierd.log`，两处都会轮转
  （512 KiB 后保留一个 `.1`）。
- **可停止**：`stop` 先写 `daemon.stopped` 标记、再发 IPC `shutdown`，然后只等
  **旧进程**退出（不再要求端口关闭）。这样即使插件在旧进程退出的瞬间又拉起了一个
  新实例，`restart` 也不会误报失败；如果发现端口上已经是另一个 pid，会打印
  `another instance ... is already running`。`start` / `install` 成功绑定端口后
  清除标记；进程崩溃不会写标记，插件仍可兜底拉起。

> `--idle-exit` 仍可用于临时/测试实例，但**不要**把它写进自启项：一个 5 分钟
> 没 IPC 就退出的“守护进程”在无人使用时会自己消失。插件的旧版本曾用
> `--idle-exit 300` 兜底拉起，4.2 已改为常驻。

---

## 3. 登录自启写到了哪里

| 平台 | 文件 | 说明 |
|---|---|---|
| Windows | `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\agent-notifier.vbs` | 一行 VBS 调 `pythonw.exe daemon\notifierd.py run …`，无黑框 |
| macOS | `~/Library/LaunchAgents/agent-notifier.plist` | `RunAtLoad`，`KeepAlive=false` |
| Linux | `${XDG_CONFIG_HOME:-~/.config}/autostart/agent-notifier.desktop` | XDG autostart，桌面登录时启动 |

用 `--startup-dir PATH` 可以写到别处（测试、便携安装或调试用）：

```powershell
python daemon\notifierd.py install --no-start --startup-dir .\startup-test
python daemon\notifierd.py uninstall --startup-dir .\startup-test
```

Windows 启动项里的命令行包含**写入那一刻**的参数（`--device`、`--preset`、
`--port`、`--runtime-dir` 等）。改了参数要重新 `install` 一次；只改代码则
`restart` 即可。

### 3.1 systemd 用户服务（Linux，可选）

桌面自启之外，无桌面的机器可以用 systemd 用户单元：

```ini
# ~/.config/systemd/user/agent-notifier.service
[Unit]
Description=Agent Notifier daemon
After=default.target

[Service]
Type=simple
ExecStart=%h/.local/bin/python %h/agent-notifier/daemon/notifierd.py run
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now agent-notifier
```

此时不要再 `notifierd.py install`，否则登录会启动两份；端口互斥会让第二份退出，
但服务日志会多一条 `already running`。

---

## 4. 日志与运行时文件

默认运行时目录：`%DSH_HOME%\agent-notifier`（`DSH_HOME` 缺省 `~/.dsh`）。

| 文件 | 内容 |
|---|---|
| `daemon.json` | 发现文件：pid、TCP/UDP/HTTP 端口、当前 preset、`autostart` 是否已安装 |
| `notifierd.log` | 守护进程结构化日志（含时间戳），512 KiB 轮转 |
| `notifierd.out.log` | 后台进程的 stdout/stderr（崩溃 traceback），512 KiB 轮转 |
| `state.json` | 最近一次 `status` 镜像，面板/脚本可直接读 |
| `themes.json` | 主题色覆盖 + 当前配色组合（见 [themes.md](themes.md)） |
| `slots.json` | agent → 槽位映射；GUI 的 SLOT MAP Apply / `--slot-map` 会写这里 |
| `daemon.stopped` | “用户主动停止”标记：存在时插件不会自动拉起；`start`/`install` 成功启动后删除 |

```powershell
python daemon\notifierd.py status
Get-Content "$env:USERPROFILE\.dsh\agent-notifier\notifierd.log" -Tail 30
Get-Content "$env:USERPROFILE\.dsh\agent-notifier\notifierd.out.log" -Tail 30
```

`status` 里的关键字段：

```json
{
  "pid": 4242,
  "preset": "brand",
  "slot_map": {"dsh": 0, "claude": 1},
  "ipc_endpoints": {"tcp": 7521, "udp": 7521, "http": 7522},
  "ble": {"connected": true, "error": "", "profile": "matrix-4slot"},
  "sources": [{"source": "dsh:pc:1234", "agent": "dsh", "slot": 0,
               "preferred_slot": 0, "state": "busy"}]
}
```

`ble.connected=false` 只说明板子那段有问题（没插电、蓝牙关、被别的进程占用），
守护进程本身仍在正常监听 IPC。要确认是 BLE 问题还是整体没起来，先看 `status`
能否连上。

---

## 5. 与 DSH 插件的关系

`plugin/index.js` 只做两件事：

1. 把 DSH 的会话/审批/提问事件折叠成一个状态，走一条 TCP 连接发给 `notifierd`；
2. 如果连不上且 `spawnDaemon` 没关，兜底拉起一个分离的 `notifierd.py run`。
   如果发现 `daemon.stopped` 标记（用户刚 `stop` 过），插件只记一条日志，
   不会和用户的操作对着干。

它**不拥有**守护进程：插件卸载、DSH 退出、Socket 关闭，只会释放该插件占用的
槽位，灯和守护进程继续为其它 Agent 服务。DSH 空闲满 `idleReleaseMs`（缺省
120000 ms，即 2 分钟）后也会通过 `release` 主动归还槽位而不关闭 TCP；下一轮
活动会重新占位，`idleReleaseMs: 0` 可关闭这个行为。

推荐顺序：

```powershell
python -m pip install bleak
python daemon\notifierd.py install     # 一次，之后开机就在
# 再安装/启用 DSH 插件；插件会直接连上已运行的实例
```

插件配置里 `agent` 默认 `dsh`，`color` 留空即可使用内置 `brand` 组合里
DSH 的青色；要专门换色再填 `color`。`holdMs` 控制 `done`/`error` 的保持时长
（缺省 15000 ms），`idleReleaseMs` 控制 idle 后归还槽位的时间。

---

## 6. 常见问题

| 现象 | 处理 |
|---|---|
| `start` 打印 `already running` | 正常，说明单实例锁生效；要看状态用 `status` |
| `start` 超时并打印 `did not come up` | 看 `notifierd.out.log` 末尾；常见是 `bleak` 未安装、端口被非 notifierd 程序占用 |
| `restart` 打印 `did not stop within …` | 4.2 早期版本会要求端口关闭，插件在旧进程退出瞬间拉起新实例就会误判；升级到当前代码后只等旧 pid 退出，重跑 `restart` 即可 |
| `stop` 后插件又拉起一个 | 确认插件是 4.2（会读 `daemon.stopped`）；旧插件不认标记，需要重载/重装插件 |
| `status` 报 `not reachable` | `daemon.json` 可能是崩溃残留；`start` 会自动清理死进程的发现文件 |
| `stop` 超时 | 加 `--force`；再不行看任务管理器里的 `python`/`pythonw` |
| 登录后没有自启 | 确认 `install` 的 `--startup-dir` 没改到别处；`status.autostart` 为 `true` 才表示启动项存在 |
| 换板/换蓝牙名后不生效 | 重新 `install --device <新名字>`，或 `restart --device <新名字>` |
| 想临时调试不碰蓝牙 | `python daemon\notifierd.py start --dry-run`，日志里会打印 `frame` |

---

## 7. 升级 / 迁移

- 4.1 → 4.2：`themes.json` 从 v1 自动兼容读取，第一次切换 preset 时写成 v2；
  旧插件仍按 IPC v1 说话，不需要同时升级。
- 宿主层通用命名切换：运行时目录改为 `%DSH_HOME%\agent-notifier`，服务标识 /
  自启项改为 `agent-notifier`。首次以默认目录启动时会把旧目录的 `themes.json`
  与 `slots.json` 复制过来；旧后台实例需先用旧代码停止，再启动新版。
- 代码更新后：`python daemon\notifierd.py restart`（后台实例不会因为文件变化自己重启）。
- 更换 Python 解释器：`install` 会把当前解释器路径写进启动项，换环境后重新
  `install` 一次。

协议与状态字段见 [ipc-protocol.md](ipc-protocol.md)；配色组合见
[themes.md](themes.md)。
