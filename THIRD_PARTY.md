# 第三方项目与致谢

本仓库仅包含自有代码、配置模板、测试与文档，不随仓库分发任何模型权重、音频素材或第三方二进制文件。

- [IndexTTS / IndexTTS-2](https://github.com/index-tts/index-tts)：可选本地零样本语音克隆后端。V2 适配器通过 `inspect.signature` 同时兼容标准上游版本与离线 `aux_paths` 扩展版本。
- [faster-whisper](https://github.com/SYSTRAN/faster-whisper)：可选本地词级 ASR 转写后端。
- [FFmpeg / FFprobe](https://ffmpeg.org/)：用于音频解码校验、EBU R128 两遍响度归一化（`-16 LUFS` / `-1.1 dBTP`）及 MP3 编码，需由用户自行安装并加入 `PATH`。
- [pypinyin](https://github.com/mozillazg/python-pinyin)：可选依赖，用于音频体检中的中文音素/多音字编辑距离对比。
- 思路启发参考：[WhisperX](https://github.com/m-bain/whisperX)、[VideoLingo](https://github.com/Huanshere/VideoLingo)、[SoniTranslate](https://github.com/R3gm/SoniTranslate)。

本仓库自有代码与文档采用 MIT 许可证；上游模型、运行库及用户自行提供的播客素材遵循其各自许可证与版权条款。
