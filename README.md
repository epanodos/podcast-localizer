# Podcast Localizer（英文播客克隆为中文 · V2 双轨工业流水线）

将英文（或外语）长播客本地化为**保留原主持人参考音色**的中文播客，一键产出广播级响度母带 `final.mp3`、双语逐段稿、中文字幕、章节导航与节目简介。

本项目提炼自 **「倾听远方」** 的真实长播客制作实践——在单张 **8GB 消费级笔记本显卡（RTX 5060 Laptop）** 上，这套 V2 流水线已连续、稳定地跑通并交付了 **48 期** 40–80 分钟完整长播客（单集实测 RTF 从早期的 `2.7–3.35` 优化至 **`1.2–1.5`**，显存峰值稳定在 **`~5.8 GB`**，且后台连续渲染时前台日常办公不卡顿）。

> **无论你是哪种使用者，都能快速上手：**
> - **AI Agent 创作者（Claude Code / Codex / Cursor / Antigravity）**：把 `skills/podcast-localizer` 交给你的 AI，丢一段英文音频 + 15 秒参考音，让 AI 按 V2 双轨 SOP 带着跑完全流程。
> - **命令行开发者**：直接用根目录的 `python localizer.py <command>`，像搭积木一样清晰掌控每一步（体检、转写、预检、分组渲染、母带、体检、交付、队列守护）。

---

## V1 → V2 重构说明：两种截然不同的模型气质

本仓库公开版本经历过一次**大刀阔斧的重构**，两个版本风格差异非常明显：

| 维度 | `v0.1.x`（第一版 · 2026-09） | `v0.2.0`（当前 V2 版 · 2026-12） |
|---|---|---|
| **主要工程贡献者** | **Codex（6.0 Astra）** | **Antigravity（Gemini 4 Neon · 高思考模式）** |
| **整体工程气质** | **重审计、强合规、偏防呆证据链**：拆出大量独立检查器、声明式执行器与审核回执，强调边界证明 | **灵动、顺手、低门槛上手**：基于 48 期量产经验大瘦身，收口为统一 CLI + 双轨工业流水线 |
| **上手体验** | 需要手工拼装 `run.json`、对接分散脚本；原版 IndexTTS-2 兼容性受限 | `python localizer.py doctor` 一键体检，`demo` 1 分钟跑通；原生兼容标准上游与离线版 IndexTTS-2 |
| **核心升级** | 仅覆盖基础合成与封装 | 新增 **8GB 显存分组加速引擎**、**两遍 EBU R128 母带混音**、**单条波形自动体检**、**单卡自动队列守护**、**任意多人/嘉宾声线** |

如果你对“同一套真实需求在不同模型主导下会演化出怎样截然不同的工程形态”感兴趣，可以直接对比 `v0.1.x` 与 `v0.2.0` 的提交历史，详见 [CHANGELOG.md](CHANGELOG.md)。

---

## 核心架构：双轨工业流水线

把确定性的脏活累活交给纯 Python CLI，把决定播客听感上限的翻译与口语打磨交给 AI（或人工）：

```text
  [ 硬件轨 · 零模型介入 · 确定性 Python CLI ]            [ 文本轨 · AI Agent / 人工 ]

  本地音频 ──▶ asr (faster-whisper 词级转写) ─────────▶ 精翻（去广告、完整语义、原归属保真）
                                                              │
                                                              ▼
                                                        独立审校 + 去翻译腔口语润色
                                                        + 节目简介 / 章节 / 共享词典反哺
                                                              │
  final.mp3 + 简介 + 字幕 ◀── deliver ◀── master ◀── render ◀── preflight (BPE≤120 + 专名保护)
                               │            │          │
                           EBU R128     单条音频QA  按说话人分组渲染
                         -16LUFS/-1dBTP  静音/削波   8GB显存优化 + 断点续跑
```

---

## 实战数据（来自「倾听远方」48 期真实量产）

| 指标 | 优化前（V1 基线） | V2 生产实测（48 期） | 关键优化手段 |
|---|---|---|---|
| **平均 RTF（越低越快）** | `2.70 – 3.35` | **`1.20 – 1.50`** | 按说话人分组渲染 + `grouped_fast`（`num_beams=1`, CFM `15` 步） |
| **峰值显存（RTX 5060 8GB）** | `~7.9 GB`（触发 WDDM 换页） | **`~5.8 GB`** | 预计算声纹后立即释放 `w2v-bert` / `campplus`，跳过无用 `QwenEmotion`，开启 `mmap` |
| **前台办公流畅度** | 满载易卡顿、桌面软件误触 GPU 锁 | **后台持续跑，前台不卡** | 低优先级进程（`BELOW_NORMAL`）+ Windows WDDM 真算力引擎识别 |
| **成品母带一致性** | 单纯峰值限幅 | **`-16 LUFS / ≤ -1.1 dBTP`** | 自适应停顿（同人/换人/引语/换章）+ 7ms 防爆音 + 两遍 EBU R128 校准 |

完整调优原理与压测拆解见 [docs/performance.md](docs/performance.md)。

---

## 快速上手（三档路径，按需切入）

### 1. 1 分钟零显卡体验（无需安装任何依赖）

只需 **Python 3.11 / 3.12**（标准库即可运行，有 FFmpeg 时会自动额外演示 EBU R128 母带与 MP3 编码）：

```shell
# 1. 环境一键体检
python localizer.py doctor

# 2. 跑通完整 V2 合成流水线（3 人对话 A/B/C → 分组渲染 → 波形 QA → 母带 → 双语稿/字幕/简介）
python localizer.py demo --output work/demo

# 3. 再跑一次，体验断点续跑与 100% 缓存命中（cache_hits = 3）
python localizer.py demo --output work/demo

# 4. 运行离线回归测试
python -m unittest discover -s tests -v
```

