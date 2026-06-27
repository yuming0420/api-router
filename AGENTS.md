# AGENTS.md

## 项目概述

api-router 是一个纯 Python 标准库实现的 Codex CLI 技能，提供多提供商自动回退路由。
作为 mimo2codex 的伴侣项目，无需安装任何第三方依赖。

## 代码规范

- Python 3.8+，仅使用标准库（urllib, json, argparse, pathlib, re, os, sys）
- 禁止 import openai SDK 或任何第三方包
- 统一使用 UTF-8 编码，读取时处理 BOM（utf-8-sig）
- 使用 pathlib.Path 进行文件操作
- 保持脚本独立可运行

## 文件结构

```
api-router/
  SKILL.md              # Codex 技能定义（中文）
  README.md             # 用户文档（中文）
  AGENTS.md             # 本文件
  agents/openai.yaml    # Codex UI 元数据
  references/
    providers.json      # 提供商/模型注册表（兼容 mimo2codex 格式）
    usage.json          # 费用追踪日志（自动生成）
    backups/            # config.toml 备份
  scripts/
    router.py           # 核心路由器（status, test, switch, chat, cost）
    server.py           # Web 控制台服务器
```

## providers.json 格式

采用与 mimo2codex 通用提供商规范兼容的格式：
- providers[]：提供商对象数组
- 每个提供商包含：id, shortcut, displayName, baseUrl, envKey, wireApi, defaultModel, models[], features
- 每个模型包含：id, displayName, contextWindow, maxOutput, capabilities[], multimodal, costPerMInput, costPerMOutput, tier
- routing：fallbackChain, multimodalFallback, errorPatterns

## 测试方法

直接运行脚本：
```bash
python scripts/router.py status
python scripts/router.py test
python scripts/router.py cost
python scripts/server.py --port 8791
```

## 添加新提供商

1. 在 references/providers.json 的 providers[] 中添加条目
2. 设置 id, shortcut, baseUrl, envKey, defaultModel
3. 添加模型，包含费用和能力元数据
4. 如需要，更新 routing.fallbackChain 或 routing.multimodalFallback
5. 运行 `python scripts/router.py test` 验证