#!/usr/bin/env python3
"""
api-router: Multi-provider fallback router for Codex CLI.

Companion tool for mimo2codex (https://github.com/7as0nch/mimo2codex).
Routes requests across DeepSeek, SiliconFlow, OpenRouter with automatic
fallback on failure. Detects multimodal content and routes to vision-capable
models when the primary provider cannot handle images/video.

Only uses Python standard library -- no pip install needed.

Usage:
    python router.py status                           # Show all providers
    python router.py test                             # Test connectivity
    python router.py cost                             # Cost summary
    python router.py switch deepseek-v4-pro           # Switch model
    python router.py switch sf/Qwen/Qwen3.5-397B-A17B # Switch with provider prefix
    python router.py chat "hello"                     # Chat with auto-fallback
    python router.py chat -v --model deepseek-v4-flash "quick question"
    python router.py codex-gen                        # Generate config.toml snippet
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import shutil
from datetime import datetime
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

SKILL_DIR = Path(__file__).resolve().parent.parent
PROVIDERS_FILE = SKILL_DIR / "references" / "providers.json"
USAGE_LOG = SKILL_DIR / "references" / "usage.json"
CODEX_CONFIG = Path.home() / ".codex" / "config.toml"
BACKUP_DIR = SKILL_DIR / "references" / "backups"

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _load_json(path: Path):
    with open(path, "r", encoding="utf-8-sig") as f:
        return json.load(f)


def _save_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def load_config():
    return _load_json(PROVIDERS_FILE)


def load_usage():
    if USAGE_LOG.exists():
        return _load_json(USAGE_LOG)
    return {"entries": [], "totalIn": 0, "totalOut": 0, "totalCost": 0.0}


def save_usage(u):
    _save_json(USAGE_LOG, u)


def providers_by_id(cfg):
    return {p["id"]: p for p in cfg["providers"]}


def find_model(cfg, model_id):
    for p in cfg["providers"]:
        for m in p.get("models", []):
            if m["id"] == model_id:
                return p, m
    return None, None


def find_provider_by_shortcut(cfg, shortcut):
    for p in cfg["providers"]:
        if p.get("shortcut") == shortcut or p["id"] == shortcut:
            return p
    return None


def api_key_for(provider):
    env = provider.get("envKey", "")
    return os.environ.get(env, "")


def has_key(provider):
    return bool(api_key_for(provider))


# ---------------------------------------------------------------------------
# Multimodal detection
# ---------------------------------------------------------------------------

_IMG_EXT = re.compile(r"\.(png|jpe?g|gif|webp|bmp|svg|mp4|avi|mov|webm)", re.I)

def is_multimodal(messages):
    for msg in messages:
        c = msg.get("content", "")
        if isinstance(c, list):
            for part in c:
                if isinstance(part, dict) and part.get("type") in ("image_url", "image", "video"):
                    return True
        if isinstance(c, str):
            if re.search(r"!\[.*?\]\(.*?\)", c) and _IMG_EXT.search(c):
                return True
            if "data:image" in c or "data:video" in c:
                return True
    return False


# ---------------------------------------------------------------------------
# API caller
# ---------------------------------------------------------------------------

def call_chat(provider, model_id, messages, timeout=120):
    """Call chat/completions. Returns (result_dict, error_string)."""
    key = api_key_for(provider)
    if not key:
        return None, f"no API key ({provider.get('envKey')})"

    base = provider["baseUrl"].rstrip("/")
    url = f"{base}/chat/completions"

    body = {"model": model_id, "messages": messages, "stream": False}
    # mimo2codex convention: max_completion_tokens for MiMo-style providers
    features = provider.get("features", {})
    if features.get("maxCompletionTokens"):
        body["max_completion_tokens"] = 4096
    else:
        body["max_tokens"] = 4096

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {key}",
    }
    try:
        req = Request(url, data=json.dumps(body).encode(), headers=headers, method="POST")
        with urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode()), None
    except HTTPError as e:
        snippet = e.read().decode("utf-8", errors="ignore")[:500]
        return None, f"HTTP {e.code}: {snippet}"
    except URLError as e:
        return None, f"conn: {e.reason}"
    except Exception as e:
        return None, str(e)


# ---------------------------------------------------------------------------
# Error classification & fallback
# ---------------------------------------------------------------------------

def classify_error(err, cfg):
    if not err:
        return None
    low = err.lower()
    for etype, keywords in cfg["routing"]["errorPatterns"].items():
        for kw in keywords:
            if kw.lower() in low:
                return etype
    return "unknown"


def build_chain(cfg, preferred_provider=None, preferred_model=None, multimodal=False):
    """Ordered list of (provider_dict, model_id) to try."""
    pmap = providers_by_id(cfg)
    routing = cfg["routing"]

    chain = []
    # 1. Preferred
    if preferred_provider and preferred_model:
        prov = pmap.get(preferred_provider)
        if prov:
            chain.append((prov, preferred_model))
    elif preferred_model:
        prov, _ = find_model(cfg, preferred_model)
        if prov:
            chain.append((prov, preferred_model))

    # 2. Fallback chain
    src = routing["multimodalFallback"] if multimodal else routing["fallbackChain"]
    for step in src:
        prov = pmap.get(step["provider"])
        if prov:
            chain.append((prov, step["model"]))

    # Dedupe
    seen = set()
    out = []
    for prov, mid in chain:
        key = f"{prov['id']}:{mid}"
        if key not in seen:
            seen.add(key)
            out.append((prov, mid))
    return out


def estimate_cost(model, n_in, n_out):
    return model.get("costPerMInput", 0) * n_in / 1e6 + model.get("costPerMOutput", 0) * n_out / 1e6


def record(provider_id, model_id, n_in, n_out, cost, ok):
    u = load_usage()
    u["entries"].append({
        "ts": datetime.now().isoformat(timespec="seconds"),
        "p": provider_id, "m": model_id,
        "in": n_in, "out": n_out, "cost": round(cost, 6), "ok": ok,
    })
    u["totalIn"] += n_in
    u["totalOut"] += n_out
    u["totalCost"] += cost
    save_usage(u)


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def cmd_status(cfg):
    print("=== api-router status ===")
    r = cfg["routing"]
    print(f"Default: {r['defaultProvider']}/{r['defaultModel']}")
    for p in cfg["providers"]:
        k = "OK" if has_key(p) else "MISSING"
        print(f"\n[{p['displayName']}] ({p['id']}/{p.get('shortcut','')})  key={k}")
        for m in p.get("models", []):
            mm = "V" if m.get("multimodal") else " "
            t = m.get("tier", "?")
            c = f"{m.get('costPerMInput',0)}/{m.get('costPerMOutput',0)}"
            ctx = f"{m.get('contextWindow',0)//1000}K"
            print(f"  [{mm}] {m['id']:<50} {t:<12} {c:<14} {ctx}")


def cmd_test(cfg):
    print("=== connectivity test ===")
    msgs = [{"role": "user", "content": "Reply: OK"}]
    for p in cfg["providers"]:
        if not has_key(p):
            print(f"[{p['id']}] SKIP (no key)")
            continue
        models = p.get("models", [])
        if not models:
            continue
        cheapest = min(models, key=lambda m: m.get("costPerMInput", 999))
        print(f"[{p['id']}] {cheapest['id']} ...", end=" ", flush=True)
        t0 = time.time()
        res, err = call_chat(p, cheapest["id"], msgs, timeout=30)
        dt = time.time() - t0
        print(f"{'OK' if res else 'FAIL'} ({dt:.1f}s)" + (f" {err[:80]}" if err else ""))


def cmd_cost(cfg):
    u = load_usage()
    budget = cfg.get("budget", {}).get("monthlyLimitCny", 100)
    print("=== cost summary ===")
    print(f"Input tokens:  {u['totalIn']:,}")
    print(f"Output tokens: {u['totalOut']:,}")
    print(f"Total cost:    {u['totalCost']:.4f} CNY")
    print(f"Budget:        {budget} CNY")
    print(f"Remaining:     {budget - u['totalCost']:.4f} CNY")
    if budget > 0:
        print(f"Usage:         {u['totalCost']/budget*100:.1f}%")
    # Per-model
    stats = {}
    for e in u.get("entries", []):
        k = f"{e['p']}/{e['m']}"
        s = stats.setdefault(k, {"n": 0, "cost": 0.0})
        s["n"] += 1
        s["cost"] += e.get("cost", 0)
    if stats:
        print("\n--- per model ---")
        for k, s in sorted(stats.items(), key=lambda x: -x[1]["cost"]):
            print(f"  {k:<55} {s['n']:>4} calls  {s['cost']:>8.4f} CNY")


def cmd_switch(cfg, target):
    pmap = providers_by_id(cfg)
    provider = None
    model_id = None

    if "/" in target:
        prefix, mid = target.split("/", 1)
        provider = pmap.get(prefix) or find_provider_by_shortcut(cfg, prefix)
        if provider:
            model_id = mid
    else:
        for p in cfg["providers"]:
            for m in p.get("models", []):
                if target in m["id"] or target == m["id"].split("/")[-1]:
                    provider = p
                    model_id = m["id"]
                    break
            if provider:
                break

    if not provider or not model_id:
        print(f"[ERR] Model '{target}' not found. Use 'status' to list.", file=sys.stderr)
        return

    # Find model config for context/max output
    model_cfg = None
    for m in provider.get("models", []):
        if m["id"] == model_id:
            model_cfg = m
            break

    config = CODEX_CONFIG.read_text(encoding="utf-8") if CODEX_CONFIG.exists() else ""

    # Update model line
    config = re.sub(r'^model\s*=.*$', f'model = "{model_id}"', config, flags=re.MULTILINE)
    config = re.sub(r'^model_provider\s*=.*$', f'model_provider = "{provider["id"]}"', config, flags=re.MULTILINE)

    if model_cfg:
        ctx = model_cfg.get("contextWindow", 1000000)
        out = model_cfg.get("maxOutput", 131072)
        config = re.sub(r'^model_context_window\s*=.*$', f'model_context_window = {ctx}', config, flags=re.MULTILINE)
        config = re.sub(r'^model_max_output_tokens\s*=.*$', f'model_max_output_tokens = {out}', config, flags=re.MULTILINE)

    # Ensure provider section exists
    section = f"[model_providers.{provider['id']}]"
    if section not in config:
        config = config.rstrip() + f"""

