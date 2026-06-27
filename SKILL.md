---
name: api-router
description: Codex CLI 多提供商 API 自动回退路由，mimo2codex 伴侣项目。当用户需要切换 AI 提供商（DeepSeek、硅基流动、Qwen、Kimi、GLM 等）、处理某个模型失败的任务（DeepSeek 不支持图片/视频、速率限制、上下文超长）、追踪多个提供商的 API 费用、或管理多个 API 密钥时使用。触发场景包括模型切换、API 回退、提供商路由、费用追踪、多模态路由、或出现 "image not supported" 错误。
---

# api-router 控制台

Codex CLI 多提供商自动回退路由。[mimo2codex](https://github.com/7as0nch/mimo2codex) 伴侣项目。

## 可视化控制台

```bash
python scripts/server.py --open     # 浏览器打开 http://127.0.0.1:8790
python scripts/server.py --port 9000 # 自定义端口
```

控制台提供：
- **模型管理** — 查看所有提供商/模型，点击切换，测试连通性
- **API 密钥** — 可视化设置密钥
- **费用统计** — 预算追踪、各模型用量、调用记录
- **配置文件** — 在浏览器中编辑 config.toml

## 命令行

```bash
python scripts/router.py status                    # 查看所有提供商和模型
python scripts/router.py switch deepseek-v4-pro    # 切换模型
python scripts/router.py switch sf/Kimi-K2.7-Code  # 带提供商前缀切换
python scripts/router.py test                      # 测试连通性
python scripts/router.py cost                      # 费用统计
python scripts/router.py chat "你好" -v            # 带回退的对话
python scripts/router.py backup / restore          # 配置备份
python scripts/router.py codex-gen                 # 生成配置片段
```

## 回退机制

1. 检测消息是否包含图片/视频内容
2. 尝试默认提供商（DeepSeek V4 Pro）
3. 失败时分类错误类型（多模态 / 速率限制 / 上下文超长 / 未知）
4. 沿对应回退链路继续尝试
5. 每次尝试记录费用

## 回退链路

**文本任务：** DeepSeek V4 Pro → 硅基流动 Qwen3.5-397B → 硅基流动 DeepSeek V4 Flash

**多模态任务：** 硅基流动 Kimi K2.7 Code → OpenRouter Gemini 2.5 Flash → OpenRouter Claude Sonnet

## 提供商快捷名

| 前缀 | 提供商 | 密钥环境变量 |
|------|--------|-------------|
| ds | DeepSeek | DEEPSEEK_API_KEY |
| sf | 硅基流动 SiliconFlow | SILICONFLOW_API_KEY |
| or | OpenRouter | OPENROUTER_API_KEY |

## 模型速查

| 模型 | 适用场景 | 视觉 | 价格（元/百万Token） |
|------|---------|------|---------------------|
| deepseek-v4-pro | 日常编码 | 否 | 2.96/5.92 |
| deepseek-v4-flash | 简单任务 | 否 | 0.95/1.91 |
| Qwen3.5-397B | 推理 | 否 | 1.2/8.4 |
| Qwen3-Coder-30B | 经济编码 | 否 | 0.7/2.8 |
| Kimi-K2.7-Code | 图片/视频 | 是 | 6.5/27 |
| GLM-5.2 | 复杂推理 | 否 | 6/28 |
| Gemini 2.5 Flash | 平价视觉 | 是 | 2.04/17.05 |
| Claude Sonnet 4.6 | 旗舰品质 | 是 | 20.46/102.3 |

## 与 mimo2codex 集成

mimo2codex 处理单个提供商的 Responses→ChatCompletions 翻译。
api-router 在其之上添加多提供商自动回退。mimo2codex 运行在 localhost:8788 时，
对 api-router 而言就是一个普通的 OpenAI 兼容端点。

## 文件结构

```
scripts/server.py          Web 控制台
scripts/router.py          命令行工具
references/providers.json  提供商/模型注册表
```

## 自定义

编辑 references/providers.json 添加提供商、模型或调整回退顺序。
预算默认 100 元/月。