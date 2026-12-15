# Agent Notifier 守护进程（notifierd）

`notifierd` 是 Agent Notifier 主机侧的核心进程：**唯一持有状态灯 BLE 链路**，
在本机提供 IPC（TCP/UDP 7521 + HTTP 7522），把任意 Agent / 插件 / 脚本 / 钩子
上报的状态折叠成最多 8 个槽位，按主题色生成 `frame` 下发给设备。

```
任意 Agent / 插件 / 脚本 / 钩子 / SDK
        │  本机 IPC：TCP 7521 · UDP 7521 · HTTP 7522
        ▼
  notifierd（槽位分配、主题色、BLE 连接、断线重连）
        │  BLE frame
        ▼
  状态灯固件（槽位数由 hello.slots 自报：单灯 1 / 矩阵 4 / 环形 8）
```

槽位数默认跟随设备上报的 `hello.slots`（最多 8），无需为不同板子改守护进程参数。
`busy` / `ask` / `auth` 用该 Agent 的主题色配不同动画；`done` 固定绿色、
`error` 固定红色。内置 `brand` / `neon` / `pastel` / `contrast` 四套配色组合。

## 相关仓库

- 设备固件（ESP32-S3-Matrix / ESP32-C3 SuperMini）：<https://github.com/Meowpheus/agent-notifier-firmware>
- DeepSeek Harness 插件：<https://github.com/Meowpheus/agent-notifier-dsh>

本仓库包含守护进程、Python SDK / CLI、示例、桌面 GUI、IPC 文档与主机侧测试。

## 环境与安装

- Python 3.10+
- `bleak`（只有真正连蓝牙时才需要；`--dry-run` 完全离线）
- 宿主机有 BLE 适配器；设备固件已烧录并广播 `AgentNotifier`
- 桌面 GUI（`tools/notifier_gui.py`）只用标准库 + Tkinter

```powershell
python -m pip install bleak
```

## 启动

```powershell
# 前台运行（调试用，Ctrl+C 停止，日志直接打在窗口里）
python daemon\notifierd.py

# 后台运行，命令立即返回
python daemon\notifierd.py start

# 后台运行 + 写入当前用户登录自启
python daemon\notifierd.py install
```

生命周期命令：

```powershell
python daemon\notifierd.py status      # JSON 状态（等价 --status）
python daemon\notifierd.py stop        # 优雅停止
python daemon\notifierd.py restart     # 改完代码/参数后重启
python daemon\notifierd.py install     # 登录自启 + 现在启动
python daemon\notifierd.py uninstall   # 删除登录自启项（不停止当前进程）
python daemon\notifierd.py help        # 参数 + 生命周期说明
```

