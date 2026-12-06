# Changelog

## v0.2.0 — V2 双轨工业流水线大重构（2026-12）

> **重构背景**：在「倾听远方」真实长播客制作中连续交付 48 期（40–80 分钟/期）后，由 **Antigravity（Gemini 4 Neon · 高思考模式）** 对 `v0.1.x`（由 **Codex 6.0 Astra** 主导构建的重审计版本）进行了一次大刀阔斧的重构与瘦身。
>
> 两个版本呈现出鲜明的模型风格差异：
> - **`v0.1.x`（Codex 6.0 Astra）**：极度严谨、重审计、强合规，拆出了大量独立校验器、声明式执行器与证据包，适合作为防呆规范原型，但新用户上手链路较重。
> - **`v0.2.0`（Antigravity Gemini 4 Neon）**：灵动、顺手、聚焦生产吞吐与开箱体验，将整套能力收口为一套配置驱动、低门槛上手的双轨工业流水线。

### 新增与核心升级
- **统一 V2 CLI (`localizer.py` / `pipeline/cli.py`)**：收口 `doctor / init / asr / preflight / render / qa / master / deliver / status / daemon / demo` 全部环节，支持一键环境体检与本地单音频快速开跑。
- **配置化与多人声线 (`pipeline/config.py`, `project.example.json`, `glossary.example.json`)**：彻底剥离历史硬编码的特定词表与双人限制，支持 1 人独白、2 人对谈、3+ 人带嘉宾声线及共享+单集词典合并。
- **标准上游 + 离线版 IndexTTS-2 双兼容 (`pipeline/core.py`)**：通过 `inspect.signature` 自动检测 `aux_paths`、`use_accel`、`use_torch_compile`，原版 IndexTTS-2 无需打私有补丁即可直接接入。
- **8GB 消费级显存加速引擎 (`pipeline/tts_perf.py`)**：移植 48 期实战验证的说话人分组渲染、声纹预计算后立即释放 `w2v-bert`/`campplus`、跳过无用 `QwenEmotion`、`mmap` 加载与 `grouped_fast`（`num_beams=1` + CFM 15 步）档位，单卡 8GB 显存实测 RTF 从 `2.7–3.35` 降至 `1.2–1.5`。
- **广播级两遍母带混音器 (`pipeline/mastering.py`)**：纯 Python 标准库实现语义自适应停顿（同人 125ms / 换人 235ms / 引语 330ms / 换章 650ms）、7ms 淡入淡出防爆音与原音插片支持，配合 FFmpeg 两遍 EBU R128 响度校准（`-16 LUFS / ≤ -1.1 dBTP`）。
- **单条音频波形自动体检 (`pipeline/audio_qa.py`)**：纯标准库检测段内静音洞、截尾、削波、语速与响度离群点，另提供中文口语数字展开与可选 `pypinyin` 音素对比。
- **单卡队列守护与跨平台支持 (`pipeline/gpu_daemon.py`, `pipeline/config.py`)**：自动消费 `deliver > asr > render > preflight`，集成 Windows WDDM 真算力检测与跨平台文件锁（Windows + Linux/macOS CI 全绿）。
- **全面升级通用 Agent Skill (`skills/podcast-localizer/`)**：融合 V2 实战 SOP（精翻与独立审校口语润色分离、共享词典反哺、局部返修），兼容任意主流 AI 编码 Agent。

### 移除与瘦身（相对 v0.1.x）
- 移除旧版重审计/分散式脚本：`tools/localizer_run.py`、`tools/check_production.py`、`tools/review_evidence.py`、`tools/plan_adapter.py`、`tools/production_support.py`、`tools/check_delivery.py`、`tools/package_episode.py`、`tools/prepare_delivery.py` 以及 `pipeline/full_pipeline.py`、`pipeline/inspect_frozen.py`；其核心实用逻辑（文件锁、断点缓存、交付封装、简介/字幕/双语稿生成、解码验证）均已融合重构进 `pipeline/` 统一模块。
- 精简冗余规划文档，整合为 `docs/setup.md`、`docs/architecture.md`、`docs/performance.md` 三篇直击痛点的文档。

---

## v0.1.0-preview / v0.1.1-preview — 初始公开工程预览（2026-09）

- 由 **Codex（6.0 Astra）** 提取并发布初始公开工程预览版。
- 奠定了语义 DP 分段、专名边界保护、内容哈希缓存、Journal 断点续跑、UTF-8 跨编码安全及公开仓库防泄漏门禁等核心工程底线。
