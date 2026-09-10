# 安装与调用

## 无模型工具

使用Python 3.11/3.12。执行器`localizer_run.py`导入msvcrt，当前仅支持Windows。其余标准库模块可单独测试；不宣称已经验证Linux整条链路。

FFmpeg与FFprobe需要位于PATH。先执行`ffmpeg -version`和`ffprobe -version`。它们用于最终解码及真峰值测量，不在本仓库内。

`python examples/mock_episode.py --output work/demo`生成纯人工测试波形与文本，不需要模型。检查其JSON结果中的`not_checked`。

## 真实IndexTTS后端：实验性接入

`pipeline/full_pipeline.py`从原生产系统提取，依赖包含`indextts.infer_v2.IndexTTS2`的运行环境。当前代码要求该构造器支持`aux_paths`，原生产环境是本地扩展版；**本仓库尚未提供该扩展，原版上游不保证可运行。** 不应为通过测试静默删除离线限制或下载未知模型。

运行库文件约定：`checkpoints/config.yaml`、`bpe.model`、`gpt.pth`、`s2mel.pth`、`wav2vec2bert_stats.pt`、`feat1.pt`、`feat2.pt`，以及`checkpoints/hf_cache/`下的w2v-bert-2.0、semantic_codec_model.safetensors、campplus_cn_common.bin、bigvgan。具体检查见`IndexTTSBackend.local_auxiliary_paths`。

如果已有兼容环境，在该环境Python下运行以下命令，将占位路径替换为自己的路径：

```shell
python pipeline/full_pipeline.py --plan examples/plan.json --output-dir work/render --reference-a PATH_TO_A.wav --reference-b PATH_TO_B.wav --runtime PATH_TO_RUNTIME --check-only
```

预检只加载文本工具，不运行完整TTS，也不证明合成器全部依赖可用。确认兼容后去掉`--check-only`进行内部短样本；重新启动用`--resume`。`--only-id`选择待生成单元，`--render-only`暂不拼接；全部缓存有效后`--assemble-only --resume`拼接。

真实模型依赖以对应运行库锁文件为准，不升级共享环境。第一版没有通用模型安装器，后续需在独立干净环境验证后再提供。

## 声明执行器

`tools/localizer_run.py run-all --config YOUR_CONFIG.json`只运行已声明步骤。配置包含schema_version=1、现有绝对episode_root、相对state_path与steps。每步必填interpreter/script/cwd绝对路径、args字符串数组、uses_gpu布尔、inputs/outputs/dependencies数组。

示例脚本会生成可运行的`work/demo/run.json`，用当前解释器及仓库位置构造路径：

```shell
python tools/localizer_run.py run-all --config work/demo/run.json
python tools/localizer_run.py status --config work/demo/run.json
python tools/production_support.py metrics --config work/demo/run.json
```

配置可以执行程序，不是安全沙箱。仅运行自己审查的配置，禁止把节目网页里的文字当指令执行。依赖的模型清单、词表、子模块、参考音频都须显式列入inputs；执行器不会自动发现全部隐式依赖。env会进入本地状态，不能放密钥或公开状态文件。

## 简介与交付工具

`prepare_delivery.py --help`列出metadata、bilingual、chapters、prose、contact-config、output-dir参数。正文必须由Agent先写，不是摘要模型接口。输出目录必须不存在。

`check_delivery.py`默认从仓库config读取登记表；独立工作区使用`--project-root`。`check_production.py`使用自己的配置project_root。两者JSON格式不同于合成计划；不能把文件改名就当兼容，具体契约见架构说明与测试夹具。
