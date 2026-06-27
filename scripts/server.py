#!/usr/bin/env python3
"""
api-router Web UI server.
Launches a local web dashboard for managing providers, switching models,
viewing costs, and testing connectivity -- all without touching the command line.

Usage:
    python server.py              # Start on port 8790
    python server.py --port 9000  # Custom port
    python server.py --open       # Auto-open browser
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import webbrowser
from datetime import datetime
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

SKILL_DIR = Path(__file__).resolve().parent.parent
PROVIDERS_FILE = SKILL_DIR / "references" / "providers.json"
USAGE_LOG = SKILL_DIR / "references" / "usage.json"
CODEX_CONFIG = Path.home() / ".codex" / "config.toml"

# ---------------------------------------------------------------------------
# Data helpers
# ---------------------------------------------------------------------------

def load_json(path):
    if path.exists():
        with open(path, "r", encoding="utf-8-sig") as f:
            return json.load(f)
    return {}

def save_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

def load_providers():
    return load_json(PROVIDERS_FILE)

def load_usage():
    d = load_json(USAGE_LOG)
    if not d:
        return {"entries": [], "totalIn": 0, "totalOut": 0, "totalCost": 0.0}
    return d

def save_usage(u):
    save_json(USAGE_LOG, u)

def get_codex_config():
    if CODEX_CONFIG.exists():
        return CODEX_CONFIG.read_text(encoding="utf-8")
    return ""

def set_codex_config(content):
    CODEX_CONFIG.write_text(content, encoding="utf-8")

def get_current_model():
    config = get_codex_config()
    model = ""
    provider = ""
    for line in config.split("\n"):
        m = re.match(r'^model\s*=\s*"(.+)"', line.strip())
        if m:
            model = m.group(1)
        m = re.match(r'^model_provider\s*=\s*"(.+)"', line.strip())
        if m:
            provider = m.group(1)
    return provider, model

def api_key_status():
    keys = {}
    for name, env in [
        ("deepseek", "DEEPSEEK_API_KEY"),
        ("siliconflow", "SILICONFLOW_API_KEY"),
        ("openrouter", "OPENROUTER_API_KEY"),
        ("mimo", "MIMO_API_KEY"),
    ]:
        val = os.environ.get(env, "")
        keys[name] = {"env": env, "set": bool(val), "preview": val[:8] + "..." if len(val) > 8 else val}
    return keys

def test_provider(provider):
    key = os.environ.get(provider.get("envKey", ""), "")
    if not key:
        return {"ok": False, "error": "未设置 API 密钥", "latency": 0}
    models = provider.get("models", [])
    if not models:
        return {"ok": False, "error": "无可用模型", "latency": 0}
    cheapest = min(models, key=lambda m: m.get("costPerMInput", 999))
    base = provider["baseUrl"].rstrip("/")
    url = f"{base}/chat/completions"
    body = {"model": cheapest["id"], "messages": [{"role": "user", "content": "Reply: OK"}], "max_tokens": 10, "stream": False}
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {key}"}
    try:
        req = Request(url, data=json.dumps(body).encode(), headers=headers, method="POST")
        t0 = time.time()
        with urlopen(req, timeout=15) as resp:
            dt = time.time() - t0
            return {"ok": True, "latency": round(dt, 2), "model": cheapest["id"]}
    except HTTPError as e:
        return {"ok": False, "error": f"HTTP {e.code}", "latency": 0}
    except URLError as e:
        return {"ok": False, "error": str(e.reason)[:100], "latency": 0}
    except Exception as e:
        return {"ok": False, "error": str(e)[:100], "latency": 0}

def switch_model(provider_id, model_id, cfg):
    pmap = {p["id"]: p for p in cfg["providers"]}
    provider = pmap.get(provider_id)
    if not provider:
        return False, "未找到该提供商"
    model_cfg = None
    for m in provider.get("models", []):
        if m["id"] == model_id:
            model_cfg = m
            break
    config = get_codex_config()
    config = re.sub(r'^model\s*=.*$', f'model = "{model_id}"', config, flags=re.MULTILINE)
    config = re.sub(r'^model_provider\s*=.*$', f'model_provider = "{provider_id}"', config, flags=re.MULTILINE)
    if model_cfg:
        ctx = model_cfg.get("contextWindow", 1000000)
        out = model_cfg.get("maxOutput", 131072)
        config = re.sub(r'^model_context_window\s*=.*$', f'model_context_window = {ctx}', config, flags=re.MULTILINE)
        config = re.sub(r'^model_max_output_tokens\s*=.*$', f'model_max_output_tokens = {out}', config, flags=re.MULTILINE)
    section = f"[model_providers.{provider_id}]"
    if section not in config:
        config = config.rstrip() + f'\n\n[model_providers.{provider_id}]\nname = "{provider["displayName"]}"\nbase_url = "{provider["baseUrl"]}"\nwire_api = "{provider.get("wireApi", "chat")}"\nrequires_openai_auth = true\n'
    set_codex_config(config)
    return True, f"Switched to {provider_id}/{model_id}"

def update_env_key(provider_id, api_key, cfg):
    """Store API key in environment for this session."""
    for p in cfg["providers"]:
        if p["id"] == provider_id:
            os.environ[p["envKey"]] = api_key
            return True, f"Key set for {provider_id}"
    return False, "未找到该提供商"

def get_fallback_config(cfg):
    routing = cfg.get("routing", {})
    return {
        "default": f"{routing.get('defaultProvider','?')}/{routing.get('defaultModel','?')}",
        "text": [f"{s['provider']}/{s['model']}" for s in routing.get("fallbackChain", [])],
        "multimodal": [f"{s['provider']}/{s['model']}" for s in routing.get("multimodalFallback", [])],
    }


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    cfg = None  # set at server start

    def log_message(self, fmt, *args):
        pass  # silence default logging

    def _json(self, code, data):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _html(self, code, html):
        body = html.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self):
        length = int(self.headers.get("Content-Length", 0))
        return json.loads(self.rfile.read(length)) if length else {}

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/" or path == "/index.html":
            self._html(200, WEB_UI)
        elif path == "/api/status":
            cfg = self.cfg
            cur_p, cur_m = get_current_model()
            providers_out = []
            for p in cfg["providers"]:
                models_out = []
                for m in p.get("models", []):
                    models_out.append({
                        "id": m["id"],
                        "displayName": m.get("displayName", m["id"]),
                        "multimodal": m.get("multimodal", False),
                        "tier": m.get("tier", "?"),
                        "costIn": m.get("costPerMInput", 0),
                        "costOut": m.get("costPerMOutput", 0),
                        "context": m.get("contextWindow", 0),
                        "active": p["id"] == cur_p and m["id"] == cur_m,
                    })
                providers_out.append({
                    "id": p["id"],
                    "shortcut": p.get("shortcut", ""),
                    "displayName": p.get("displayName", p["id"]),
                    "baseUrl": p.get("baseUrl", ""),
                    "envKey": p.get("envKey", ""),
                    "hasKey": bool(os.environ.get(p.get("envKey", ""), "")),
                    "models": models_out,
                })
            self._json(200, {
                "currentProvider": cur_p,
                "currentModel": cur_m,
                "providers": providers_out,
                "keys": api_key_status(),
                "fallback": get_fallback_config(cfg),
            })
        elif path == "/api/cost":
            u = load_usage()
            budget = self.cfg.get("budget", {}).get("monthlyLimitCny", 100)
            stats = {}
            for e in u.get("entries", []):
                k = f"{e.get('p','?')}/{e.get('m','?')}"
                s = stats.setdefault(k, {"calls": 0, "cost": 0.0})
                s["calls"] += 1
                s["cost"] += e.get("cost", 0)
            self._json(200, {
                "totalIn": u.get("totalIn", 0),
                "totalOut": u.get("totalOut", 0),
                "totalCost": u.get("totalCost", 0),
                "budget": budget,
                "remaining": budget - u.get("totalCost", 0),
                "pct": round(u.get("totalCost", 0) / budget * 100, 1) if budget else 0,
                "perModel": stats,
                "entries": u.get("entries", [])[-50:],
            })
        elif path == "/api/config":
            self._json(200, {"toml": get_codex_config()})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        path = self.path.split("?")[0]
        body = self._read_body()

        if path == "/api/switch":
            ok, msg = switch_model(body["provider"], body["model"], self.cfg)
            self._json(200 if ok else 400, {"ok": ok, "message": msg})

        elif path == "/api/test":
            results = {}
            for p in self.cfg["providers"]:
                if body.get("provider") and p["id"] != body["provider"]:
                    continue
                results[p["id"]] = test_provider(p)
            self._json(200, results)

        elif path == "/api/set-key":
            ok, msg = update_env_key(body["provider"], body["apiKey"], self.cfg)
            self._json(200 if ok else 400, {"ok": ok, "message": msg})

        elif path == "/api/save-config":
            if "toml" in body:
                set_codex_config(body["toml"])
                self._json(200, {"ok": True, "message": "配置已保存"})
            else:
                self._json(400, {"ok": False, "message": "缺少配置内容"})

        else:
            self._json(404, {"error": "not found"})


# ---------------------------------------------------------------------------
# Web UI (self-contained single HTML)
# ---------------------------------------------------------------------------

WEB_UI = r'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>api-router 鎺у埗鍙?/title>
<style>
:root{--bg:#0f172a;--card:#1e293b;--card2:#334155;--green:#10b981;--red:#ef4444;--yellow:#f59e0b;--blue:#3b82f6;--purple:#8b5cf6;--text:#e2e8f0;--dim:#94a3b8;--border:#475569;--radius:12px}
*{margin:0;padding:0;box-sizing:border-box}
body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','Microsoft YaHei',system-ui,sans-serif;background:var(--bg);color:var(--text);min-height:100vh;padding:20px}
.container{max-width:1200px;margin:0 auto}
h1{font-size:28px;margin-bottom:8px}
.subtitle{color:var(--dim);margin-bottom:24px;font-size:14px}
.grid{display:grid;gap:16px;margin-bottom:16px}
.grid-2{grid-template-columns:repeat(auto-fit,minmax(360px,1fr))}
.grid-3{grid-template-columns:repeat(auto-fit,minmax(280px,1fr))}
.card{background:var(--card);border-radius:var(--radius);padding:20px;border:1px solid var(--border)}
.card h2{font-size:16px;margin-bottom:12px;display:flex;align-items:center;gap:8px}
.card h2 .icon{font-size:20px}
.badge{display:inline-block;padding:2px 8px;border-radius:6px;font-size:11px;font-weight:600}
.badge-green{background:#065f46;color:#6ee7b7}
.badge-red{background:#7f1d1d;color:#fca5a5}
.badge-yellow{background:#78350f;color:#fcd34d}
.badge-blue{background:#1e3a5f;color:#93c5fd}
.badge-purple{background:#4c1d95;color:#c4b5fd}
.model-row{display:flex;align-items:center;justify-content:space-between;padding:10px 12px;border-radius:8px;margin-bottom:6px;background:var(--card2);cursor:pointer;transition:all .15s}
.model-row:hover{background:#475569;transform:translateX(2px)}
.model-row.active{border-left:3px solid var(--green);background:#064e3b}
.model-name{font-size:13px;font-weight:600;flex:1}
.model-meta{display:flex;gap:8px;align-items:center;font-size:11px;color:var(--dim)}
.btn{padding:8px 16px;border:none;border-radius:8px;cursor:pointer;font-size:13px;font-weight:600;transition:all .15s}
.btn:hover{transform:translateY(-1px);box-shadow:0 4px 12px rgba(0,0,0,.3)}
.btn-green{background:var(--green);color:#fff}
.btn-blue{background:var(--blue);color:#fff}
.btn-red{background:var(--red);color:#fff}
.btn-ghost{background:transparent;border:1px solid var(--border);color:var(--text)}
.btn-sm{padding:5px 10px;font-size:11px}
.key-row{display:flex;align-items:center;gap:12px;padding:10px 0;border-bottom:1px solid var(--border)}
.key-row:last-child{border:none}
.key-name{font-weight:600;min-width:120px}
.key-env{font-family:monospace;font-size:12px;color:var(--dim);flex:1}
input[type=text],input[type=password]{background:var(--card2);border:1px solid var(--border);border-radius:8px;padding:8px 12px;color:var(--text);font-size:13px;width:100%;outline:none}
input:focus{border-color:var(--blue)}
.cost-bar{height:8px;border-radius:4px;background:var(--card2);overflow:hidden;margin:8px 0}
.cost-fill{height:100%;border-radius:4px;transition:width .3s}
.stat{text-align:center;padding:12px}
.stat .num{font-size:28px;font-weight:700}
.stat .label{font-size:11px;color:var(--dim);margin-top:4px}
.toast{position:fixed;bottom:24px;right:24px;padding:12px 20px;border-radius:8px;font-size:13px;font-weight:600;z-index:999;animation:slideIn .3s ease}
@keyframes slideIn{from{transform:translateY(20px);opacity:0}to{transform:translateY(0);opacity:1}}
.toast-ok{background:#065f46;color:#6ee7b7}
.toast-err{background:#7f1d1d;color:#fca5a5}
.fallback-chain{display:flex;gap:6px;flex-wrap:wrap;margin-top:8px}
.fallback-node{background:var(--card2);padding:4px 10px;border-radius:6px;font-size:11px;font-family:monospace}
.fallback-arrow{color:var(--dim);font-size:11px;display:flex;align-items:center}
.tab-bar{display:flex;gap:4px;margin-bottom:16px}
.tab{padding:8px 16px;border-radius:8px;cursor:pointer;font-size:13px;font-weight:600;color:var(--dim);transition:all .15s}
.tab:hover{color:var(--text)}
.tab.active{background:var(--card);color:var(--text)}
.hidden{display:none}
.empty{color:var(--dim);text-align:center;padding:24px;font-size:13px}
.tier-label{font-size:10px;text-transform:uppercase}
</style>
</head>
<body>
<div class="container">
<h1>api-router 鎺у埗鍙?/h1>
<p class="subtitle">澶氭彁渚涘晢鑷姩鍒囨崲璺敱 &middot; Codex CLI 閰嶅宸ュ叿 &middot; mimo2codex 浼翠荆椤圭洰</p>

<div class="tab-bar">
  <div class="tab active" onclick="showTab('models',this)">妯″瀷绠＄悊</div>
  <div class="tab" onclick="showTab('keys',this)">API 瀵嗛挜</div>
  <div class="tab" onclick="showTab('cost',this)">璐圭敤缁熻</div>
  <div class="tab" onclick="showTab('config',this)">閰嶇疆鏂囦欢</div>
</div>

<!-- 妯″瀷绠＄悊 -->
<div id="tab-models">
<div class="grid grid-3" id="current-boxes"></div>
<div id="providers-list"></div>
<div class="card" style="margin-top:16px">
  <h2><span class="icon">&#128279;</span> 鑷姩鍥為€€閾捐矾</h2>
  <div id="fallback-display"></div>
</div>
<div style="text-align:right;margin-top:12px">
  <button class="btn btn-ghost btn-sm" onclick="testAll()">娴嬭瘯鍏ㄩ儴鎻愪緵鍟?/button>
</div>
</div>

<!-- API 瀵嗛挜 -->
<div id="tab-keys" class="hidden">
<div class="card">
  <h2><span class="icon">&#128273;</span> API 瀵嗛挜绠＄悊</h2>
  <p style="font-size:12px;color:var(--dim);margin-bottom:16px">瀵嗛挜淇濆瓨鍦ㄧ幆澧冨彉閲忎腑銆傝缃悗鍦ㄥ綋鍓嶄細璇濈敓鏁堬紝閲嶅惎鍚庨渶閲嶆柊璁剧疆銆傚缓璁皢瀵嗛挜娣诲姞鍒扮郴缁熺幆澧冨彉閲忎腑鎸佷箙淇濆瓨銆?/p>
  <div id="keys-list"></div>
</div>
</div>

<!-- 璐圭敤缁熻 -->
<div id="tab-cost" class="hidden">
<div class="grid grid-3" id="cost-stats"></div>
<div class="card" style="margin-top:16px">
  <h2><span class="icon">&#128200;</span> 鍚勬ā鍨嬬敤閲?/h2>
  <div id="cost-models"></div>
</div>
<div class="card" style="margin-top:16px">
  <h2><span class="icon">&#128197;</span> 鏈€杩戣皟鐢ㄨ褰?/h2>
  <div id="cost-entries" style="max-height:300px;overflow-y:auto"></div>
</div>
</div>

<!-- 閰嶇疆鏂囦欢 -->
<div id="tab-config" class="hidden">
<div class="card">
  <h2><span class="icon">&#9881;</span> config.toml 閰嶇疆</h2>
  <p style="font-size:12px;color:var(--dim);margin-bottom:12px">鐩存帴缂栬緫 Codex CLI 鐨勯厤缃枃浠躲€備慨鏀瑰悗闇€閲嶅惎 Codex CLI 鐢熸晥銆?/p>
  <textarea id="config-editor" style="width:100%;min-height:400px;background:var(--card2);border:1px solid var(--border);border-radius:8px;padding:12px;color:var(--text);font-family:monospace;font-size:12px;resize:vertical"></textarea>
  <div style="margin-top:12px;display:flex;gap:8px;justify-content:flex-end">
    <button class="btn btn-ghost btn-sm" onclick="loadConfig()">閲嶆柊鍔犺浇</button>
    <button class="btn btn-blue btn-sm" onclick="saveConfig()">淇濆瓨</button>
  </div>
</div>
</div>

</div>

<script>
const API = '';
let statusData = null;

function showTab(name, el){
  document.querySelectorAll('[id^=tab-]').forEach(e=>e.classList.add('hidden'));
  document.getElementById('tab-'+name).classList.remove('hidden');
  document.querySelectorAll('.tab').forEach(e=>e.classList.remove('active'));
  el.classList.add('active');
  if(name==='cost') loadCost();
  if(name==='config') loadConfig();
}

async function api(path, opts={}){
  const r = await fetch(API+path, {headers:{'Content-Type':'application/json'}, ...opts});
  return r.json();
}

function toast(msg, ok=true){
  const d = document.createElement('div');
  d.className = 'toast ' + (ok ? 'toast-ok' : 'toast-err');
  d.textContent = msg;
  document.body.appendChild(d);
  setTimeout(()=>d.remove(), 3500);
}

const TIER_ZH = {primary:'涓诲姏',budget:'缁忔祹',fallback:'澶囩敤',multimodal:'澶氭ā鎬?,premium:'鏃楄埌'};
const TIER_CLASS = {primary:'badge-green',budget:'badge-blue',fallback:'badge-yellow',multimodal:'badge-purple',premium:'badge-red'};

function renderStatus(){
  const d = statusData;
  const boxes = document.getElementById('current-boxes');
  let curModel = null;
  for(const p of d.providers){
    for(const m of p.models){
      if(m.active) curModel = {provider:p, model:m};
    }
  }
  if(curModel){
    const ctx = (curModel.model.context / 1000) | 0;
    boxes.innerHTML = `
      <div class="card"><div class="stat"><div class="num" style="font-size:18px">${curModel.model.displayName}</div><div class="label">褰撳墠妯″瀷</div></div></div>
      <div class="card"><div class="stat"><div class="num" style="font-size:18px">${curModel.provider.displayName}</div><div class="label">褰撳墠鎻愪緵鍟?/div></div></div>
      <div class="card"><div class="stat"><div class="num" style="font-size:18px">${curModel.model.costIn} / ${curModel.model.costOut}</div><div class="label">浠锋牸 (鍏?鐧句竾Token 杈撳叆/杈撳嚭)</div></div></div>
    `;
  } else {
    boxes.innerHTML = '<div class="card" style="grid-column:1/-1"><div class="empty">鏈娴嬪埌褰撳墠妯″瀷锛岃鍦ㄤ笅鏂归€夋嫨涓€涓ā鍨嬪垏鎹?/div></div>';
  }

  const list = document.getElementById('providers-list');
  list.innerHTML = '';
  for(const p of d.providers){
    let modelsHtml = '';
    for(const m of p.models){
      const mm = m.multimodal ? '<span class="badge badge-purple">瑙嗚</span>' : '';
      const active = m.active ? 'active' : '';
      const tier = TIER_CLASS[m.tier] || 'badge-blue';
      const tierLabel = TIER_ZH[m.tier] || m.tier;
      const ctx = (m.context / 1000) | 0;
      modelsHtml += `<div class="model-row ${active}" onclick="switchModel('${p.id}','${m.id}')">
        <span class="model-name">${mm} ${m.displayName}</span>
        <span class="model-meta">
          <span class="badge ${tier}">${tierLabel}</span>
          <span>${m.costIn}/${m.costOut} 鍏?/span>
          <span>${ctx}K</span>
        </span>
      </div>`;
    }
    const keyBadge = p.hasKey
      ? '<span class="badge badge-green">宸查厤缃?/span>'
      : '<span class="badge badge-red">鏈厤缃?/span>';
    list.innerHTML += `<div class="card" style="margin-top:16px">
      <h2><span class="icon">&#127760;</span> ${p.displayName} <span style="font-size:12px;color:var(--dim)">(${p.id}/${p.shortcut})</span> ${keyBadge}
        <span style="flex:1"></span>
        <button class="btn btn-ghost btn-sm" onclick="testProvider('${p.id}')">娴嬭瘯</button>
      </h2>
      ${modelsHtml}
    </div>`;
  }

  const fb = document.getElementById('fallback-display');
  const renderChain = arr => arr.map(s => `<span class="fallback-node">${s}</span>`).join('<span class="fallback-arrow"> &#8594; </span>');
  const textChain = d.fallback.text || [];
  const mmChain = d.fallback.multimodal || [];
  fb.innerHTML = `
    <p style="font-size:13px;color:var(--dim);margin-bottom:8px">&#128172; 鏂囨湰浠诲姟鍥為€€閾捐矾锛?/p>
    <div class="fallback-chain">${renderChain(textChain)}</div>
    <p style="font-size:13px;color:var(--dim);margin:14px 0 8px">&#128248; 澶氭ā鎬佷换鍔″洖閫€閾捐矾锛堝浘鐗?瑙嗛锛夛細</p>
    <div class="fallback-chain">${renderChain(mmChain)}</div>
    <p style="font-size:11px;color:var(--dim);margin-top:12px">褰撻閫夋ā鍨嬪け璐ユ椂锛岀郴缁熻嚜鍔ㄦ部閾捐矾灏濊瘯涓嬩竴涓ā鍨嬨€傚妯℃€佸唴瀹癸紙鍥剧墖/瑙嗛锛変細鑷姩鍒囨崲鍒版敮鎸佽瑙夌殑妯″瀷銆?/p>
  `;
}

async function loadStatus(){
  statusData = await api('/api/status');
  renderStatus();
}

async function switchModel(provider, model){
  if(!confirm('纭畾瑕佸垏鎹㈡ā鍨嬪悧锛焅n\n鎻愪緵鍟? ' + provider + '\n妯″瀷: ' + model + '\n\n鍒囨崲鍚庨渶瑕侀噸鍚?Codex CLI 鐢熸晥銆?)) return;
  const r = await api('/api/switch', {method:'POST', body:JSON.stringify({provider, model})});
  toast(r.message, r.ok);
  if(r.ok) loadStatus();
}

async function testProvider(id){
  toast('姝ｅ湪娴嬭瘯 ' + id + '...', true);
  const r = await api('/api/test', {method:'POST', body:JSON.stringify({provider:id})});
  const res = r[id];
  toast(id + ': ' + (res.ok ? '杩炴帴鎴愬姛 (' + res.latency + '绉?' : '杩炴帴澶辫触 - ' + res.error), res.ok);
}

async function testAll(){
  toast('姝ｅ湪娴嬭瘯鎵€鏈夋彁渚涘晢...', true);
  const r = await api('/api/test', {method:'POST', body:'{}'});
  let i = 0;
  for(const [k, v] of Object.entries(r)){
    setTimeout(()=>{
      toast(k + ': ' + (v.ok ? '杩炴帴鎴愬姛 (' + v.latency + '绉?' : '杩炴帴澶辫触 - ' + v.error), v.ok);
    }, i * 600);
    i++;
  }
}

// API 瀵嗛挜
function renderKeys(){
  const d = statusData;
  const list = document.getElementById('keys-list');
  list.innerHTML = '';
  for(const [name, info] of Object.entries(d.keys)){
    const statusHtml = info.set
      ? '<span class="badge badge-green">宸茶缃? ' + info.preview + '</span>'
      : '<span class="badge badge-red">鏈缃?/span>';
    list.innerHTML += `<div class="key-row">
      <span class="key-name">${name}</span>
      <span class="key-env">${info.env}</span>
      ${statusHtml}
      <input type="password" id="key-${name}" placeholder="sk-..." style="width:220px">
      <button class="btn btn-ghost btn-sm" onclick="setKey('${name}')">璁剧疆</button>
    </div>`;
  }
}

async function setKey(name){
  const input = document.getElementById('key-'+name);
  const val = input.value.trim();
  if(!val){ toast('璇疯緭鍏?API 瀵嗛挜', false); return; }
  const r = await api('/api/set-key', {method:'POST', body:JSON.stringify({provider:name, apiKey:val})});
  toast(r.message, r.ok);
  if(r.ok){ input.value = ''; loadStatus(); }
}

// 璐圭敤缁熻
async function loadCost(){
  const d = await api('/api/cost');
  const remaining = Math.max(0, d.budget - d.totalCost);
  const barColor = d.pct > 80 ? 'var(--red)' : d.pct > 50 ? 'var(--yellow)' : 'var(--green)';
  document.getElementById('cost-stats').innerHTML = `
    <div class="card"><div class="stat"><div class="num">${d.totalCost.toFixed(4)}</div><div class="label">鎬绘秷鑰楋紙鍏冿級</div></div></div>
    <div class="card"><div class="stat"><div class="num">${remaining.toFixed(2)}</div><div class="label">棰勭畻鍓╀綑锛堝厓锛?/div></div></div>
    <div class="card"><div class="stat"><div class="num">${d.pct}%</div><div class="label">宸茬敤棰勭畻</div><div class="cost-bar"><div class="cost-fill" style="width:${Math.min(d.pct,100)}%;background:${barColor}"></div></div></div></div>
  `;

  const models = document.getElementById('cost-models');
  if(Object.keys(d.perModel).length === 0){
    models.innerHTML = '<div class="empty">鏆傛棤浣跨敤璁板綍</div>';
  } else {
    models.innerHTML = '';
    for(const [k, v] of Object.entries(d.perModel).sort((a,b) => b[1].cost - a[1].cost)){
      models.innerHTML += `<div class="model-row"><span class="model-name">${k}</span><span class="model-meta"><span>${v.calls} 娆¤皟鐢?/span><span>${v.cost.toFixed(4)} 鍏?/span></span></div>`;
    }
  }

  const entries = document.getElementById('cost-entries');
  if(d.entries.length === 0){
    entries.innerHTML = '<div class="empty">鏆傛棤璋冪敤璁板綍</div>';
  } else {
    entries.innerHTML = '';
    for(const e of [...d.entries].reverse().slice(0, 30)){
      const ok = e.ok ? '<span class="badge badge-green">鎴愬姛</span>' : '<span class="badge badge-red">澶辫触</span>';
      entries.innerHTML += `<div style="display:flex;gap:12px;padding:6px 0;border-bottom:1px solid var(--border);font-size:12px;align-items:center">
        <span style="color:var(--dim);min-width:150px">${e.ts||''}</span>
        <span style="flex:1;font-family:monospace">${e.p}/${e.m}</span>
        <span>${e.in||0}+${e.out||0} token</span>
        <span>${(e.cost||0).toFixed(4)} 鍏?/span>
        ${ok}
      </div>`;
    }
  }
}

// 閰嶇疆鏂囦欢
async function loadConfig(){
  const d = await api('/api/config');
  document.getElementById('config-editor').value = d.toml;
}
async function saveConfig(){
  const toml = document.getElementById('config-editor').value;
  if(!confirm('纭畾瑕佷繚瀛橀厤缃枃浠跺悧锛?)) return;
  const r = await api('/api/save-config', {method:'POST', body:JSON.stringify({toml})});
  toast(r.message, r.ok);
}

// 鍒濆鍖?loadStatus().then(() => { renderKeys(); });
</script>
</body>
</html>
'''


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="api-router Web UI")
    ap.add_argument("--port", type=int, default=8790)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--open", action="store_true", help="Open browser")
    args = ap.parse_args()

    cfg = load_providers()
    Handler.cfg = cfg

    server = HTTPServer((args.host, args.port), Handler)
    url = f"http://{args.host}:{args.port}"
    print(f"api-router Web UI: {url}")
    print(f"Press Ctrl+C to stop")

    if args.open:
        webbrowser.open(url)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped")
        server.server_close()


if __name__ == "__main__":
    main()