[model_providers.{provider['id']}]
name = "{provider['displayName']}"
base_url = "{provider['baseUrl']}"
wire_api = "{provider.get('wireApi', 'chat_completions')}"
requires_openai_auth = true
"""

    CODEX_CONFIG.write_text(config, encoding="utf-8")

    mm = "multimodal" if model_cfg and model_cfg.get("multimodal") else "text-only"
    cost = f"{model_cfg.get('costPerMInput',0)}/{model_cfg.get('costPerMOutput',0)}" if model_cfg else "?"
    print(f"Switched: {provider['id']}/{model_id}")
    print(f"  Type: {mm}  Cost: {cost} CNY/M  Config: {CODEX_CONFIG}")


def cmd_chat(cfg, messages, provider=None, model=None, verbose=False):
    mm = is_multimodal(messages)
    chain = build_chain(cfg, provider, model, multimodal=mm)
    if mm and verbose:
        print("[info] multimodal content detected", file=sys.stderr)

    pmap = providers_by_id(cfg)
    for i, (prov, mid) in enumerate(chain):
        mcfg = None
        for m in prov.get("models", []):
            if m["id"] == mid:
                mcfg = m
                break

        if mm and mcfg and not mcfg.get("multimodal"):
            if verbose:
                print(f"[skip] {prov['id']}/{mid} (no vision)", file=sys.stderr)
            continue

        if not has_key(prov):
            if verbose:
                print(f"[skip] {prov['id']} (no key)", file=sys.stderr)
            continue

        if verbose:
            print(f"[try {i+1}] {prov['id']}/{mid}", file=sys.stderr)

        res, err = call_chat(prov, mid, messages)
        if res:
            usage = res.get("usage", {})
            n_in = usage.get("prompt_tokens", 0)
            n_out = usage.get("completion_tokens", 0)
            cost = estimate_cost(mcfg or {}, n_in, n_out) if mcfg else 0
            record(prov["id"], mid, n_in, n_out, cost, True)
            if i > 0 or verbose:
                print(f"[ok] {prov['id']}/{mid} ({n_in}+{n_out} tok, {cost:.4f} CNY)", file=sys.stderr)
            content = ""
            choices = res.get("choices", [])
            if choices:
                content = choices[0].get("message", {}).get("content", "")
            return content
        else:
            etype = classify_error(err, cfg)
            record(prov["id"], mid, 0, 0, 0, False)
            if verbose:
                print(f"[fail] {prov['id']}/{mid}: {etype} - {err[:120]}", file=sys.stderr)
            # If multimodal unsupported, inject multimodal chain
            if etype == "multimodal_unsupported":
                for step in cfg["routing"]["multimodalFallback"]:
                    p = pmap.get(step["provider"])
                    if p:
                        chain.append((p, step["model"]))

    print("[ERR] All providers failed", file=sys.stderr)
    return None


def cmd_codex_gen(cfg):
    print("# api-router: add to ~/.codex/config.toml")
    print()
    for p in cfg["providers"]:
        print(f'[model_providers.{p["id"]}]')
        print(f'name = "{p["displayName"]}"')
        print(f'base_url = "{p["baseUrl"]}"')
        print(f'wire_api = "{p.get("wireApi", "chat_completions")}"')
        print(f'requires_openai_auth = true')
        print()


def cmd_backup():
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    dst = BACKUP_DIR / f"config_{ts}.toml"
    shutil.copy2(CODEX_CONFIG, dst)
    print(f"Backup: {dst}")


def cmd_restore():
    if not BACKUP_DIR.exists():
        print("[ERR] No backups"); return
    backups = sorted(BACKUP_DIR.glob("config_*.toml"), reverse=True)
    if not backups:
        print("[ERR] No backups"); return
    shutil.copy2(backups[0], CODEX_CONFIG)
    print(f"Restored: {backups[0]}")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    cfg = load_config()

    ap = argparse.ArgumentParser(description="api-router: multi-provider fallback for Codex CLI")
    sub = ap.add_subparsers(dest="cmd")

    sub.add_parser("status", help="Show providers and models")
    sub.add_parser("test", help="Test connectivity")
    sub.add_parser("cost", help="Cost summary")
    sub.add_parser("codex-gen", help="Generate config.toml snippet")
    sub.add_parser("backup", help="Backup config.toml")
    sub.add_parser("restore", help="Restore config.toml")

    sw = sub.add_parser("switch", help="Switch active model")
    sw.add_argument("target", help="model-id or shortcut/model-id")

    ch = sub.add_parser("chat", help="Chat with auto-fallback")
    ch.add_argument("message", help="Message to send")
    ch.add_argument("-m", "--model", help="Preferred model")
    ch.add_argument("-p", "--provider", help="Preferred provider id")
    ch.add_argument("-v", "--verbose", action="store_true")

    args = ap.parse_args()

    if args.cmd == "status":
        cmd_status(cfg)
    elif args.cmd == "test":
        cmd_test(cfg)
    elif args.cmd == "cost":
        cmd_cost(cfg)
    elif args.cmd == "switch":
        cmd_switch(cfg, args.target)
    elif args.cmd == "chat":
        result = cmd_chat(cfg, [{"role": "user", "content": args.message}],
                         args.provider, args.model, args.verbose)
        if result:
            print(result)
        else:
            sys.exit(1)
    elif args.cmd == "codex-gen":
        cmd_codex_gen(cfg)
    elif args.cmd == "backup":
        cmd_backup()
    elif args.cmd == "restore":
        cmd_restore()
    else:
        ap.print_help()


if __name__ == "__main__":
    main()