# 第三方与来源

本次公开提取的是项目自身编写的包装器、检查器、测试和文档；没有把上游模型源码或权重复制到仓库。

- [IndexTTS](https://github.com/index-tts/index-tts)：可选语音生成后端。当前适配器依赖本地IndexTTS-2扩展接口`aux_paths`，不是上游所有版本通用接口。
- [WhisperX](https://github.com/m-bain/whisperX)：转录/对齐/分人架构参考，未作为当前公开自动流水线集成。
- [VideoLingo](https://github.com/Huanshere/VideoLingo)：分段、术语、翻译与输出分层参考，未复制实现。
- [SoniTranslate](https://github.com/R3gm/SoniTranslate)：配音工具模块组织参考，未复制实现。
- [Prefect](https://github.com/PrefectHQ/prefect)：缓存、任务级重试和持久状态参考；本项目不依赖Prefect或其云服务。
- [FFmpeg](https://ffmpeg.org/)：用户另行安装的解码、编码和测量工具；不随仓库分发。

上游接口、依赖和模型条件以各项目实际版本为准。本仓库MIT许可不覆盖第三方软件、模型或节目素材。
