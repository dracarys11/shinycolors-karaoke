# ShinyColors Karaoke

用本地工作台制作日中双语字幕。选中一句对白，就能循环听原声、对照转写、改译文、拖动时间轴，再把修改导出为日文在上、中文在下的字幕。多人同场时，可以先保留「待归属」，等有可靠证据再确认说话人。

[快速上手](#快速上手) · [听校操作](#听校操作) · [导出字幕](#导出字幕) · [快速转写与制稿](#快速转写与制稿) · [模型翻译](#模型翻译) · [精细对轴](#精细对轴) · [声纹与分人字幕](#声纹与分人字幕)

[![Studio 实际运行画面。顶部显示波形和字幕区间，左侧是发言队列，右侧可编辑日文、中文和时间并核对证据](docs/images/studio.png)](docs/images/studio.png)

*点击查看原图。截图来自公开版 Studio，使用六句原创对白和本地生成的提示音。人物按钮和 Faster-Whisper 标签来自界面模板及示例字段，演示没有识别真人或调用转写模型。*

## 快速上手

**只想试界面？** 准备 Python 3.11 或更新版本、Node.js 22、FFmpeg 和 FFprobe。下面以 macOS 和 Chrome 为例。示例无需模型、账号或原片。请保留仓库里的 `tests/`，示例复用了其中的离线数据构造函数。

```sh
git clone https://github.com/dracarys11/shinycolors-karaoke.git
cd shinycolors-karaoke
python3 --version
node --version
ffmpeg -version
ffprobe -version

python3 -B examples/studio_demo.py ../studio-demo
python3 -B config/serve_editorial_delivery.py --run-dir ../studio-demo/run --port 19487 --studio
```

保持终端运行，打开 [Studio 本地页面](http://127.0.0.1:19487/review.html)。看到 **6 句、2 个窗口** 就可以开始。第一窗显示 5 句，点左侧的窗口 2 查看最后一句。音频共 24 秒，首句从音频第 0.4 秒开始。

- **下次继续**时只运行最后一条命令。生成器要求使用新目录，以免覆盖进度。
- **停止服务**时回到终端按 `Ctrl+C`。若端口被占用，换一个端口并同步修改浏览器地址。
- **已有工作台**时把 `--run-dir` 指向包含 `workbench/` 的上一级目录。不要直接双击 HTML，页面需要本地服务加载音频、波形和进度。

## 听校操作

### 第一次练习

1. 示例包含六句原创日中对话与合成提示音，不含真人语音；在左侧列表选中 #001，点击「听本句」与「循环本句」试听当前句。
2. 在右侧「中文译文」栏中，将“今天我们走到哪儿呢？”修改为“今天走到哪儿呢？”。
3. 在「结束」区点击一次 +50ms，原片结束时间会从 00:16:43.600 变为 00:16:43.650。
4. 确认修改后点击「保存草稿」，再通过「导出进度」备份 JSON 文件。
5. 全程保持「待归属」状态且不勾选核对项，因为示例仅使用合成提示音而无真人语音，不能据此确认真人身份。

刷新页面后，检查右侧标题行的时长是否由 **3.20s** 变为 **3.25s**。下方的原始参考时间仍为 43.600，这样可以对照修改前的边界。

[![保存并重新打开后的 Studio，第一句已改为今天走到哪儿呢，结束时间为 00:16:43.650，身份仍待核](docs/images/edited.png)](docs/images/edited.png)

### 从听一句到核完一段

| 要做的事 | 在界面上怎么操作 | 检查什么 |
| --- | --- | --- |
| 找到疑点 | 在左侧切换「正文争议」「身份待核」「时间疑点」，或输入原句号后点「定位」 | 筛选结果可重叠，一句可能有多个待核项 |
| 听清上下文 | 先「听全窗」，再「听本句」。遇到抢话可降到 0.75×，或在波形空白处拖选小段试听 | 句首有没有漏音，句尾有没有带入下一个人的声音 |
| 修正断句 | 拖字幕块两端调整边界，拖中部整体平移。用「聚焦本句」放大，再用 10 或 50 毫秒按钮微调 | 播放「尾端 0.3s」，再衔接下一句试听 |
| 处理漏句或长句 | 用「新增发言」「拆分当前」或「合并…」。结构调整前先备份进度 | 日中两行是否仍一一对应，重叠对白有没有被吞掉 |
| 对照模型 | 在「多模型核对」里听对应片段，查看原文和依据。可保留现稿、人工改写、标为待回听或复审退回 | 多个候选一致也可能同时漏掉短回应 |
| 确认说话人 | 选择人物后单独点「接受人物身份」。无法判断时保留「待归属」 | 角色按钮是备选项，声纹分数只作参考 |
| 保存和提交 | 日常编辑点「保存草稿」。实际核对完成后再勾选相应项目，点「提交文本/时间核对」 | 人物、文本、时间各自记录。保存草稿不会增加人工确认数 |

**时间读法**　示例把音频零点映射到原片第 1000 秒。首句起点为 1000.400 秒，即 00:16:40.400。左上角的 Day1 时段是模板固定文字，请以波形时钟、窗口范围和编辑框里的原片绝对时间为准。

<details>
<summary>常用快捷键（先把焦点移出文本框）</summary>

| 按键 | 操作 |
| --- | --- |
| 空格、P、L | 播放或暂停、听本句、循环本句 |
| `[`、W | 听尾端 0.3 秒、听当前 20 秒窗口 |
| J、K | 下一处、上一处待核 |
| 1、2、3、0 | 选择人物或设为待归属 |
| Shift+A | 确认当前人物身份 |
| +、− | 放大、缩小时间轴 |
| Cmd/Ctrl+S、Cmd/Ctrl+Z | 保存草稿、撤销结构或调轴操作 |

点右上角「?」可以在页面中查看快捷键。

</details>

## 导出字幕

> **公开版请使用下面的命令导出。** 顶部「保存并导出 SRT / ASS」依赖未随仓库提供的生产脚本。右上角「导出进度」下载的是 JSON 备份。命令行导出会启动独立的无头 Chrome，把进度加载到同一份工作台后生成字幕。

完成上面的练习并保存草稿后，在仓库根目录另开终端执行：

```sh
python3 -B config/run_headless_draft_export.py \
  --bundle ../studio-demo/run/workbench \
  --progress ../studio-demo/run/progress/speaker_review_progress.json \
  --out ../studio-demo/export
```

还没编辑时可省略 `--progress` 整行，得到初始稿。也可以传入「导出进度」下载的同源 JSON。默认使用 macOS 的 Google Chrome，其他安装位置可通过 `CHROME_BIN` 指定浏览器可执行文件。

| 输出文件 | 用途 |
| --- | --- |
| `draft.srt` | 播放器加载的双语纯文本字幕 |
| `draft.ass` | 按人物样式输出的中文稿。示例中只有中文，双语 ASS 请按下方步骤另存 |
| `draft_progress.json` | 本次导出的工作进度 |
| `export_result.json` | 查看导入状态、条数和人工确认数 |

练习完成后，打开 `draft.srt`，第一条应为：

```srt
1
00:16:40,400 --> 00:16:43,650
今日はどこまで歩きましょうか。
今天走到哪儿呢？
```

**要日上中下的双语 ASS**，用 [样式转换器](config/srt_to_ass.py) 从刚刚导出的 SRT 生成另一份文件。它使用 [默认样式](config/subtitle_style_default.json) 的 JP 和 CN 两套字体，时间精度为百分之一秒。可修改字体名以匹配本机安装的字体。转换时使用语言样式，不继承工作台 ASS 的人物配色。

```sh
python3 config/srt_to_ass.py ../studio-demo/export/draft.srt ../studio-demo/export/bilingual.ass
```

这里保留了原片时间。若直接把 SRT 加载到 24 秒的示例音频上，播放器不会在第 0.4 秒显示字幕。制作切片版时需要把所有起止时间减去切片在原片中的起点。

## 快速转写与制稿

**从已有资料开始。** [示例生成器](examples/studio_demo.py) 同时写出了可阅读的输入文件。换用自己的素材时，先在仓库外另建目录，保留原始数据。

| 输入 | 内容与单位 |
| --- | --- |
| `review_base.json` | `events` 中每句提供唯一 `id`、原片毫秒 `start_ms/end_ms`、日文 `ja` 和已有中文 `zh`。这是带时间的锚点 |
| `fast_ja/manifest.json` | 分片编号、起止秒数、来源偏移和重叠长度 |
| `fast_ja/transcript.json` | 按顺序排列的日文发言及来源分片。分片时间不能直接视为逐句时间 |
| `fast_ja/summary_receipt.json` | 转写状态和分片接缝记录 |
| `tones.wav` | 示例使用 16 kHz 单声道 PCM。真实使用时换成与上述时间范围对应的音频 |

### 先用本地数据重建一次

```sh
python3 -B config/production_fast_draft.py \
  --review-base ../studio-demo/review_base.json \
  --fast-ja-dir ../studio-demo/fast_ja \
  --audio ../studio-demo/tones.wav \
  --origin-ms 1000000 --end-ms 1024000 \
  --out-dir ../studio-demo/rebuilt --run-id rebuild
```

[Fast 制稿](config/production_fast_draft.py) 把无逐句时间的日文匹配到锚点，复用原译或模型更新，缺译会留下待补标记。它本身不调用翻译模型。输出包括 `draft_ja.srt`、`draft_zh.srt`、`draft_bilingual.srt`、`draft_cues.json`、`draft_risks.json` 和 `workbench/`。只需要文件时加 `--no-page`。重建后请检查接缝、短回应和未匹配的发言。

### 用自己的音频生成 Fast-JA

先用示例检查分片流程。以下命令只探测和切分音频，生成任务清单，不请求模型。

```sh
python3 -B config/run_agy_transcription.py --mode fast-ja \
  --audio ../studio-demo/tones.wav --source-start 1000 \
  --out-dir ../studio-demo/plan --dry-run
```

真实听写需要已配置的 `agy` CLI。把音频换成有权处理的真人录音，另选输出目录，设置原片起点后移除 `--dry-run`。完整录音从 0 秒开始。默认每片 65 秒，相邻重叠 10 秒，可通过 `--chunk-duration` 和 `--overlap` 调整。检查完成状态和待确认接缝，再把结果作为 `--fast-ja-dir`。只有录音时还要准备带时间的转写锚点，可参考 [本地 ASR 脚本](config/run_m2_local_asr.py)。

## 模型翻译

[字幕编辑器](config/subtitle_editorial_agent.py) 先根据转写证据修订日文，再结合上下文翻译或校订中文。已有完整译文时可以跳过这一步。

1. 准备正式的审核底稿及对应证据。除事件外，底稿需提供 `source_id`、`input_audio_sha256` 或 `audio_sha256`、`source_start_ms` 和 `source_end_ms`。上面的离线示例没有外发授权。
2. 新调用依赖已登录的 Codex CLI，以及本地 `config/qa_agent_authorizations.json` 中已授权的 `scopes`。程序检查 `enabled`、`provider=openai_text`、`purpose=subtitle_editorial`、录音标识、音频哈希和时间覆盖范围。请勿上传授权文件。
3. 下列路径是占位示例。运行前确认可向外部模型发送相应字幕文本，并检查费用。默认关闭联网检索。

```sh
python3 config/subtitle_editorial_agent.py \
  --review-base ../job/review_base.json --evidence-dir ../job/evidence \
  --agy-scribe-transcript ../job/fast_ja/transcript.json \
  --out ../job/editorial
```

查看 `candidate_revised.srt` 和 `editorial_result.json`。检查 `machine_updates` 与待处理问题，再给 Fast 制稿命令添加 `--translation-updates ../job/editorial/editorial_result.json`。有匹配的历史请求时可用 `--reuse-editorial-run` 指向原来的 `editorial_run/`，输入或检索策略不一致时会拒绝复用。

## 精细对轴

[WhisperX 对轴工具](projects/alignment_benchmark_01/shadow_align.py) 根据已有粗轴裁切局部音频，检查日文字符时间和窗口边缘，输出建议供听校。原始字幕保持不变。

先安装 NumPy，检查脚本里的 FFmpeg 和 FFprobe 路径。当前默认使用 `/opt/homebrew/bin/`。从仓库根目录运行：

```sh
python3 projects/alignment_benchmark_01/shadow_align.py \
  --input examples/shadow.json --output ../studio-demo/check/result.json \
  --fake-aligner
```

[输入示例](examples/shadow.json) 里，`audio_origin_ms` 是音频零点在原片的位置，`crop_*` 是带余量的裁切窗口，`coarse_*` 是待修正的句子范围。三者都用原片毫秒。脚本会自行减去音频起点，避免重复换算。

- `--fake-aligner` 只验证数据格式与计算流程。真实对轴需安装 WhisperX、准备日语对齐模型、换成匹配的日语音频并移除此参数。更换素材请换输出目录，避免同名事件复用旧切片。
- `ACCEPT_CANDIDATE` 可查看 `suggestion` 和前后偏移量。`ALIGNMENT_NEEDS_REVIEW` 需要回听。`WINDOW_EDGE_FALLBACK` 先扩大窗口再试。`UNALIGNABLE` 或 `ERROR` 查看 `status_reasons`。
- 在 Studio 中对照原声调整起止位置。模拟通过不能证明真实对轴精度。

## 声纹与分人字幕

### 用人工标注建立参考声纹

[声纹脚本](config/build_human_labeled_voiceprints.py) 依赖 NumPy、PyTorch、torchaudio、3D-Speaker 源码和匹配的 ERes2NetV2 权重。只用已获许可、单人清晰发声的片段。脚本要做留一验证，至少准备两位说话人，每人至少两个不同样本，每段默认不少于 3 秒。

下面只示范 `labels.json` 中的一项。补齐其余样本后再运行。时间单位为**所给音频内的秒数**，每条 `cue_id` 必须唯一。

```json
{"cues":[{"cue_id":"a01","person_id":"A","name":"说话人 A","identity_source":"人工标注","use_for_prototype":true,"start_seconds":2.0,"end_seconds":6.5}]}
```

```sh
python3 config/build_human_labeled_voiceprints.py \
  --manifest ../job/labels.json --source-audio ../job/recording.wav \
  --checkpoint ../models/eres2netv2.ckpt --model-repo ../models/3D-Speaker \
  --output-dir ../job/private-voiceprints
```

`samples/` 保存切片和 192 维向量，`profiles/` 保存各人的参考向量。用 `voiceprint_benchmark.json` 检查同人、异人余弦分数分布和留一验证结果。混响、笑声和叠话可能误导匹配。请将切片、标签和向量保存在本地，保留不确定结果。

### 从 Fast 到 HQ

[HQ 工作流](config/hq_speaker_pass.py) 还需要原视频、片段范围、Fast 字幕、人物映射、参考声纹、重叠检测配置和 ASS 样式等项目输入。公开仓库未提供生产清单和原始素材。可先执行 `python3 config/hq_speaker_pass.py --help`，再用各子命令的 `--help` 查看参数。

| 阶段 | 操作 |
| --- | --- |
| `evidence` | 用清单中的声纹参考和重叠检测配置收集证据 |
| `build` | 结合人物映射和已有判断生成分人 ASS，区分原片轴和观看轴 |
| `render` | 根据片段范围合成观看视频。首次可用 `--smoke-seconds` 做短片验证 |
| `review` | 用 `--at` 指定抽查位置，重点查看多人重叠和字幕遮挡 |
| `verify`、`readback` | 核验产物并回读交付目录。人工观看结论需要实际观看后再记录 |

## 排查与测试

| 遇到的问题 | 先检查 |
| --- | --- |
| 页面打不开或找不到波形 | 服务是否仍在前台运行，目录下是否有 `workbench/review_audio.wav` 和 `peaks.json` |
| 进度来源不匹配 | 使用当时的工作台和配套 JSON。重建后的工作台可能有不同的来源标识 |
| 导出后仍是旧译文 | 检查是否保存草稿、是否传入正确的 `--progress`，再查看导入状态 |
| 时间整体偏移 | 检查起点是秒还是毫秒，确认没有把原片偏移加两次 |
| 缺少模型或生产文件 | 先跑离线示例。外部模型、生产素材、授权配置和部分实验基准需另备 |

```sh
python3 -B -m unittest discover -s tests -v
python3 -IB projects/alignment_benchmark_01/tests/test_time_coords.py
python3 -IB projects/alignment_benchmark_01/tests/test_shadow_gate.py
```

完整测试还需 NumPy、PyTorch 等可选依赖。声纹对照测试在缺少权重或参考数据时跳过。公开示例覆盖生成工作台、编辑、保存和草稿导出，不评估真实语音识别率或翻译质量。

ERes2NetV2 参考 3D-Speaker 的 ERes2NetV2 和 AFF，包含本地前向计算修订。相关条款见 [Apache 2.0](Apache-2.0.txt)。