> 演示生成的是**人工合成提示音（不是真实语音）**，让你在下载大模型前就能 1 分钟看清所有产物格式与恢复机制。

### 2. 15 分钟做出你的第一段真实中文配音

1. **准备配置**：复制配置模板并填写你的参考音色与本地模型路径：
   ```shell
   cp project.example.json project.json
   ```
   详细安装步骤（FFmpeg、`faster-whisper`、标准原版或离线版 `IndexTTS-2`）见 [docs/setup.md](docs/setup.md)。
2. **初始化一期节目**：丢进一段 1–3 分钟的英文 `.mp3` / `.wav`：
   ```shell
   python localizer.py init --episode ep001 --audio path/to/sample.mp3 --number 001 --title "试做第一期"
   python localizer.py asr --episode ep001
   ```
3. **翻译与审校**：
   - **用 AI Agent（推荐）**：把 `skills/podcast-localizer/SKILL.md` 加载给你的 AI，告诉它“按 SOP 帮我把 `work/episodes/ep001` 的转写稿做成 `engine/final_plan.json`、章节和简介”。
   - **手动/自定义脚本**：按 [examples/plan.json](examples/plan.json) 的格式写出 `engine/final_plan.json`。
4. **预检、渲染、体检、母带与交付**：
   ```shell
   python localizer.py preflight --episode ep001
   python localizer.py render --episode ep001 --limit 5   # 先渲 5 句抽听效果，满意后去掉 --limit 自动断点续跑
   python localizer.py qa --episode ep001                # 自动排查静音洞、截尾、削波、语速异常
   python localizer.py master --episode ep001            # 自适应停顿 + 两遍 -16 LUFS 母带
   python localizer.py deliver --episode ep001           # 输出 final.mp3、节目简介.md、双语稿与字幕
   ```
   若某一句听着不自然，改完词典或文本后只需局部重合成那一句：
   ```shell
   python localizer.py render --episode ep001 --only-id u012 --force
   ```

### 3. 长系列无人值守批量量产

把多期音频放进 `work/episodes/<slug>/`，开启单卡自动队列守护进程：

```shell
python localizer.py daemon --interval 10
```

守护进程会自动按优先级消费 **`deliver > asr > render > preflight`**，并把实时进度、RTF 和预计剩余时间写入 `work/state/gpu_queue_status.json`，随时用 `python localizer.py status` 一眼查看全局看板。

---

## 命令速查表

| 命令 | 作用 | 是否需要 GPU |
|---|---|---|
| `python localizer.py doctor` | 一键检查 Python、FFmpeg、GPU、Whisper、IndexTTS-2 与配置 | 否 |
| `python localizer.py demo` | 零依赖 1 分钟端到端 Mock 流水线体验 | 否 |
| `python localizer.py init --episode <slug> --audio <file>` | 初始化单集目录与元数据模板 | 否 |
| `python localizer.py asr --episode <slug>` | `faster-whisper` 词级转写（支持断点幂等） | 推荐（支持 CPU） |
| `python localizer.py preflight --episode <slug>` | 真实 BPE 分段预检（≤120 tokens + 专名保护冻结） | 否 |
| `python localizer.py render --episode <slug>` | 说话人分组渲染 + 8GB 显存优化 + 断点续跑/局部返修 | 是 |
| `python localizer.py qa --episode <slug>` | 单条波形体检（静音洞、截尾、削波、语速/响度离群） | 否 |
| `python localizer.py master --episode <slug>` | 语义停顿拼接 + 7ms 防爆音 + 两遍 `-16 LUFS` 母带 | 否（需 FFmpeg） |
| `python localizer.py deliver --episode <slug>` | 解码校验 + 生成简介/字幕/双语稿 + 原子登记交付 | 否（需 FFmpeg） |
| `python localizer.py status` | 查看全部剧集生命周期与队列状态 | 否 |
| `python localizer.py daemon` | 单卡自动优先级队列守护 | 是 |

---

## 配套 Agent Skill

本仓库自带通用 V2 Skill：[skills/podcast-localizer/SKILL.md](skills/podcast-localizer/SKILL.md)（不绑死任何特定模型或特定播客节目）。

将 `skills/podcast-localizer` 目录添加到 Claude Code、Codex、Cursor 或 Antigravity 的技能目录中，即可直接让 AI：
- 接管翻译、独立审校去翻译腔、简介与章节编写；
- 调用 `localizer.py` 完成预检、局部返修、音频 QA、母带与交付；
- 持续把专名误读沉淀进共享词典 `glossary.json`，越做越顺。

---

## 文档导航

- [保姆级安装与调用指南](docs/setup.md)（FFmpeg / faster-whisper / 原版与离线版 IndexTTS-2 配置）
- [V2 双轨架构与数据契约](docs/architecture.md)（目录布局、JSON 格式、缓存键与崩溃恢复）
- [8GB 显卡性能优化与 48 期实战笔记](docs/performance.md)（RTF 减半与显存压缩拆解）
- [V2 Agent 制作 SOP](skills/podcast-localizer/references/sop.md) 与 [听感与故障诊断手册](skills/podcast-localizer/references/troubleshooting.md)
- [版本演进记录（V1 → V2）](CHANGELOG.md) · [贡献指南](CONTRIBUTING.md) · [第三方声明](THIRD_PARTY.md)

## 开源许可与范围

本仓库自有代码与文档采用 **MIT** 许可。仓库严格通过 `tools/check_public_tree.py` 脱敏门禁，不包含任何原播客音频、真人参考声线、模型权重或私人生产记录。
