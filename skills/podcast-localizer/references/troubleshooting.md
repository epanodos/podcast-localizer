# 听感与工程故障诊断手册

沉淀自 48 期真实长播客本地化迭代经验。排障原则：**每次只改一个变量、先在小样本（`--only-id` / `--limit`）验证，不盲目清空缓存全量重跑。**

| 症状 | 优先检查什么 | 正确处理与避坑提示 |
|---|---|---|
| 某句听起来像机械念稿或重复半句 | `preflight.json`、该单元意群长度、底层是否被静默切分 | 保证单意群 `≤ 120` tokens 且内部段数 `= 1`；拆成自然完整子句，不要靠极短碎片凑数 |
| 加长参考音频到 30–60 秒仍无改善 | 参考音有效截取长度与清晰度 | IndexTTS-2 实际只取前 15 秒；挑选前 15 秒无音乐、无混响、情绪平稳的干净原声 |
| 专有名词被读断或读错音 | `glossary.json` 的 `protected_terms` 与拼音映射 | 把专名加入 `protected_terms` 防断词，多音字加拼音映射；仅用 `--only-id <id> --force` 局部返修 |
| 句中出现突然停顿 / 静音洞 | `python localizer.py qa` 报告的 `inner_silence_hole` | 抽听确认后局部重合成；检查文本中是否混入异常标点或孤立符号 |
| 尾字被切掉或接缝有咔哒爆音 | `qa` 报告的 `abrupt_tail_cutoff` 与是否经过 `master` | 确认走了 `localizer.py master`（含 7ms 首尾淡入淡出）；若源单元本身截尾则局部重合成 |
| 换人停顿太长或抢话太赶 | 单元自带首尾静音 + `mastering.py` 边界规则 | `mastering.py` 已按 `-40 dBFS` 净语音边对齐（同人 125ms / 换人 235ms / 引语 330ms / 换章 650ms），避免手动粗暴截零 |
| 整体语速慢或与英文原时长差几分钟 | 是否人为做了整体 time-stretch | 中文信息密度通常高于英文，**允许自然时长交付**，切勿为了对齐英文分钟数做整体变速 |
| 8GB 显卡渲染极慢（RTF > 2.5） | `tts.mode`、显存是否触发 WDDM 换页、后台是否多进程抢卡 | 确认使用默认 `grouped_fast` 模式与单卡队列守护；检查 `gpu_queue_status.json` 是否有其他 CUDA 进程 |
| Windows 报 GPU 占用但没跑任何训练 | 浏览器/桌面软件被 `nvidia-smi` 标成 `C+G` | V2 `ensure_cuda_idle()` 已通过 Windows 性能计数器区分真算力与图形进程；如在特殊驱动下误报可加 `--skip-gpu-check` |
| Windows 上 `bpe.model` 报打不开 | `tts.runtime` 路径含中文字符 | 给 IndexTTS-2 目录建立纯 ASCII 路径的 Junction 联接并在 `project.json` 中使用该路径 |
| 改了台词但播出来还是旧声音 | 缓存键、是否忘记重跑 `preflight` / `master` / `deliver` | 修改 `final_plan.json` 后须按序跑 `preflight` → `render`（自动只重渲改动单元）→ `master` → `deliver` |
| WAV 峰值正常，但 MP3 真峰值超标 | MP3 有损编码的采样间过冲（intersample peak） | `localizer.py master` 已内置三档真峰值余量（`-3.0 / -3.7 / -4.5`）与解码后复测校准，切勿直接裸转 MP3 |
| 字幕或章节时间越到后面越偏 | 混用了英文原音频时间戳与中文成品时间戳 | `delivery.py` 严格以最终母带 `timing.json` 为唯一时钟源；改停顿后重新 `master` + `deliver` 即可（无需重跑 TTS） |
| 进程崩溃/断电导致中断 | `output/render/manifest.journal.jsonl` 是否有截断尾行 | 直接重新运行 `python localizer.py render --episode <slug>`，`recover_uncommitted()` 会自动隔离半成品并从断点续跑 |

## 三个实战总结

1. **听感自然靠“语义完整 + 独立口语审校”，不是靠调参微调**：把译文润色成真人口语、保证单意群完整，比反复折腾采样参数收益大一个数量级。
2. **WAV 体检是高效的“雷达”，不是听感终审**：`localizer.py qa` 能自动把几百条里的静音洞、削波、截尾和语速异常挑出来，让你只需花 3 分钟精准抽听最可疑的 5–10 条。
3. **词典反哺越做越省心**：系列播客把高频人名、地名、多音字持续沉淀进共享 `glossary.json`，往往第 1 辑调稳之后，后面几十期几乎零返修。
