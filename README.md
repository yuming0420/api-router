# api-router

Codex CLI 多提供商自动回退路由，[mimo2codex](https://github.com/7as0nch/mimo2codex) 伴侣项目。

## 可视化控制台

无需命令行，启动 Web 界面即可操作：

```powershell
python scripts/server.py --open
```

打开 http://127.0.0.1:8790，提供以下功能：

- **模型管理** — 查看所有提供商和模型，点击切换，测试连通性
- **API 密钥** — 可视化设置各提供商密钥
- **费用统计** — 预算追踪、各模型用量、调用记录
- **配置文件** — 在浏览器中直接编辑 config.toml

## 功能介绍

当某个 AI 提供商失败时（如 DeepSeek 无法识别图片、触发速率限制、上下文超长），
api-router 自动切换到下一个提供商：

```
用户向 DeepSeek 发送图片（仅支持文本）
  -> DeepSeek 返回 "unsupported image"
    -> api-router 检测到多模态错误
      -> 自动路由到 Kimi K2.7 Code（支持视觉）
        -> 任务完成
```

## 快速开始（命令行）

```powershell
# 1. 设置至少一个 API 密钥
$env:DEEPSEEK_API_KEY = "sk-xxx"
$env:SILICONFLOW_API_KEY = "sk-xxx"

# 2. 启动可视化控制台
python scripts/server.py --open

# 3. 或使用命令行
python scripts/router.py status
python scripts/router.py switch deepseek-v4-pro
python scripts/router.py test
```

## 命令一览

| 命令 | 说明 |
|------|------|
| `server.py --open` | 启动 Web 控制台 |
| `status` | 查看所有提供商、模型、密钥状态 |
| `test` | 测试 API 连通性 |
| `cost` | 费用统计和预算 |
| `switch <模型>` | 切换 Codex CLI 当前模型 |
| `chat "消息" -v` | 带自动回退的对话 |
| `codex-gen` | 生成 config.toml 配置片段 |
| `backup` / `restore` | 配置备份与恢复 |

## 支持的提供商

| 提供商 | 快捷名 | 模型 | 支持视觉 |
|--------|--------|------|---------|
| DeepSeek | ds | V4 Pro, V4 Flash | 否 |
| SiliconFlow 硅基流动 | sf | Qwen, Kimi, GLM, DeepSeek | Kimi: 是 |
| OpenRouter | or | Claude, Gemini | 是 |

## 自动回退链路

**文本任务：** DeepSeek V4 Pro → 硅基流动 Qwen3.5-397B → 硅基流动 DeepSeek V4 Flash

**多模态任务（图片/视频）：** 硅基流动 Kimi K2.7 Code → OpenRouter Gemini 2.5 Flash → OpenRouter Claude Sonnet

## 与 mimo2codex 的关系

mimo2codex 负责将 OpenAI Responses API 翻译为 Chat Completions（适配非 OpenAI 提供商）。
api-router 在其之上增加了多提供商自动回退能力。

## 环境要求

- Python 3.8+（仅使用标准库，无需 pip install）
- 至少设置一个 API 密钥

## 许可证

MIT