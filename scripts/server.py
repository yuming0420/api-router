import sys, os, json, re, time, argparse, webbrowser, shutil
from datetime import datetime
from pathlib import Path
from http.server import HTTPServer, BaseHTTPRequestHandler
from socketserver import ThreadingMixIn
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
import threading

SKILL_DIR = Path(__file__).resolve().parent.parent
PROVIDERS_FILE = SKILL_DIR / "references" / "providers.json"
USAGE_LOG = SKILL_DIR / "references" / "usage.json"
CODEX_CONFIG = Path.home() / ".codex" / "config.toml"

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
        line = line.strip()
        m = re.match(r'^model\s*=\s*"(.+)"', line)
        if m:
            model = m.group(1)
        m = re.match(r'^model_provider\s*=\s*"(.+)"', line)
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
        return {"ok": False, "error": "no API key", "latency": 0}
    models = provider.get("models", [])
    if not models:
        return {"ok": False, "error": "no models", "latency": 0}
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
        return False, "Provider not found"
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
    for p in cfg["providers"]:
        if p["id"] == provider_id:
            os.environ[p["envKey"]] = api_key
            return True, f"Key set for {provider_id}"
    return False, "Provider not found"

def get_fallback_config(cfg):
    routing = cfg.get("routing", {})
    return {
        "default": f"{routing.get('defaultProvider','?')}/{routing.get('defaultModel','?')}",
        "text": [f"{s['provider']}/{s['model']}" for s in routing.get("fallbackChain", [])],
        "multimodal": [f"{s['provider']}/{s['model']}" for s in routing.get("multimodalFallback", [])],
    }

# Thread-safe HTTP server
class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True

class Handler(BaseHTTPRequestHandler):
    cfg = None

    def log_message(self, fmt, *args):
        pass

    def _send_json(self, code, data):
        try:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except Exception:
            pass

    def _send_html(self, code, html):
        try:
            body = html.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except Exception:
            pass

    def _read_body(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
            return json.loads(self.rfile.read(length)) if length else {}
        except Exception:
            return {}

    def do_OPTIONS(self):
        try:
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Connection", "close")
            self.end_headers()
        except Exception:
            pass

    def do_GET(self):
        try:
            path = self.path.split("?")[0]
            if path == "/" or path == "/index.html":
                self._send_html(200, WEB_UI)
            elif path == "/api/status":
                self._handle_status()
            elif path == "/api/cost":
                self._handle_cost()
            elif path == "/api/config":
                self._send_json(200, {"toml": get_codex_config()})
            elif path == "/api/health":
                self._send_json(200, {"ok": True, "ts": datetime.now().isoformat()})
            else:
                self._send_json(404, {"error": "not found"})
        except Exception as e:
            try:
                self._send_json(500, {"error": str(e)})
            except:
                pass

    def do_POST(self):
        try:
            path = self.path.split("?")[0]
            body = self._read_body()
            if path == "/api/switch":
                ok, msg = switch_model(body.get("provider",""), body.get("model",""), self.cfg)
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg})
            elif path == "/api/test":
                results = {}
                for p in self.cfg["providers"]:
                    if body.get("provider") and p["id"] != body["provider"]:
                        continue
                    results[p["id"]] = test_provider(p)
                self._send_json(200, results)
            elif path == "/api/set-key":
                ok, msg = update_env_key(body.get("provider",""), body.get("apiKey",""), self.cfg)
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg})
            elif path == "/api/save-config":
                if "toml" in body:
                    set_codex_config(body["toml"])
                    self._send_json(200, {"ok": True, "message": "Config saved"})
                else:
                    self._send_json(400, {"ok": False, "message": "missing toml"})
            else:
                self._send_json(404, {"error": "not found"})
        except Exception as e:
            try:
                self._send_json(500, {"error": str(e)})
            except:
                pass

    def _handle_status(self):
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
        self._send_json(200, {
            "currentProvider": cur_p,
            "currentModel": cur_m,
            "providers": providers_out,
            "keys": api_key_status(),
            "fallback": get_fallback_config(cfg),
        })

    def _handle_cost(self):
        u = load_usage()
        budget = self.cfg.get("budget", {}).get("monthlyLimitCny", 100)
        stats = {}
        for e in u.get("entries", []):
            k = f"{e.get('p','?')}/{e.get('m','?')}"
            s = stats.setdefault(k, {"calls": 0, "cost": 0.0})
            s["calls"] += 1
            s["cost"] += e.get("cost", 0)
        self._send_json(200, {
            "totalIn": u.get("totalIn", 0),
            "totalOut": u.get("totalOut", 0),
            "totalCost": u.get("totalCost", 0),
            "budget": budget,
            "remaining": budget - u.get("totalCost", 0),
            "pct": round(u.get("totalCost", 0) / budget * 100, 1) if budget else 0,
            "perModel": stats,
            "entries": u.get("entries", [])[-50:],
        })


