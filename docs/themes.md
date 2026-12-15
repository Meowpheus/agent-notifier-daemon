# 主题色与预置配色组合

矩阵上一块 3×3 点阵 = 一个 Agent，**一个 Agent 一个主题色**。4.2 起守护进程
自带四套常见 Agent 的配色组合（preset），装好就能用，不需要先给每个 Agent
发一遍 `theme`：

```powershell
python tools\notify.py presets                 # 列出所有组合和每个 Agent 的颜色
python tools\notify.py theme --preset neon     # 一键切换整套组合
python tools\notify.py theme --agent claude --color "#FF8800"   # 单独覆盖
```

默认组合是 `brand`：按常见 Agent 的品牌/识别色分配，互不相邻的色相。

---

## 1. 颜色解析顺序

同一个 Agent 最终显示什么颜色，按“越具体越优先”：

```
themes.json 里该 agent 的显式覆盖        ← notify theme --agent X --color ...
  > 当前 preset 给这个 agent 的颜色      ← 例如 brand 的 claude = #D97757
    > 当前 preset 的备用调色板[槽位]     ← 不认识的 agent 按 0–3 号槽取色
      > 固件/核心的 DEFAULT_THEMES[槽位]  ← preset 被关掉（none）时
        > off
```

要点：

- `theme --preset` 只换“组合”，**不会删掉**你手动设过的颜色；显式覆盖永远优先。
  要让组合完全生效，先 `theme --clear`。
- `theme --agent X --reset` 只删 X 的覆盖，让它回落到当前组合。
- `error` 始终红色、`done` 始终绿色，**不受主题色影响**；主题色只决定
  `idle/busy/ask/auth` 的像素颜色。
- 主题色按 `agent` 保存，不按 `source`。Cursor 换进程、重连、改 source 名，
  只要 `agent` 还是 `cursor`，颜色不变。

---

## 2. 内置组合

| 名称 | 定位 | 适合 |
|---|---|---|
| `brand` | 常见 Agent 的品牌/识别色（默认） | 想一眼认出是哪个 Agent |
| `neon` | 高饱和霓虹，色相拉得很开 | 亮度 40/255 下辨识度最高，暗房间 |
| `pastel` | 柔和低刺激 | 夜间、办公桌旁、不想太刺眼 |
| `contrast` | Okabe–Ito 风格高对比 | 色觉差异（CVD）用户、拍照/录屏 |

矩阵亮度上限默认 40/255，3×3 的发光面积又小，**高饱和色比浅色更容易看清**；
`pastel` 在很暗的环境里会偏灰，这是正常的。

### 2.1 `brand`：常见 Agent 的颜色

| Agent | 别名（自动识别） | 颜色 |
|---|---|---|
| Claude Code | `claude`、`claude-code`、`anthropic` | `#D97757` 陶土橙 |
| Codex / OpenAI | `codex`、`openai`、`gpt`、`gpt-5-codex` | `#10A37F` 绿 |
| Gemini CLI | `gemini`、`gemini-cli`、`google-gemini` | `#4285F4` 蓝 |
| GitHub Copilot | `copilot`、`github-copilot`、`gh-copilot` | `#A371F7` 紫 |
| Cursor | `cursor`、`cursor-agent`、`cursor-cli` | `#F472B6` 粉 |
| DSH / DeepSeek | `dsh`、`deepseek`、`deepseek-harness` | `#00BEDC` 青 |
| Aider | `aider` | `#FFC857` 琥珀 |
| Cline | `cline`、`claude-dev` | `#7BD88F` 浅绿 |
| Windsurf | `windsurf`、`codeium` | `#E879F9` 品红 |
| Continue | `continue`、`continue-dev` | `#818CF8` 靛蓝 |
| Amp | `amp`、`sourcegraph-amp` | `#FB7185` 玫红 |
| OpenHands | `openhands`、`open-hands` | `#FBBF24` 黄 |
| Goose | `goose`、`block-goose` | `#A3E635` 黄绿 |
| Qwen Code | `qwen`、`qwen-code`、`qwen3-coder` | `#C084FC` 淡紫 |
| Kimi | `kimi`、`kimi-k2`、`moonshot` | `#38BDF8` 天蓝 |
| Trae | `trae` | `#FB923C` 橙 |

不认识的 Agent（`agent: "my-build"`）使用该组合的备用调色板，按槽位 0–3 取色，
所以同时跑四个自定义脚本时也能得到四块不同颜色。

> “品牌色”是**参考**，不是各家的官方视觉规范；8×8/40 亮度下做了可读性取舍，
> 以“能分辨”为第一目标。想完全贴合自己的品牌，直接 `theme --agent` 覆盖。

### 2.2 `neon` / `pastel` / `contrast`

