# 英文播客克隆为中文

Podcast Localizer 将英文播客制作成保留参考音色的中文音频，输出双语逐段稿、中文字幕、章节时间轴和节目简介。支持本地合成、断点恢复与局部返修，由 Agent 协助完成翻译和审核。

当前版本：`0.1.0-preview`。从多轮真实制作中提取的合成、恢复、交付检查工具及故障经验；不是下载后输入链接即可无人值守完成的成品应用。

## 已有能力与边界

| 模块 | 当前能力 | 边界 |
|---|---|---|
| `tools/package_episode.py` | WAV/MP3封装、实际时间轴、双语稿、字幕、章节、真峰值门槛 | 只封装已生成单元；简介正文仍由Agent编写 |
| `tools/plan_adapter.py` | 合成计划转审核视图、字段冲突与朗读重构检查 | 不生成审核结论，不推断缺失声线或源时间 |
| `pipeline/full_pipeline.py` | 意群预检、参考条件合成、内容缓存、断点续作、PCM拼接、双语稿及字幕 | 两个逻辑声线A/B；真实TTS依赖兼容的本地IndexTTS-2运行库，见安装说明 |
| `tools/localizer_run.py` | 声明式依赖执行、输入输出哈希、日志、恢复、Windows GPU锁 | 不自动翻译，不自动调用Agent；仅运行用户审查过的配置 |
| `tools/production_support.py` | 环境探针、进度观察、进程耗时 | 观察器不会自行唤醒Agent或修复错误 |
| `tools/check_production.py` | 源覆盖、分段、文件、字幕、真峰值及审核证据检查 | 不能判断所有翻译错误或证明自然度；审核记录不是可信身份认证 |
| `tools/prepare_delivery.py` | 从已撰写正文生成简介、双语稿、字幕、章节 | 不凭空生成节目内容；采用本项目中文编辑范式 |
| `pipeline/inspect_frozen.py` | 冻结产物只读完整性核对 | 不认证语义、音色或听感 |

**尚未打通：** 通用链接解析与下载、ASR/分人自动接入、翻译Agent自动调度、跨平台执行器、上游原版IndexTTS干净安装及整期无人值守验收。不要把本地历史成品等同于公开版本已通过这些测试。

## 快速体验：无需模型、无需付费

Python 3.11或3.12。在仓库根目录运行：

```shell
python examples/mock_episode.py --output work/demo
python -m unittest discover -s tests -v
```

示例生成两段**人工测试波形，不是真实语音**，演示计划→合成接口→WAV、字幕、双语稿及简介。重复运行验证缓存复用，不调用网络或GPU。

Windows上可进一步运行执行器及证据测试（音频测量测试需要PATH中有FFmpeg/FFprobe）：

```shell
python -m unittest discover -s tools -p "test_*.py" -v
python tools/localizer_run.py --help
python tools/check_production.py --help
```

无需安装本项目Python依赖即可执行上述标准库测试；真实模型依赖单独管理。

## 制作目标

用户输入一期链接或本地音频，Agent负责取得音源、转录、分人、翻译、朗读计划、合成、局部返修和最终封装。目标交付：`final.mp3`、`final.wav`、`节目简介.md`、`bilingual.md/json`、`chinese.srt`、章节及检查报告。

当前自动化只覆盖表中已实现模块。完整制作仍需Agent补齐来源、翻译与审核；本仓库不附真人音色、节目音频、模型权重、私人制作记录。

## 文档入口

- [下一阶段收敛计划与验收条件](docs/consolidation.md)

- [安装与实际调用](docs/setup.md)
- [架构、数据格式与恢复](docs/architecture.md)
- [唯一制作规范](skills/podcast-localizer/references/production-standard.md)
- [历史返工、诊断与修复](skills/podcast-localizer/references/troubleshooting.md)
- [质量控制与验收边界](docs/quality.md)
- [上游工程借鉴与迁移路线](docs/roadmap.md)
- [贡献方式](CONTRIBUTING.md)与[第三方说明](THIRD_PARTY.md)

## 使用Skill

将完整的 `skills/podcast-localizer` 文件夹安装到Agent支持的技能目录，或让Agent直接读取其中的 `SKILL.md`。技能会要求定位本仓库及本期工作区，不包含任何个人绝对路径。安装方式以所用Agent实际功能为准。

不覆盖已有同名技能；先比较差异。Skill不会切换主模型，也不能保证所在环境支持指定子模型。

## 开源范围

本仓库自有代码和文档采用MIT许可。上游模型、依赖、用户提供素材不包含在该许可授权中，分别遵循其自身条件。仅从白名单文件建立全新Git历史，不公开私人生产仓库历史。