WEB_UI = r'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>api-router 控制台</title>
<style>
:root{--bg:#0f172a;--card:#1e293b;--card2:#334155;--green:#10b981;--red:#ef4444;--yellow:#f59e0b;--blue:#3b82f6;--purple:#8b5cf6;--text:#e2e8f0;--dim:#94a3b8;--border:#475569;--radius:12px}
*{margin:0;padding:0;box-sizing:border-box}
body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','Microsoft YaHei',system-ui,sans-serif;background:var(--bg);color:var(--text);min-height:100vh;padding:20px}
.container{max-width:1200px;margin:0 auto}
h1{font-size:28px;margin-bottom:8px}
.subtitle{color:var(--dim);margin-bottom:24px;font-size:14px}
.grid{display:grid;gap:16px;margin-bottom:16px}
.grid-3{grid-template-columns:repeat(auto-fit,minmax(280px,1fr))}
.card{background:var(--card);border-radius:var(--radius);padding:20px;border:1px solid var(--border)}
.card h2{font-size:16px;margin-bottom:12px;display:flex;align-items:center;gap:8px}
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
</style>
</head>
<body>
<div class="container">
<h1>api-router 控制台</h1>
<p class="subtitle">多提供商自动切换路由 &middot; Codex CLI 配套工具 &middot; mimo2codex 伴侣项目</p>
<div class="tab-bar">
  <div class="tab active" onclick="showTab('models',this)">模型管理</div>
  <div class="tab" onclick="showTab('keys',this)">API 密钥</div>
  <div class="tab" onclick="showTab('cost',this)">费用统计</div>
  <div class="tab" onclick="showTab('config',this)">配置文件</div>
</div>
<div id="tab-models">
<div class="grid grid-3" id="current-boxes"></div>
<div id="providers-list"></div>
<div class="card" style="margin-top:16px"><h2>🔗 自动回退链路</h2><div id="fallback-display"></div></div>
<div style="text-align:right;margin-top:12px"><button class="btn btn-ghost btn-sm" onclick="testAll()">测试全部提供商</button></div>
</div>
<div id="tab-keys" class="hidden"><div class="card"><h2>🔑 API 密钥管理</h2><p style="font-size:12px;color:var(--dim);margin-bottom:16px">密钥保存在环境变量中，当前会话生效。建议添加到系统环境变量持久保存。</p><div id="keys-list"></div></div></div>
<div id="tab-cost" class="hidden"><div class="grid grid-3" id="cost-stats"></div><div class="card" style="margin-top:16px"><h2>📈 各模型用量</h2><div id="cost-models"></div></div><div class="card" style="margin-top:16px"><h2>📅 最近调用记录</h2><div id="cost-entries" style="max-height:300px;overflow-y:auto"></div></div></div>
<div id="tab-config" class="hidden"><div class="card"><h2>⚙ config.toml 配置</h2><p style="font-size:12px;color:var(--dim);margin-bottom:12px">直接编辑 Codex CLI 配置文件，修改后需重启 Codex CLI 生效。</p><textarea id="config-editor" style="width:100%;min-height:400px;background:var(--card2);border:1px solid var(--border);border-radius:8px;padding:12px;color:var(--text);font-family:monospace;font-size:12px;resize:vertical"></textarea><div style="margin-top:12px;display:flex;gap:8px;justify-content:flex-end"><button class="btn btn-ghost btn-sm" onclick="loadConfig()">重新加载</button><button class="btn btn-blue btn-sm" onclick="saveConfig()">保存</button></div></div></div>
</div>
<script>
const API='';
let statusData=null;
function showTab(n,el){document.querySelectorAll('[id^=tab-]').forEach(e=>e.classList.add('hidden'));document.getElementById('tab-'+n).classList.remove('hidden');document.querySelectorAll('.tab').forEach(e=>e.classList.remove('active'));el.classList.add('active');if(n==='cost')loadCost();if(n==='config')loadConfig();}
async function api(p,o={}){return(await fetch(API+p,{headers:{'Content-Type':'application/json'},...o})).json();}
function toast(m,ok=true){const d=document.createElement('div');d.className='toast '+(ok?'toast-ok':'toast-err');d.textContent=m;document.body.appendChild(d);setTimeout(()=>d.remove(),3500);}
const TZ={primary:'主力',budget:'经济',fallback:'备用',multimodal:'多模态',premium:'旗舰'};
const TC={primary:'badge-green',budget:'badge-blue',fallback:'badge-yellow',multimodal:'badge-purple',premium:'badge-red'};
function renderStatus(){const d=statusData;const bx=document.getElementById('current-boxes');let cur=null;for(const p of d.providers)for(const m of p.models)if(m.active)cur={provider:p,model:m};if(cur){bx.innerHTML='<div class="card"><div class="stat"><div class="num" style="font-size:18px">'+cur.model.displayName+'</div><div class="label">当前模型</div></div></div><div class="card"><div class="stat"><div class="num" style="font-size:18px">'+cur.provider.displayName+'</div><div class="label">当前提供商</div></div></div><div class="card"><div class="stat"><div class="num" style="font-size:18px">'+cur.model.costIn+' / '+cur.model.costOut+'</div><div class="label">价格 (元/百万Token 输入/输出)</div></div></div>';}else{bx.innerHTML='<div class="card" style="grid-column:1/-1"><div class="empty">未检测到当前模型，请在下方选择一个模型切换</div></div>';}
const ls=document.getElementById('providers-list');ls.innerHTML='';for(const p of d.providers){let mh='';for(const m of p.models){const mm=m.multimodal?'<span class="badge badge-purple">视觉</span>':' ';const a=m.active?'active':'';const t=TC[m.tier]||'badge-blue';const tl=TZ[m.tier]||m.tier;const ct=(m.context/1000)|0;mh+='<div class="model-row '+a+'" onclick="switchModel(\''+p.id+'\',\''+m.id+'\')"><span class="model-name">'+mm+' '+m.displayName+'</span><span class="model-meta"><span class="badge '+t+'">'+tl+'</span><span>'+m.costIn+'/'+m.costOut+' 元</span><span>'+ct+'K</span></span></div>';}
const kb=p.hasKey?'<span class="badge badge-green">已配置</span>':'<span class="badge badge-red">未配置</span>';ls.innerHTML+='<div class="card" style="margin-top:16px"><h2>'+p.displayName+' <span style="font-size:12px;color:var(--dim)">('+p.id+'/'+p.shortcut+')</span> '+kb+' <span style="flex:1"></span><button class="btn btn-ghost btn-sm" onclick="testProvider(\''+p.id+'\')">测试</button></h2>'+mh+'</div>';}
const fb=document.getElementById('fallback-display');const rc=a=>a.map(s=>'<span class="fallback-node">'+s+'</span>').join(' <span class="fallback-arrow">&#8594;</span> ');fb.innerHTML='<p style="font-size:13px;color:var(--dim);margin-bottom:8px">文本任务回退链路：</p><div class="fallback-chain">'+rc(d.fallback.text||[])+'</div><p style="font-size:13px;color:var(--dim);margin:14px 0 8px">多模态任务回退链路（图片/视频）：</p><div class="fallback-chain">'+rc(d.fallback.multimodal||[])+'</div>';}
async function loadStatus(){statusData=await api('/api/status');renderStatus();}
async function switchModel(p,m){if(!confirm('确定要切换模型吗？\n提供商: '+p+'\n模型: '+m+'\n切换后需重启 Codex CLI。'))return;const r=await api('/api/switch',{method:'POST',body:JSON.stringify({provider:p,model:m})});toast(r.message,r.ok);if(r.ok)loadStatus();}
async function testProvider(id){toast('正在测试 '+id+'...',true);const r=await api('/api/test',{method:'POST',body:JSON.stringify({provider:id})});const rs=r[id];toast(id+': '+(rs.ok?'连接成功 ('+rs.latency+'秒)':'连接失败 - '+rs.error),rs.ok);}
async function testAll(){toast('正在测试所有提供商...',true);const r=await api('/api/test',{method:'POST',body:'{}'});let i=0;for(const[k,v]of Object.entries(r)){setTimeout(()=>{toast(k+': '+(v.ok?'连接成功 ('+v.latency+'秒)':'连接失败 - '+v.error),v.ok);},i*600);i++;}}
function renderKeys(){const d=statusData;const ls=document.getElementById('keys-list');ls.innerHTML='';for(const[n,info]of Object.entries(d.keys)){const sh=info.set?'<span class="badge badge-green">已设置: '+info.preview+'</span>':'<span class="badge badge-red">未设置</span>';ls.innerHTML+='<div class="key-row"><span class="key-name">'+n+'</span><span class="key-env">'+info.env+'</span>'+sh+'<input type="password" id="key-'+n+'" placeholder="sk-..." style="width:220px"><button class="btn btn-ghost btn-sm" onclick="setKey(\''+n+'\')">设置</button></div>';}}
async function setKey(n){const i=document.getElementById('key-'+n);const v=i.value.trim();if(!v){toast('请输入 API 密钥',false);return;}const r=await api('/api/set-key',{method:'POST',body:JSON.stringify({provider:n,apiKey:v})});toast(r.message,r.ok);if(r.ok){i.value='';loadStatus();}}
async function loadCost(){const d=await api('/api/cost');const rem=Math.max(0,d.budget-d.totalCost);const bc=d.pct>80?'var(--red)':d.pct>50?'var(--yellow)':'var(--green)';document.getElementById('cost-stats').innerHTML='<div class="card"><div class="stat"><div class="num">'+d.totalCost.toFixed(4)+'</div><div class="label">总消耗（元）</div></div></div><div class="card"><div class="stat"><div class="num">'+rem.toFixed(2)+'</div><div class="label">预算剩余（元）</div></div></div><div class="card"><div class="stat"><div class="num">'+d.pct+'%</div><div class="label">已用预算</div><div class="cost-bar"><div class="cost-fill" style="width:'+Math.min(d.pct,100)+'%;background:'+bc+'"></div></div></div></div>';const ms=document.getElementById('cost-models');if(!Object.keys(d.perModel).length){ms.innerHTML='<div class="empty">暂无使用记录</div>';}else{ms.innerHTML='';for(const[k,v]of Object.entries(d.perModel).sort((a,b)=>b[1].cost-a[1].cost)){ms.innerHTML+='<div class="model-row"><span class="model-name">'+k+'</span><span class="model-meta"><span>'+v.calls+' 次调用</span><span>'+v.cost.toFixed(4)+' 元</span></span></div>';}}
const en=document.getElementById('cost-entries');if(!d.entries.length){en.innerHTML='<div class="empty">暂无调用记录</div>';}else{en.innerHTML='';for(const e of[...d.entries].reverse().slice(0,30)){const ok=e.ok?'<span class="badge badge-green">成功</span>':'<span class="badge badge-red">失败</span>';en.innerHTML+='<div style="display:flex;gap:12px;padding:6px 0;border-bottom:1px solid var(--border);font-size:12px;align-items:center"><span style="color:var(--dim);min-width:150px">'+(e.ts||'')+'</span><span style="flex:1;font-family:monospace">'+e.p+'/'+e.m+'</span><span>'+(e.in||0)+'+'+(e.out||0)+' token</span><span>'+(e.cost||0).toFixed(4)+' 元</span>'+ok+'</div>';}}}
async function loadConfig(){const d=await api('/api/config');document.getElementById('config-editor').value=d.toml;}
async function saveConfig(){const t=document.getElementById('config-editor').value;if(!confirm('确定要保存配置文件吗？'))return;const r=await api('/api/save-config',{method:'POST',body:JSON.stringify({toml:t})});toast(r.message,r.ok);}
loadStatus().then(()=>{renderKeys();});
</script>
</body></html>'''

def main():
    ap = argparse.ArgumentParser(description="api-router Web UI")
    ap.add_argument("--port", type=int, default=8790)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--open", action="store_true")
    args = ap.parse_args()

    cfg = load_providers()
    Handler.cfg = cfg

    server = ThreadedHTTPServer((args.host, args.port), Handler)
    url = f"http://{args.host}:{args.port}"
    print(f"api-router Web UI: {url}", flush=True)
    print(f"Press Ctrl+C to stop", flush=True)

    if args.open:
        webbrowser.open(url)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped", flush=True)
        server.server_close()

if __name__ == "__main__":
    main()