这三套是整组色相，不绑定某个 Agent 的品牌：

- `neon`：16 个高饱和色相（青、品红、黄、紫、橙、绿……），按黄金角错开，
  常见的 Claude/Codex/Gemini/Copilot 四块一定是四种明显不同的颜色；
- `pastel`：16 个柔和的低亮度色，仍然保持色相间隔；
- `contrast`：Okabe–Ito 色板扩展，红绿色觉异常时也能区分（白、黄、蓝、
  朱红、蓝绿等）。

具体每个 Agent 在每套组合里分到哪个颜色，以命令输出为准：

```powershell
python tools\notify.py presets
```

输出结构：

```json
{
  "ok": true,
  "current": "brand",
  "presets": [
    {
      "name": "brand",
      "title": "Brand-inspired agent colours",
      "description": "One recognisable colour per common coding agent.",
      "active": true,
      "palette": ["#00BEDC", "#00DC78", "#FF8C00", "#3C78FF"],
      "agents": {"claude": "#D97757", "codex": "#10A37F", "...": "..."}
    }
  ]
}
```

---

## 3. 命令行

```powershell
# 查看
python tools\notify.py presets
python tools\notify.py theme --list          # 同 presets

# 切换整套组合（持久化，重启守护进程仍生效）
python tools\notify.py theme --preset neon
python tools\notify.py theme --preset brand
python tools\notify.py theme --preset none   # 关闭 preset，回到按槽位默认色

# 组合 + 清掉旧覆盖（推荐这样“彻底换一套”）
python tools\notify.py theme --clear --preset pastel

# 单个 Agent 覆盖 / 恢复
python tools\notify.py theme --agent claude --color "#FF8800"
python tools\notify.py theme --agent claude --reset

# 一次清掉所有覆盖，保留当前组合
python tools\notify.py theme --clear
```

`theme --preset` 也可以和 `--agent` 无关地使用；它作用于整块矩阵上所有 Agent。

---

## 4. IPC

```json
{"op":"preset"}
{"op":"preset","list":true}
{"op":"preset","name":"neon"}
{"op":"theme","clear":true}
{"op":"theme","agent":"claude","color":"#FF8800"}
{"op":"theme","agent":"claude","reset":true}
```

- `{"op":"preset"}`（不带 name 或 `list:true`）返回所有组合、当前组合和
  每个已知 Agent 的颜色。
- `{"op":"preset","name":"..."}` 切换并持久化；未知名字返回
  `{"ok":false,"error":"unknown preset ..."}`。
- `name` 接受 `brand` / `neon` / `pastel` / `contrast`，以及 `none`/`off`
  表示关闭 preset；`default` 等同 `brand`。
- 主题色同时写进 `themes.json`（version 2）：

```json
{
  "version": 2,
  "preset": "brand",
  "themes": {
    "claude": "#FF8800"
  }
}
```

`themes` 只保存**显式覆盖**，不把 preset 的几十个颜色都抄进去；preset 本身在
代码里（`daemon/themes.py`）。旧版 v1 文件（没有 `preset` 字段）能直接读，
第一次切换后升级为 v2。

---

## 5. 守护进程启动时指定

```powershell
python daemon\notifierd.py                 # brand（默认）
python daemon\notifierd.py --preset neon
python daemon\notifierd.py --no-preset     # 不按 Agent 映射，按槽位默认色（显式覆盖仍优先）
```

`--preset` 会立即持久化到 `themes.json`；`--no-preset` 等价于把 preset 设为
空。登录自启项里也可以带这些参数：

```powershell
python daemon\notifierd.py install --preset contrast
```

之后改主意不必重装，直接：

```powershell
python tools\notify.py theme --preset brand
```

---

## 6. 常见问题

| 现象 | 原因/处理 |
|---|---|
| 设了 preset，某个 Agent 颜色没变 | 该 Agent 有显式覆盖；`theme --agent X --reset` 或 `theme --clear` |
| 两个 Agent 颜色太像 | 用 `neon`/`contrast`，或手动给其中一个 `--color` |
| 颜色太暗/太浅 | 矩阵亮度只有 40/255；高饱和组合更清楚，或临时 `brightness` 调高（注意发热/电流） |
| `error` 不是主题色 | 正常：错误固定红色，完成固定绿色 |
| 想让某个自定义脚本也有颜色 | 给它一个能识别的 `agent` 名，或直接 `theme --agent my-build --color ...` |
| 切换后重启又变回旧组合 | 检查是否用 `--preset` 启动了另一个 `--runtime-dir`；颜色按运行目录的 `themes.json` 保存 |

协议字段与 `status` 结构见 [ipc-protocol.md](ipc-protocol.md)；守护进程后台
运行/自启见 [daemon-service.md](daemon-service.md)。
