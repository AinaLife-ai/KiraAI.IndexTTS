# KiraAI.IndexTTS

基于 **IndexTTS-2.5** 的本地语音克隆合成引擎插件，为 [KiraAI](https://github.com/xxynet/KiraAI) 提供高质量语音能力：

- 注册自定义 `<indextts>` 标签：直接用 IndexTTS 合成语音
- **接管官方 `<record>` 标签**：`record_mode` 三档切换
  - `auto`（默认）：优先 IndexTTS，失败自动回退官方 TTS
  - `indextts`：只用 IndexTTS
  - `official`：直接走官方 TTS（等于不接管）
- 支持中/英/日/西/阿五语、情感克隆（参考音频/情感向量）、语速控制
- 模型常驻子进程，首次加载后响应快；合成结果带缓存
- BF16 半精度，8G 显存可跑

## 环境要求

- KiraAI >= 2.29.0
- 本地已部署 [index-tts 官方仓库](https://github.com/index-tts/index-tts)（IndexTTS-2.5 分支）
  - `uv sync` 安装依赖
  - 下载 2.5 模型放入 `checkpoints/`（含 `config.yaml`）
- 显卡建议 8G 显存以上（BF16 模式）

## 安装

### 方式一：GitHub 下载 ZIP

1. 打开仓库 [AinaLife-ai/KiraAI.IndexTTS](https://github.com/AinaLife-ai/KiraAI.IndexTTS)，点绿色 **Code** 按钮 → **Download ZIP**
2. 解压后把整个文件夹（含 `manifest.json`、`main.py`、`schema.json`）放入 KiraAI 的 `data/plugins/` 目录，目录名改为 `kira-index-tts`
3. 重启 KiraAI 或 WebUI 重载插件，在插件管理里启用

### 方式二：Git 克隆

```bash
cd data/plugins
git clone https://github.com/AinaLife-ai/KiraAI.IndexTTS.git kira-index-tts
```

重启 KiraAI 或 WebUI 重载插件。

## 配置

在 WebUI 插件配置页（或 `data/config/plugins/kira-index-tts.json`）填写：

| 配置项 | 说明 | 默认 |
| --- | --- | --- |
| `repo_path` | index-tts 官方仓库目录（必填） | 空 |
| `python_exe` | 自定义 python 路径，留空自动找仓库 `.venv` | 空 |
| `model_dir` | 模型目录名 | `checkpoints` |
| `voice_audio` | 音色参考 wav 绝对路径，留空用仓库 `examples` 示例音色 | 空 |
| `language` | 默认语言 ZH/EN/JA/ES/AR | `ZH` |
| `emotion_audio` | 情感参考音频（可选） | 空 |
| `emotion_vector` | 情感向量（8 数值逗号分隔） | 空 |
| `emo_alpha` | 情感强度 0.0~1.0 | `0.6` |
| `duration_factor` | 语速 0.5~2.0 | `1.0` |
| `use_bf16` | BF16 低显存模式 | `true` |
| `preload` | 启动预热模型 | `true` |
| `record_mode` | record 标签模式 auto/indextts/official | `auto` |
| `timeout` | 合成超时（秒） | `300` |

## 使用

AI 输出 `<record>要朗读的文本</record>` 即自动走 IndexTTS（按 `record_mode`）。

也可用自定义标签，属性更灵活：

```xml
<indextts lang="JA">こんにちは、愛奈麗です</indextts>
<indextts emo_vector="0,0,0.8,0,0,0,0,0" duration_factor="0.9">这句话带点悲伤情绪、语速稍快</indextts>
```

支持属性：`lang`（ZH/EN/JA/ES/AR）、`voice`（临时换音色 wav 路径）、`emo_audio`（情感参考音频）、`emo_vector`（8 情感数值）、`emo_alpha`（情感强度）、`duration_factor`（语速）。

## 原理

插件启动一个常驻子进程（仓库 `.venv` 内的 python），通过 stdin/stdout JSON 行协议通信，模型只加载一次；合成 wav 缓存在 KiraAI `data/temp` 下，相同文本+参数直接命中缓存。标签注册使用 `@register.tag`，KiraAI 会在每次请求时将其注入标签集，同名 `record` 自然覆盖内置实现。

## 常见问题

- **启动日志报 "repo_path 未配置"**：插件配置里填写 index-tts 仓库绝对路径
- **报 "config.yaml not found"**：模型未下载或 `model_dir` 不对
- **报 "IndexTTS not initialized"**：初始化失败，看子进程 stderr 日志
- **想完全用官方 TTS**：`record_mode` 设为 `official`，或直接禁用本插件

## License

MIT
