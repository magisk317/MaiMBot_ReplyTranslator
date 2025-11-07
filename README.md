# MaiMBot 即时翻译助手

> 让「翻译一下」成为一条真正的快捷指令。

该插件会拦截群聊或私聊中的“翻译”请求，自动读取被引用的原文（或命令后跟随的文本），并调用自定义翻译接口或 MaiMBot 内置模型输出译文。无论是 `翻译 --en-US`、`翻译成日语` 还是自然语言“请帮我翻译为英语”，都能即时响应。

## 功能亮点
- **多种触发方式**：支持命令关键词、自然语言别名、@机器人等组合，配置灵活。
- **引用感知**：优先翻译 `[CQ:reply]`/@ 的原文，找不到时自动回落到命令后的文本。
- **多模型容错**：`translation.custom_api.models` 可配置多个模型名，依次尝试，全部失败后回退到 `llm_api`。
- **相同语言友好提示**：当源语言与目标语言一致，会使用配置好的模板（如“原文奉上”）直接返回。
- **附加指令拦截**：对“翻译完顺便生成代码”之类附加请求自动截断，确保插件只做翻译。
- **调试可控**：`plugin.debug_logging` 为 true 时输出详细解析日志（写入 DEBUG 文件，不污染控制台）。

## 项目结构
```
MaiMBot_ReplyTranslator/
├── LICENSE                 # MIT 许可证
├── README.md               # 本文档
├── __init__.py             # 保持目录为 Python 包
├── _manifest.json          # 插件元数据
├── config.template.toml    # 配置模板，复制为 config.toml 使用
├── plugin.py               # 核心插件逻辑
├── requirements.txt        # Python 依赖（当前仅 httpx）
└── .gitignore              # 忽略实际配置、缓存等
```

## 使用步骤
1. **安装依赖**：在 MaiMBot 运行环境执行 `pip install -r requirements.txt`。
2. **创建配置**：`cp config.template.toml config.toml`，按需填写自定义接口、模型列表等。
3. **放置目录**：确保本仓库存放在 `data/MaiMBot/plugins/MaiMBot_ReplyTranslator`。
4. **启动/热重载**：重启 MaiMBot，或通过管理命令热更新插件。

## 关键配置说明
- `plugin.debug_logging`：是否输出调试日志（DEBUG 级别写入文件）。
- `translation.custom_api`：
  - `base_url`/`path`：OpenAI 兼容接口地址。
  - `models`：模型候选列表（按顺序尝试），可留空仅使用系统模型。
  - `system_prompt`、`temperature`、`max_tokens`：提示词与采样策略。
- `translation.same_language_responses`：源/目标语言相同情况下的回复模板，可使用 `{lang_name}`、`{source_text}`。
- `translation.language_aliases`：自然语言名称与 ISO 代码映射，决定“翻译成日语/英语”如何解析。
- `trigger.keywords`：需要监听的命令关键词数组。

请参考 `config.template.toml` 获取完整注释。

## 常见问题
- **调试信息太多？** 将 `plugin.debug_logging` 设为 `false`。即便为 true，DEBUG 日志也仅写入文件。
- **翻译失败？** 查看日志中最后一次的自定义接口错误，必要时精简或更换 `models` 列表。
- **命令未触发？** 确认消息中包含配置的关键词，或使用 `翻译成XX` 语法；同时确保机器人已被 @ 或引用。

## 许可
[MIT License](LICENSE) — 欢迎在遵循许可的前提下使用、修改、分发。
