# 安装与快速上手指南

本指南带你按三档路径上手：**零显卡 1 分钟体验** → **15 分钟做出第一段真实中文配音** → **多集无人值守量产**。

---

## 一、基础环境要求

- **Python**：`3.11` 或 `3.12`（核心流水线、测试、波形 QA 和 Mock 演示仅依赖 Python 标准库）。
- **FFmpeg / FFprobe**：用于音频解码校验、EBU R128 两遍母带与 MP3 编码。安装后确认在终端可直接执行：
  ```shell
  ffmpeg -version
  ffprobe -version
  ```
- **GPU（仅真实语音生成推荐）**：8GB 及以上 NVIDIA CUDA 显卡（已在 8GB RTX 5060 Laptop 上完成 48 期长播客验证）。

随时运行一键体检确认本机状态：

```shell
python localizer.py doctor
```

---

## 二、准备项目配置文件

复制根目录的配置模板为 `project.json`（已加入 `.gitignore`，不会被误提交）：

```shell
cp project.example.json project.json
```

关键字段说明：

```json
{
  "podcast_name": "你的播客栏目名",
  "workspace": "./work",
  "glossary_path": "./glossary.example.json",
  "speakers": {
    "A": "./work/voices/host_a_15s.wav",
    "B": "./work/voices/host_b_15s.wav"
  },
  "asr": {
    "model": "large-v3-turbo",
    "device": "cuda",
    "compute_type": "float16",
    "language": "en",
    "python": ""
  },
  "tts": {
    "runtime": "./path/to/index-tts",
    "python": "",
    "mode": "grouped_fast",
    "offline": false,
    "low_priority": true
  }
}
```

### 关于参考音色（`speakers`）
- 建议为每位主持人截取 **10–15 秒** 干净、无背景音乐、单声道 16-bit PCM WAV 的参考音频（IndexTTS-2 实际截取前 15 秒，更长不会带来收益）。
- 支持任意数量声线：单人独白只需配 `"A"`；多人/嘉宾节目可配置 `"A"`、`"B"`、`"C"`，也可以临时把某期专属嘉宾音频放到 `episodes/<slug>/voice_references/guest_C.wav`（自动注册为声线 `C`）。

---

## 三、安装真实模型后端（推荐分 venv 隔离）

为了避免 `faster-whisper` 与 `IndexTTS-2` 的依赖版本打架，V2 支持在 `project.json` 里分别填写 `asr.python` 和 `tts.python`。留空时默认使用当前 Python 环境；填了独立 venv 的解释器路径后，`localizer.py` 会自动拉起对应子进程执行。

### 1. 本地转写：`faster-whisper`

```shell
pip install faster-whisper
```

- `asr.model` 可填模型名（如 `large-v3-turbo`，首次运行自动下载）或本地已下载的模型目录路径。
- 如果没有 CUDA 显卡，可将 `asr.device` 设为 `"cpu"`、`asr.compute_type` 设为 `"int8"`。

### 2. 本地语音克隆：`IndexTTS-2`

按官方仓库 [index-tts/index-tts](https://github.com/index-tts/index-tts) 克隆并安装好其独立虚拟环境与 `checkpoints/` 权重后，把 `tts.runtime` 指向该仓库根目录，把 `tts.python` 指向该虚拟环境的 `python` 可执行文件。

**V2 双模式兼容说明（原版 & 离线版通吃）：**
- **标准上游原版 IndexTTS-2**：`pipeline/core.py` 会通过 `inspect.signature(IndexTTS2.__init__)` 自动识别构造参数，直接按上游原版接口启动，无需打私有补丁。
- **离线 `aux_paths` 扩展版**：如果你的本地 IndexTTS-2 扩展了 `aux_paths` 参数且在 `checkpoints/hf_cache/` 下预置了 `w2v-bert-2.0`、`semantic_codec_model.safetensors`、`campplus_cn_common.bin`、`bigvgan`，只需在 `project.json` 中把 `"offline": true`，即可 100% 离线运行、不访问网络。

> **Windows 中文路径提示**：如果系统路径含中文字符导致 SentencePiece 无法打开 `bpe.model`，可为 `index-tts` 目录建一个纯 ASCII 路径的目录联接（Junction），并在 `tts.runtime` 中填写该 ASCII 路径。

---

## 四、跑通第一期真实节目的完整步骤

```shell
# 1. 初始化单集并复制原音频
python localizer.py init --episode ep001 --audio path/to/podcast.mp3 --number 001 --title "第一期标题"

# 2. 词级英文转写（产出 asr/transcript.json 与 .srt）
python localizer.py asr --episode ep001

# 3. 翻译与审校（交给装有本仓库 Skill 的 AI Agent，或手工产出 engine/final_plan.json）
#    同时可在 editorial/ 补充 metadata.json、chapters.json、prose.json

# 4. 真实 BPE 预检与专名边界冻结（<= 120 tokens/意群）
python localizer.py preflight --episode ep001

# 5. 先渲染前 5 句试听音色与节奏（支持随时中断和断点续跑）
python localizer.py render --episode ep001 --limit 5

# 6. 满意后渲染整期（自动复用前 5 句缓存）
python localizer.py render --episode ep001

# 7. 自动波形体检（快速找出静音洞、削波、截尾、语速异常单元）
python localizer.py qa --episode ep001

# 8. 如有单句不满意，只返修那一句（不重跑整期）
python localizer.py render --episode ep001 --only-id u012 --force

# 9. 两遍 EBU R128 母带处理（-16 LUFS / <= -1.1 dBTP）
python localizer.py master --episode ep001

# 10. 最终封装与交付（输出到 work/deliveries/<期号 标题>/）
python localizer.py deliver --episode ep001
```

如果有多期节目并行推进，完成前几期的 `init` 与翻译后，直接运行后台单卡队列守护即可无人值守顺序消化：

```shell
python localizer.py daemon --interval 10
```
