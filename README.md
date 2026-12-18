# ShinyColors Karaoke

日中双语字幕工具源码选集。可从日语转写、词级时间戳和已有译文生成双语草稿，再在本地 Studio 里听校、调整时间和导出字幕。

| 环节 | 源码入口 | 使用范围 |
| --- | --- | --- |
| 快速听写 | config/run_agy_transcription.py、config/agy_audio_pipeline.py | Fast-JA 分片、重叠去重和接缝检查 |
| 快速制稿 | config/production_fast_draft.py | 用词轴锚点对齐日文，离线复用已有中文。缺译保留标记 |
| 模型翻译 | config/subtitle_editorial_agent.py | 通过 Codex CLI 校订日文、翻译中文，可复用已有结果 |
| 精细对轴 | projects/alignment_benchmark_01/shadow_align.py、shadow_gate.py | WhisperX 输出候选，检查裁切边界、异常时间和重叠 |
| 声纹与分人 | config/eres2netv2_runtime_v2.py、build_human_labeled_voiceprints.py、speaker_shadow_eval.py、hq_speaker_pass.py | 提取特征、评估候选、合成分人字幕。模型预测需要人工核实 |
| 听校与导出 | config/review_ui/studio、config/serve_editorial_delivery.py | 本地试听、波形调整、编辑、保存和导出 |

## 本地检查

建议使用 Python 3.11–3.13、Node.js、FFmpeg 和 FFprobe。声纹模块按需安装 NumPy、PyTorch、torchaudio、3D-Speaker 和 ModelScope，精细对轴需要单独配置 WhisperX。模型权重由使用者自行准备。

```sh
python3 -B -m unittest discover -s tests -v
python3 -IB projects/alignment_benchmark_01/tests/test_time_coords.py
python3 -IB projects/alignment_benchmark_01/tests/test_shadow_gate.py
python3 config/production_fast_draft.py --help
python3 config/subtitle_editorial_agent.py --help
```

准备好包含 workbench 目录的本地运行包后，执行
`python3 config/serve_editorial_delivery.py --run-dir /path/to/run --port 19392 --studio`，访问 http://127.0.0.1:19392/review.html 。

本仓库不含原始媒体、实际字幕稿、声纹向量、人工审核记录、模型权重或服务凭据。部分实验脚本保留原项目相对目录约定，需要自行提供对应输入。测试仅包含可拆分的离线用例，声纹参考对比缺少权重或参考数据时跳过。使用外部模型前请检查发送内容和服务费用，只处理有权使用的素材。

ERes2NetV2 实现参考 3D-Speaker 的 ERes2NetV2 和 AFF，包含本地前向计算修订。相关 Apache 2.0 条款见 [Apache-2.0.txt](Apache-2.0.txt)。