日志与运行时文件默认在 `%DSH_HOME%\agent-notifier\`（未设置 `DSH_HOME` 时是
`%USERPROFILE%\.dsh\agent-notifier\`）：`notifierd.log`、`notifierd.out.log`、
`state.json`、`themes.json`、`slots.json`、`daemon.json`，以及用户主动 `stop`
后的 `daemon.stopped` 标记。详见 [docs/daemon-service.md](docs/daemon-service.md)。

## 无板离线验证

不用蓝牙、不用板子也能验证 IPC、槽位与主题色：

```powershell
python daemon\notifierd.py start --dry-run --port 0 --runtime-dir .\runtime-test --no-log-file
python tools\notify.py busy   --source a --agent claude --runtime-dir .\runtime-test
python tools\notify.py status --runtime-dir .\runtime-test
python tools\notify.py done   --source a --agent claude --runtime-dir .\runtime-test
python daemon\notifierd.py stop --runtime-dir .\runtime-test
```

## 上报状态

命令行（`tools/notify.py` 是 Python SDK 的薄封装）：

```powershell
python tools\notify.py busy  --source my-agent --agent my-agent
python tools\notify.py done  --source my-agent --agent my-agent
python tools\notify.py error --source my-agent --agent my-agent
python tools\notify.py auth  --source my-agent --agent my-agent --count 1
python tools\notify.py ask   --source my-agent --agent my-agent --count 1
python tools\notify.py theme --agent my-agent --color "#00FF88"
python tools\notify.py status
python tools\notify.py watch
```

也可以直接发 HTTP 或裸 TCP：

```powershell
curl.exe -s -X POST http://127.0.0.1:7522/state -d "{\"state\":\"busy\",\"source\":\"curl\",\"agent\":\"curl\"}"
```

接入方式覆盖命令行、Python SDK（`sdk/python/agent_notifier.py`）、裸 TCP
（Node / PowerShell）、HTTP 与现成的 Claude Code 钩子示例（`examples/`），见
[docs/agent-integration.md](docs/agent-integration.md)。

## 主题色

守护进程内置四套整套配色组合，按 `agent` 名自动套色：

| preset | 风格 |
|---|---|
| `brand`（默认） | 品牌识别色（Claude 陶土橙、Codex 绿、Gemini 蓝、Copilot 紫、Cursor 粉、DSH 青……） |
| `neon` | 高饱和霓虹 |
| `pastel` | 柔和低刺激 |
| `contrast` | 高对比 / 色觉友好 |

```powershell
python tools\notify.py presets
python tools\notify.py theme --preset neon
python tools\notify.py theme --agent claude --color "#FF8800"   # 单个覆盖
python tools\notify.py theme --agent claude --reset
python tools\notify.py theme --clear --preset pastel
```

解析顺序：显式覆盖 > 当前 preset 的 Agent 色 > preset 备用色（按槽位）> 槽位默认色；
`done` / `error` 仍固定绿 / 红。完整对照与 IPC 写法见 [docs/themes.md](docs/themes.md)。

## 槽位规则（速查）

- 多槽位：每个来源按到达顺序占用空槽位；断开、TTL 到期或收到 `release` 后释放。
- 单槽位设备（C3 单灯）：没有固定槽位时优先级最高的活跃来源占用槽 0
  （`auth > ask > busy > error > done > idle`，同级先到先得）；`done` / `error`
  保持期到期后重新选择。固定到槽 0 的来源优先于自动选择。
- 槽位数默认跟随固件 `hello.slots`；显式 `--leds N` 才固定为 N。
- 可用 `--slot-map` / `slots.json` / GUI 的 SLOT MAP 把 agent 固定到槽位；冲突会
  标出并回退。超出槽位的来源仍会记录在 `status.sources`（`slot: null`），但没有灯。
- `off` 是全局锁存，只把颜色压黑，不改变布局。
- DSH 插件空闲满 `idleReleaseMs`（缺省 2 分钟）后发 `release` 释放槽位，但保持连接，
  下一次活动自动重新占位。

## 常用参数

| 参数 | 默认 | 说明 |
|---|---|---|
| `--device` | `AgentNotifier` | 蓝牙名或 MAC |
| `--port` | `7521` | TCP JSON 行端口 |
| `--http-port` | `7522` | HTTP 端口；`--no-http` 关闭 |
| `--leds` | 跟随板子 | 槽位数（1–8）；缺省按固件 `hello.slots` 自动定 |
| `--slot-map` | 空 | 固定 agent→槽位，例如 `dsh=0,claude=1` |
| `--slots-file` | `<runtime>/slots.json` | agent→槽位映射文件；GUI 的 Apply 会写它 |
| `--dry-run` | 关 | 不碰蓝牙，只把 `frame` 写日志 |
| `--simulate` | 关 | 按当前槽位数依次演示布局和全部灯效 |
| `--refresh` | `5` | 每隔几秒重发当前 `frame` |
| `--link-timeout` | `25` | 多久没收到板子任何一行就重连 |
| `--preset` | `brand` | `brand` / `neon` / `pastel` / `contrast` / `none` |
| `--no-preset` | 关 | 不按 Agent 映射颜色，回到按槽位默认色（显式覆盖仍优先） |

完整参数以 `python daemon\notifierd.py help` 为准。

## 桌面 GUI

```powershell
python tools\notifier_gui.py
```

也可以双击根目录的 `NotifierGUI.bat`：它用 `pythonw.exe` 启动，不弹控制台，参数
原样透传。GUI 是独立客户端，关闭窗口或退出不会停止守护进程。它实时显示守护进程、
BLE 设备报告、槽位与每个 Agent 的颜色，支持 SLOT MAP、切换 preset、单 Agent 配色、
手动发状态、启停/重启守护进程与查看日志尾部；Windows 下最小化/关闭会收进系统托盘。

![Agent Notifier GUI](docs/img/notifier-gui.png)

调试：

```powershell
python tools\notifier_gui.py --check
python tools\notifier_gui.py --self-test
python tools\notifier_gui.py --no-tray
python tools\notifier_gui.py --runtime-dir <目录> --port <TCP 端口>
```

## 目录

```
daemon/
  notifierd.py           守护进程入口：IPC、槽位、主题、生命周期命令
  notifier_core.py       槽位分配与聚合规则（纯函数，可单测）
  notifier_ble.py        BLE 连接：扫描、重连、frame、心跳
  notifier_runtime.py    后台启动/停止、PID、登录自启
  themes.py              预置配色组合与 themes.json
tools/
  notify.py              `notify` 命令行（包装 Python SDK）
  notifier_gui.py        桌面 GUI 控制台（Tkinter + 系统托盘）
  notifier_gui.ico       GUI / 托盘图标
sdk/python/agent_notifier.py   Python 客户端 SDK / CLI 实现
examples/                各语言与钩子接入示例
bridge/notifier_bridge.py 旧版 2.x 接口兼容垫片
docs/                    IPC / 主题 / 守护进程 / 接入文档
tests/                   主机侧单元与集成测试（无板）
NotifierGUI.bat          Windows 双击启动 GUI
```

## 文档

- [本地 IPC 协议](docs/ipc-protocol.md) — TCP / UDP / HTTP 消息、聚合语义、错误边界
- [守护进程独立运行](docs/daemon-service.md) — 后台、自启、日志、排障
- [主题色与预置配色](docs/themes.md) — preset、别名、覆盖与持久化
- [任意 Agent 接入](docs/agent-integration.md) — 命令行 / SDK / 裸 TCP / HTTP / 钩子

BLE 协议在固件仓库：<https://github.com/Meowpheus/agent-notifier-firmware/tree/main/docs>
（`ble-protocol.md`、`matrix-ble-protocol.md` 与 ESP32-C3 单灯说明）。

## 测试

需要 `bleak`，不需要真实蓝牙适配器或板子（测试用 `--dry-run` 与临时 runtime 目录）：

```powershell
python -m unittest discover -s tests -p "test_*.py" -v
```

覆盖核心聚合与槽位规则、IPC、主题 preset、后台生命周期、GUI 数据层、C3 单灯适配、
BLE 身份解析与去硬件标识命名检查。端到端插件 → IPC → 守护进程测试在 DSH 插件仓库。
