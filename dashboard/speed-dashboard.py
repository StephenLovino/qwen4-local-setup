# Qwen4 speed dashboard: live NInfer speeds + GPU health in a browser tab.
# From https://github.com/StephenLovino/qwen4-local-setup . Needs Python 3.9+ and an NVIDIA GPU (nvidia-smi); no packages.
# Usage: python speed-dashboard.py   (NInfer on 127.0.0.1:8091; edit NINFER below for another port)
# Reads only: NInfer's /metrics on 127.0.0.1:8091, nvidia-smi, and Windows' GPU memory counters.
# Serves the page on http://127.0.0.1:8099 (this PC only). Close the window to stop.
import json, subprocess, sys, threading, time, urllib.request, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

NINFER = "http://127.0.0.1:8091/metrics"
PORT = 8099
DEMO = "--demo" in sys.argv   # show the example data in ./example-data (read-only) instead of your own history
if DEMO:
    PORT = 8097
NO_WINDOW = 0x08000000  # CREATE_NO_WINDOW: no console flashes

state = {"ninfer": None, "gpu": None, "spill_mb": None, "history": [], "totals": None}
import os
TOTALS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "speed-dashboard-totals.json")
try:
    with open(TOTALS_FILE, encoding="utf-8") as f:
        totals = json.load(f)
except Exception:
    totals = {"read": 0, "reused": 0, "written": 0, "since": time.strftime("%Y-%m-%d"), "fresh": True}
state["totals"] = totals
HISTORY_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "speed-dashboard-history.json")
try:
    with open(HISTORY_FILE, encoding="utf-8") as f:
        days = json.load(f)
    history_fresh = False
except Exception:
    days, history_fresh = {}, True
EXAMPLE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "example-data")
if DEMO:
    def _ex(name):
        with open(os.path.join(EXAMPLE_DIR, name), encoding="utf-8") as f:
            return json.load(f)
    totals, days, history_fresh = _ex("totals.json"), _ex("history.json"), False
    state["totals"] = totals
    state["demo"] = _ex("info.json").get("banner", "Example data")
DAY_KEYS = ("read", "reused", "written", "requests", "dsec", "psec")


def today_rec():
    # in demo mode the live readings go nowhere, so the example data stays as it is
    if DEMO:
        return {"read": 0, "reused": 0, "written": 0, "requests": 0, "dsec": 0.0, "psec": 0.0, "busy_sec": 0,
                "temp_max": None}
    return day_rec(time.strftime("%Y-%m-%d"))


def day_rec(d):
    return days.setdefault(d, {"read": 0, "reused": 0, "written": 0, "requests": 0, "dsec": 0.0, "psec": 0.0,
                               "busy_sec": 0, "temp_max": None})
lock = threading.Lock()


def read_metrics():
    try:
        with urllib.request.urlopen(NINFER, timeout=2) as r:
            text = r.read().decode("utf-8", "replace")
    except Exception:
        return None
    m = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        k, _, v = line.rpartition(" ")
        try:
            m[k] = float(v)
        except ValueError:
            pass
    return m


def read_gpu():
    q = ("temperature.gpu,fan.speed,power.draw,power.limit,clocks.sm,utilization.gpu,memory.used,memory.total,"
         "clocks_throttle_reasons.hw_thermal_slowdown,clocks_throttle_reasons.sw_thermal_slowdown,name")
    try:
        out = subprocess.run(["nvidia-smi", f"--query-gpu={q}", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=5, creationflags=NO_WINDOW).stdout
        v = [x.strip() for x in out.splitlines()[0].split(",")]
        num = lambda s: float(s) if s.replace(".", "", 1).isdigit() else None
        return {"temp": num(v[0]), "fan": num(v[1]), "power": num(v[2]), "power_limit": num(v[3]),
                "clock": num(v[4]), "load": num(v[5]), "vram_used": num(v[6]), "vram_total": num(v[7]),
                "heat_slowdown": "Active" in (v[8], v[9]), "name": v[10]}
    except Exception:
        return None


def read_spill():
    # How much of NInfer sits in shared (system) memory instead of VRAM. Slow to read, so every 10 s.
    ps = ("$p=(Get-Process ninfer-serve -ErrorAction SilentlyContinue|Select-Object -First 1).Id;"
          "if($p){$s=(Get-Counter '\\GPU Process Memory(*)\\Shared Usage' -ErrorAction SilentlyContinue).CounterSamples|"
          "Where-Object{$_.InstanceName -match \"pid_$p`_\"}|Measure-Object CookedValue -Sum;"
          "[math]::Round($s.Sum/1MB)}")
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True,
                             timeout=20, creationflags=NO_WINDOW).stdout.strip()
        return float(out) if out else None
    except Exception:
        return None


def poller():
    prev, last_decode, last_prefill, last_accept = None, None, None, None
    seen, last_save = None, 0.0
    tot = {"read": 0, "reused": 0, "written": 0} if DEMO else totals
    hseen, last_tick = None, None
    global history_fresh
    while True:
        t = time.time()
        m = read_metrics()
        g = read_gpu()
        n = None
        if m:
            g_ = lambda k: m.get(k, 0.0)
            decode = prefill = accept = None
            phase = "idle"
            if prev:
                dtok, dsec = g_("llamacpp:tokens_predicted_total") - prev["tok"], g_("llamacpp:tokens_predicted_seconds_total") - prev["tsec"]
                ptok, psec = g_("llamacpp:prompt_tokens_total") - prev["ptok"], g_("llamacpp:prompt_seconds_total") - prev["psec"]
                dr, da = g_("ninfer:draft_tokens_total") - prev["dr"], g_("ninfer:draft_accepted_tokens_total") - prev["da"]
                if dtok > 0 and dsec > 0.05:
                    decode = dtok / dsec; last_decode = decode
                if ptok > 0 and psec > 0.05:
                    prefill = ptok / psec; last_prefill = prefill
                if dr > 0:
                    accept = 100 * da / dr; last_accept = accept
                if g_("llamacpp:requests_processing") > 0:
                    phase = "writing" if dtok > 0 and dtok >= ptok / 20 else ("reading" if ptok > 0 else "busy")
            prev = {"tok": g_("llamacpp:tokens_predicted_total"), "tsec": g_("llamacpp:tokens_predicted_seconds_total"),
                    "ptok": g_("llamacpp:prompt_tokens_total"), "psec": g_("llamacpp:prompt_seconds_total"),
                    "dr": g_("ninfer:draft_tokens_total"), "da": g_("ninfer:draft_accepted_tokens_total")}
            dr_all = g_("ninfer:draft_tokens_total")
            n = {"phase": phase, "decode": decode, "prefill": prefill,
                 "last_decode": last_decode, "last_prefill": last_prefill, "last_accept": last_accept,
                 "avg_decode": g_("llamacpp:predicted_tokens_seconds"), "avg_prefill": g_("llamacpp:prompt_tokens_seconds"),
                 "accept_all": (100 * g_("ninfer:draft_accepted_tokens_total") / dr_all) if dr_all else None,
                 "processing": g_("llamacpp:requests_processing"), "waiting": g_("llamacpp:requests_deferred"),
                 "requests": g_("ninfer:requests_total"), "failed": g_("ninfer:requests_failed_total"),
                 "kv_tokens": g_("llamacpp:kv_cache_tokens"), "kv_ratio": g_("llamacpp:kv_cache_usage_ratio"),
                 "uptime": g_("ninfer:uptime_seconds"),
                 "written": g_("llamacpp:tokens_predicted_total"), "read": g_("llamacpp:prompt_tokens_total"),
                 "reused": g_("ninfer:reused_prompt_tokens_total")}
            cur = {"read": g_("llamacpp:prompt_tokens_total"), "reused": g_("ninfer:reused_prompt_tokens_total"),
                   "written": g_("llamacpp:tokens_predicted_total")}
            with lock:
                for k, v in cur.items():
                    # first look: count this NInfer run's work only on the very first use (no totals file yet)
                    base = seen[k] if seen else (0 if tot.get("fresh") else v)
                    tot[k] += (v - base) if v >= base else v  # counter went down = NInfer restarted
            seen = cur
            tot.pop("fresh", None)
            hcur = {"read": cur["read"], "reused": cur["reused"], "written": cur["written"],
                    "requests": g_("ninfer:requests_total"), "dsec": g_("llamacpp:tokens_predicted_seconds_total"),
                    "psec": g_("llamacpp:prompt_seconds_total")}
            with lock:
                rec = today_rec()
                for k, v in hcur.items():
                    base = hseen[k] if hseen else (0 if history_fresh else v)
                    rec[k] += (v - base) if v >= base else v
                if g_("llamacpp:requests_processing") > 0:
                    rec["busy_sec"] += 1
            hseen, history_fresh = hcur, False
            if not DEMO and time.time() - last_save > 30:
                try:
                    with open(TOTALS_FILE, "w", encoding="utf-8") as f:
                        json.dump(totals, f)
                    with lock:
                        snap = json.dumps(days)
                    with open(HISTORY_FILE + ".tmp", "w", encoding="utf-8") as f:
                        f.write(snap)
                    os.replace(HISTORY_FILE + ".tmp", HISTORY_FILE)
                    last_save = time.time()
                except Exception:
                    pass
        else:
            prev = None
        with lock:
            if g and g.get("temp") is not None:
                rec = today_rec()
                rec["temp_max"] = max(rec["temp_max"] or 0, g["temp"])
                if g.get("power") is not None:
                    wh = g["power"] * (time.time() - last_tick) / 3600 if last_tick else 0.0
                    rec["gpu_wh"] = rec.get("gpu_wh", 0.0) + wh
                    if n and n.get("processing", 0) > 0:
                        rec["busy_wh"] = rec.get("busy_wh", 0.0) + wh
            last_tick = time.time()
            state["ninfer"], state["gpu"] = n, g
            state["history"].append({"t": t, "decode": n and n["decode"], "prefill": n and n["prefill"],
                                     "temp": g and g["temp"]})
            state["history"] = state["history"][-300:]  # 5 minutes
        time.sleep(max(0.0, 1.0 - (time.time() - t)))


CODEX = os.path.join(os.path.expanduser("~"), ".codex")
chats_cache = {}   # path -> (mtime, size, record)
chats_state = {"list": [], "scanned": None}


def parse_session(path):
    rec = {"id": None, "cwd": None, "model": None, "started": None, "last": None, "requests": 0,
           "input": 0, "cached": 0, "output": 0, "reasoning": 0, "peak_ctx": 0, "window": None, "compactions": 0}
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if '"session_meta"' in line and rec["id"] is None:
                try:
                    pl = json.loads(line)["payload"]
                    rec["id"], rec["cwd"], rec["started"] = pl.get("id"), pl.get("cwd"), pl.get("timestamp")
                except Exception:
                    pass
            elif '"turn_context"' in line and rec["model"] is None:
                try:
                    rec["model"] = json.loads(line)["payload"].get("model")
                except Exception:
                    pass
            elif '"token_count"' in line:
                try:
                    o = json.loads(line)
                    info = o["payload"].get("info")
                    if not info:
                        continue
                    tot, last = info.get("total_token_usage") or {}, info.get("last_token_usage") or {}
                    rec["requests"] += 1
                    rec["last"] = o.get("timestamp")
                    for k_src, k in (("input_tokens", "input"), ("cached_input_tokens", "cached"),
                                     ("output_tokens", "output"), ("reasoning_output_tokens", "reasoning")):
                        rec[k] = max(rec[k], tot.get(k_src, 0) or 0)
                    rec["peak_ctx"] = max(rec["peak_ctx"], (last.get("input_tokens", 0) or 0) + (last.get("output_tokens", 0) or 0))
                    rec["window"] = info.get("model_context_window") or rec["window"]
                except Exception:
                    pass
            elif '"context_compacted"' in line or '"compacted"' in line:
                rec["compactions"] += 1
    return rec


def chats_poller():
    import glob
    while True:
        try:
            titles = {}
            try:
                with open(os.path.join(CODEX, "session_index.jsonl"), encoding="utf-8", errors="replace") as f:
                    for line in f:
                        try:
                            o = json.loads(line)
                            titles[o["id"]] = o.get("thread_name")
                        except Exception:
                            pass
            except Exception:
                pass
            out = []
            for path in glob.glob(os.path.join(CODEX, "sessions", "*", "*", "*", "rollout-*.jsonl")):
                try:
                    st = os.stat(path)
                except OSError:
                    continue
                c = chats_cache.get(path)
                if not c or c[0] != st.st_mtime or c[1] != st.st_size:
                    c = (st.st_mtime, st.st_size, parse_session(path))
                    chats_cache[path] = c
                r = dict(c[2])
                if r["requests"] == 0:
                    continue
                r["title"] = titles.get(r["id"]) or "(untitled chat)"
                r["project"] = os.path.basename((r["cwd"] or "").rstrip("\\/")) or "–"
                r.pop("cwd", None)
                out.append(r)
            out.sort(key=lambda r: r["last"] or "", reverse=True)
            with lock:
                chats_state["list"], chats_state["scanned"] = out, time.time()
        except Exception:
            pass
        time.sleep(30)


def spill_poller():
    while True:
        s = read_spill()
        with lock:
            state["spill_mb"] = s
        time.sleep(10)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith("/api/chats"):
            with lock:
                body = json.dumps(chats_state).encode()
            ctype = "application/json"
        elif self.path.startswith("/api/history"):
            with lock:
                body = json.dumps(days).encode()
            ctype = "application/json"
        elif self.path.startswith("/api"):
            with lock:
                state["today"] = None if DEMO else days.get(time.strftime("%Y-%m-%d"))
                body = json.dumps(state).encode()
            ctype = "application/json"
        elif self.path in ("/", "/index.html"):
            body, ctype = PAGE.encode("utf-8"), "text/html; charset=utf-8"
        else:
            self.send_response(404); self.end_headers(); return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Qwen4 speed</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{--bg:#0d0f12;--card:#161a1f;--line:#252b33;--text:#e8ebef;--dim:#8a939f;--green:#3fcf8e;--yellow:#f2c94c;--red:#ff6b6b;--blue:#5aa9ff;--violet:#a98bff}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:14px/1.4 "Segoe UI",system-ui,sans-serif;padding:20px}
h1{font-size:18px;font-weight:600;margin:0}.top{display:flex;align-items:center;gap:12px;margin-bottom:16px;flex-wrap:wrap}
.pill{padding:3px 10px;border-radius:99px;font-size:12px;font-weight:600;background:var(--line);color:var(--dim)}
.pill.writing{background:#173d2c;color:var(--green)}.pill.reading{background:#14304f;color:var(--blue)}.pill.off{background:#4a1d1d;color:var(--red)}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:14px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px}
.card h2{font-size:12px;text-transform:uppercase;letter-spacing:.06em;color:var(--dim);margin:0 0 8px;font-weight:600}
.gauge{display:block;margin:0 auto;width:100%;max-width:240px}
.big{font-size:34px;font-weight:700;text-anchor:middle;fill:var(--text);font-variant-numeric:tabular-nums}
.unit{font-size:12px;text-anchor:middle;fill:var(--dim)}
.sub{text-align:center;color:var(--dim);font-size:12px;margin-top:2px}
.rows div{display:flex;justify-content:space-between;padding:5px 0;border-bottom:1px solid var(--line);font-variant-numeric:tabular-nums}
.rows div:last-child{border:0}.rows span:first-child{color:var(--dim)}
.warn{margin-top:14px;padding:12px 14px;border-radius:10px;background:#3a1a1a;border:1px solid #6b2a2a;color:#ffc9c9;display:none}
canvas{width:100%;height:140px;display:block}.legend{display:flex;gap:14px;font-size:12px;color:var(--dim);margin-top:6px}
.dot{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:5px}
.wide{grid-column:1/-1}
.tabs{display:flex;gap:6px;margin-left:auto}.tab{background:var(--card);border:1px solid var(--line);color:var(--dim);padding:6px 14px;border-radius:8px;cursor:pointer;font:600 13px "Segoe UI",sans-serif}
.tab.on{color:var(--text);border-color:var(--blue)}
.mnav{display:flex;align-items:center;gap:10px;margin-bottom:14px}.mnav button{background:var(--card);border:1px solid var(--line);color:var(--text);border-radius:8px;padding:4px 12px;cursor:pointer;font-size:15px}
.mnav h3{margin:0;font-size:16px;min-width:150px;text-align:center}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin-bottom:14px}
.tile{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px}.tile .k{color:var(--dim);font-size:12px}.tile .v{font-size:22px;font-weight:700;margin-top:2px;font-variant-numeric:tabular-nums}.tile .d{font-size:11.5px;color:var(--dim)}
table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums;font-size:13px}th,td{padding:6px 8px;border-bottom:1px solid var(--line);text-align:right}th{color:var(--dim);font-weight:600;font-size:12px}th:first-child,td:first-child{text-align:left}
tr.sel td{background:#1b2633}tr.click{cursor:pointer}tr.click:hover td{background:#1a2029}
#bars{width:100%;height:170px;display:block}
#ctable td,#ctable th{white-space:nowrap}.card:has(#ctable){overflow-x:auto}
.cost{display:grid;grid-template-columns:1.4fr repeat(4,1fr);font-variant-numeric:tabular-nums}
.cost div{padding:6px 8px;border-bottom:1px solid var(--line)}.cost .h{color:var(--dim);font-size:12px}.cost .r{text-align:right}
.cost .tot{font-weight:700;color:var(--green)}
.i{position:relative;display:inline-flex;align-items:center;justify-content:center;width:15px;height:15px;border-radius:50%;border:1px solid #4b5563;color:#8a939f;font:600 10px/1 Georgia,serif;font-style:italic;margin-left:6px;cursor:help;vertical-align:1px;text-transform:none;letter-spacing:0}
.i:hover{border-color:var(--blue);color:var(--blue)}
.i .tip{display:none;position:absolute;top:20px;left:-10px;z-index:9;width:320px;padding:10px 12px;border-radius:8px;background:#20262e;border:1px solid #333c47;color:var(--text);font:400 12.5px/1.45 "Segoe UI",system-ui,sans-serif;box-shadow:0 8px 24px #0008}
.i:hover .tip{display:block}.tip b{color:#fff}
</style></head><body>
<div class="top"><h1>Qwen4 local · speed monitor</h1><span id="phase" class="pill">connecting…</span><span id="sub" class="pill"></span><div class="tabs"><button class="tab on" id="t-live" onclick="view('live')">Live</button><button class="tab" id="t-hist" onclick="view('hist')">History</button><button class="tab" id="t-chats" onclick="view('chats')">Chats</button></div></div>
<div id="demo" style="display:none;margin:-4px 0 14px;padding:10px 14px;border-radius:10px;background:#1b2633;border:1px solid #2c4a6b;color:#cfe3ff;font-size:13px"></div>
<div id="live">
<div class="grid">
 <div class="card"><h2>Writing speed (decode)<span class="i">i<span class="tip"><b>How fast the model writes its reply</b>, in tokens per second (1 token ≈ ¾ of a word). This is how fast text streams in once it starts.<br><br>Example (RTX 5060 Ti 16 GB, 2-bit model, MTP): <b>~130–180</b> on explanations and thinking, <b>200–245</b> on code and tool calls. Much lower than your usual can mean VRAM spill.<br><br><b>Hosted AI for comparison</b> (rough, varies by provider and load):<br>• Big frontier models (top ChatGPT / Claude / Gemini tiers): <b>~40–100 tok/s</b><br>• Fast "mini / flash" tiers: <b>~100–250 tok/s</b><br>• Special speed hardware (Groq, Cerebras): <b>500–2,000+</b><br>So writing here is as fast as or faster than most big hosted models.<br><br>Faded = nothing writing right now; it shows the last reply.</span></span></h2><svg class="gauge" viewBox="0 0 200 130" id="g-decode"></svg><div class="sub" id="decode-sub"></div></div>
 <div class="card"><h2>Reading speed (prefill)<span class="i">i<span class="tip"><b>How fast the model reads the conversation</b> before it answers: instructions, tool list, files and earlier messages.<br><br>Example (RTX 5060 Ti 16 GB): <b>~1,600–1,800 tok/s</b>, so a full 40K-token read takes ~25 s; that is the wait before the first word.<br><br>Usually only new messages are read, because the rest is reused from cache. Long reads happen after a restart, after Codex compacts, or when a 3rd session pushes one out.<br><br><b>Hosted AI for comparison:</b> data-centre GPUs read roughly <b>5,000–50,000+ tok/s</b>, and cache repeated prompts, so the wait before the first word is usually <b>~0.5–3 s</b> even for long chats. <b>This is where local is clearly slower</b>: a cold 40K read takes ~25 s here.</span></span></h2><svg class="gauge" viewBox="0 0 200 130" id="g-prefill"></svg><div class="sub" id="prefill-sub"></div></div>
 <div class="card"><h2>GPU temperature<span class="i">i<span class="tip"><b>The graphics card's core temperature.</b><br><br>Typical: <b>~65–80 °C</b> during AI work, depending on the card and case.<br>Yellow from 80 °C, red from 85 °C.<br><br>"Heat slowdown: YES" in the GPU panel is the real danger sign: the card is cutting its own speed to cool off.</span></span></h2><svg class="gauge" viewBox="0 0 200 130" id="g-temp"></svg><div class="sub" id="temp-sub"></div></div>
 <div class="card"><h2>Model<span class="i">i<span class="tip"><b>Drafts accepted (MTP):</b> share of the drafter's guesses the model agreed with on the last finished reply. Higher = faster. Code 75–93%, prose 30–70%.<br><br><b>Conversation in memory:</b> tokens the model is holding (max 131K).<br><br><b>Reused from cache:</b> tokens it did not have to re-read, which saved time.</span></span></h2><div class="rows" id="model"></div></div>
 <div class="card"><h2>GPU<span class="i">i<span class="tip"><b>Load:</b> how busy the card is.<br><b>Power:</b> close to the card's limit when working well. Low power while "writing" = spill.<br><b>VRAM:</b> the card's own fast memory. The model needs nearly all of it.<br><b>NInfer in system RAM:</b> some GB is normal (NInfer keeps caches there on purpose, more with a longer context). Note your usual number; noticeably more can mean it spilled out of VRAM, which makes everything ~8× slower.</span></span></h2><div class="rows" id="gpu"></div></div>
 <div class="card wide"><h2>If you paid a cloud API for this<span class="i">i<span class="tip"><b>What the same work would cost on a pay-per-token API</b>, using each provider's standard list prices in US$ per million tokens (input / cache read / output), checked on their official pricing pages on 10 Dec 2026.<br><br><b>Read</b> = new prompt tokens (input price).<br><b>Reused</b> = tokens served from cache (cheaper cache-read price).<br><b>Written</b> = reply + thinking tokens (output price).<br><br><b>OpenAI:</b> short-context rates (prompts up to 272K tokens; Codex stays below that).<br><b>DeepSeek:</b> off-peak rates. Weekday peak hours (01–04 and 06–10 UTC) cost 2×.<br><b>Haiku 5.5 cache price</b> is an estimate (10% of input).<br><br>Rough guide only: a cloud model would use a different number of tokens, and other providers price differently. Locally you pay only electricity (see GPU energy).</span></span></h2><div class="cost" id="cost"></div><div class="sub" id="cost-sub" style="text-align:left;margin-top:8px"></div></div>
 <div class="card wide"><h2>Last 5 minutes</h2><canvas id="chart"></canvas>
  <div class="legend"><span><i class="dot" style="background:var(--green)"></i>writing tok/s</span><span><i class="dot" style="background:var(--blue)"></i>reading tok/s ÷10</span><span><i class="dot" style="background:var(--yellow)"></i>GPU °C</span></div></div>
</div>
<div class="warn" id="warn"></div>
</div>
<div id="chats" style="display:none">
 <div class="mnav"><span style="color:var(--dim);font-size:13px">Price as:</span><select id="psel2" onchange="PSEL=+this.value;localStorage.setItem('psel',PSEL);drawChats()" style="background:var(--card);color:var(--text);border:1px solid var(--line);border-radius:8px;padding:5px 8px;font:13px 'Segoe UI'"></select>
  <label style="color:var(--dim);font-size:13px;margin-left:14px"><input type="checkbox" id="onlyLocal" checked onchange="drawChats()"> local model only</label><label style="color:var(--dim);font-size:13px;margin-left:14px" title="Replace chat titles and project names, e.g. before sharing a screenshot"><input type="checkbox" id="hideNames" onchange="localStorage.setItem('hideNames',this.checked?1:0);drawChats()"> hide names</label>
  <select id="crange" onchange="drawChats()" style="background:var(--card);color:var(--text);border:1px solid var(--line);border-radius:8px;padding:5px 8px;font:13px 'Segoe UI';margin-left:10px"><option value="7">Last 7 days</option><option value="30" selected>Last 30 days</option><option value="0">All time</option></select>
  <span class="i">i<span class="tip"><b>One row per Codex chat</b>, read from Codex's own session logs (~/.codex/sessions). These count every request the way an API bills it: the whole conversation is sent each time, and the repeated part is <b>cached</b> (much cheaper).<br><br><b>New input</b> = prompt tokens not in cache. <b>Cached</b> = repeated prompt tokens. <b>Output</b> = replies + thinking (thinking shown in brackets).<br><b>Peak context</b> = the largest single request; 131K is the local limit.<br><br>Includes chats from before the dashboard existed. Updates every 30 s.</span></span></div>
 <div class="tiles" id="ctiles"></div>
 <div class="card"><h2>Chats</h2><table id="ctable"></table></div>
</div>
<div id="hist" style="display:none">
 <div class="mnav"><button onclick="moveMonth(-1)">‹</button><h3 id="mname"></h3><button onclick="moveMonth(1)">›</button><span style="margin-left:18px;color:var(--dim);font-size:13px">Price as:</span><select id="psel" onchange="PSEL=+this.value;localStorage.setItem('psel',PSEL);drawHist()" style="background:var(--card);color:var(--text);border:1px solid var(--line);border-radius:8px;padding:5px 8px;font:13px 'Segoe UI'"></select>
  <span class="i">i<span class="tip"><b>History</b> is saved every 30 s to <b>speed-dashboard-history.json</b> next to the dashboard, one entry per day. It is only recorded while the dashboard window is open, so keep it running while you work.<br><br><b>Est. cost</b> = the same tokens at the list prices of the model picked in "Price as" (Anthropic, OpenAI or DeepSeek). The tiles also show the cheapest and most expensive of the listed models.<br><b>Busy</b> = time the model was reading or writing.<br><b>GPU energy</b> = the graphics card's own power draw, added up every second (the whole PC uses more: CPU, monitors, etc.). Click the tile to set your price per kWh.<br><b>Writing / reading speed</b> = average over the whole day.</span></span></div>
 <div class="tiles" id="mtiles"></div>
 <div class="card" style="margin-bottom:14px"><h2 id="barsTitle">Est. API cost per day</h2><canvas id="bars"></canvas></div>
 <div class="card" style="margin-bottom:14px"><h2>Days</h2><table id="dtable"></table></div>
 <div class="card"><h2>Months compared</h2><table id="mtable"></table></div>
</div>
<script>
const $=id=>document.getElementById(id);
const fmt=(x,d=0)=>x==null||isNaN(x)?"–":Number(x).toLocaleString(undefined,{maximumFractionDigits:d,minimumFractionDigits:d});
function gauge(el,val,max,label,color,ghost){
  const a0=Math.PI,a1=0,r=80,cx=100,cy=105,f=Math.max(0,Math.min(1,(val||0)/max));
  const pt=a=>[cx+r*Math.cos(a),cy-r*Math.sin(a)], [sx,sy]=pt(a0),[ex,ey]=pt(a1),[vx,vy]=pt(a0-(a0-a1)*f);
  let ticks="";for(let i=0;i<=4;i++){const a=a0-(a0-a1)*i/4,[x1,y1]=[cx+(r+8)*Math.cos(a),cy-(r+8)*Math.sin(a)],[x2,y2]=[cx+(r+14)*Math.cos(a),cy-(r+14)*Math.sin(a)];
    ticks+=`<line x1="${x1}" y1="${y1}" x2="${x2}" y2="${y2}" stroke="#3a424d" stroke-width="2"/>`}
  el.innerHTML=`<path d="M${sx} ${sy} A${r} ${r} 0 0 1 ${ex} ${ey}" fill="none" stroke="#252b33" stroke-width="14" stroke-linecap="round"/>`+
   (f>0?`<path d="M${sx} ${sy} A${r} ${r} 0 0 1 ${vx} ${vy}" fill="none" stroke="${color}" stroke-width="14" stroke-linecap="round" opacity="${ghost?0.35:1}"/>`:"")+ticks+
   `<text x="100" y="98" class="big" style="opacity:${ghost?0.45:1}">${label}</text><text x="100" y="122" class="unit">0 · · · ${fmt(max)}</text>`;
}
function rows(el,list){el.innerHTML=list.map(([k,v,c])=>`<div><span>${k}</span><span style="color:${c||'inherit'}">${v}</span></div>`).join("")}
function dur(s){if(s==null)return"–";s=Math.round(s);const h=Math.floor(s/3600),m=Math.floor(s%3600/60);return h?`${h}h ${m}m`:m?`${m}m ${s%60}s`:`${s}s`}
const PRICES=[
 ["Anthropic","Claude Opus 5.5",4,0.20,20],["Anthropic","Claude Sonnet 5.5",2,0.10,10],["Anthropic","Claude Haiku 5.5",0.10,0.01,0.50],
 ["OpenAI","GPT-6.2 Astra",8,0.40,40],["OpenAI","GPT-6.2 Sol",2,0.10,10],["OpenAI","GPT-6.1 Terra",1,0.05,5],["OpenAI","GPT-6 Luna",0.10,0.01,0.50],
 ["DeepSeek","DeepSeek V4 Pro",0.66,0.022,1.98],["DeepSeek","DeepSeek Flash",0.15,0.003,0.60]];
const priceOf=(P,d)=>d.read/1e6*P[2]+d.reused/1e6*P[3]+d.written/1e6*P[4];
function costRows(tk){const r=tk.read/1e6,c=tk.reused/1e6,w=tk.written/1e6;
  let last="";return PRICES.map(([pv,n,i,cr,o])=>{const head=pv!==last?`<div class="h" style="grid-column:1/-1;padding-top:12px;color:var(--text)">${pv}</div>`:"";last=pv;
  return head+`<div>${n} <span style="color:var(--dim);font-size:11px">$${i} / $${cr} / $${o}</span></div><div class="r">$${fmt(r*i,2)}</div><div class="r">$${fmt(c*cr,2)}</div><div class="r">$${fmt(w*o,2)}</div><div class="r tot">$${fmt(r*i+c*cr+w*o,2)}</div>`}).join("")}
function costs(s){const n=s.ninfer,T=s.totals;if(!T){$("cost").innerHTML="";return}
  $("cost").innerHTML=`<div class="h">All time (since ${T.since})</div><div class="h r">Read<br>${fmt(T.read/1e6,2)}M tok</div><div class="h r">Reused<br>${fmt(T.reused/1e6,2)}M tok</div><div class="h r">Written<br>${fmt(T.written/1e6,2)}M tok</div><div class="h r">Total</div>`+costRows(T);
  $("cost-sub").textContent=(n?`This NInfer run alone (${dur(n.uptime)}): about $${fmt(priceOf(PRICES[0],n),2)} at Opus 5.5, $${fmt(priceOf(PRICES[3],n),2)} at GPT-6.2 Astra, $${fmt(priceOf(PRICES[7],n),2)} at DeepSeek V4 Pro prices. `:"")+"Prices shown: input / cache read / output, US$ per million tokens. All-time counts start from when the dashboard first ran.";}
function chart(hist){
  const c=$("chart"),dpr=devicePixelRatio||1,w=c.clientWidth,h=c.clientHeight;c.width=w*dpr;c.height=h*dpr;
  const x=c.getContext("2d");x.scale(dpr,dpr);x.clearRect(0,0,w,h);const max=300,n=300;
  x.strokeStyle="#252b33";x.lineWidth=1;for(const v of [100,200]){const y=h-v/max*h;x.beginPath();x.moveTo(0,y);x.lineTo(w,y);x.stroke();x.fillStyle="#4b5563";x.font="10px Segoe UI";x.fillText(v,2,y-2)}
  const now=Date.now()/1000;
  const line=(key,color,scale)=>{x.strokeStyle=color;x.lineWidth=1.8;x.beginPath();let on=false;
    for(const p of hist){const v=p[key];const px=w-(now-p.t)/n*w;if(v==null){on=false;continue}const py=h-Math.min(v*scale,max)/max*h;on?x.lineTo(px,py):x.moveTo(px,py);on=true}x.stroke()};
  line("prefill","#5aa9ff",0.1);line("temp","#f2c94c",1);line("decode","#3fcf8e",1);
}
async function tick(){
  let s;try{s=await (await fetch("/api",{cache:"no-store"})).json()}catch(e){$("phase").className="pill off";$("phase").textContent="dashboard stopped";return}
  if(s.demo&&$("demo").style.display==="none"){$("demo").style.display="block";$("demo").textContent=s.demo;$("crange").value="0";if(CHATS)drawChats()}
  const n=s.ninfer,g=s.gpu,warn=[];
  if(!n){$("phase").className="pill off";$("phase").textContent="NInfer not running";$("sub").textContent="";}
  else{const p=n.phase;$("phase").className="pill "+(p==="writing"?"writing":p==="reading"?"reading":"");
    $("phase").textContent=p==="writing"?"● writing":p==="reading"?"● reading prompt":p==="busy"?"● busy":"idle";
    $("sub").textContent=n.waiting>0?`${fmt(n.waiting)} waiting`:`${fmt(n.processing)} running`;}
  const dLive=n&&n.decode!=null, pLive=n&&n.prefill!=null;
  const dv=n?(dLive?n.decode:n.last_decode):null, pv=n?(pLive?n.prefill:n.last_prefill):null;
  gauge($("g-decode"),dv,300,fmt(dv),dv!=null&&dv<60?"#ff6b6b":"#3fcf8e",!dLive);
  $("decode-sub").textContent=n?(dLive?"live tok/s":"last reply, tok/s")+` · average ${fmt(n.avg_decode)}`:"";
  gauge($("g-prefill"),pv,2500,fmt(pv),pv!=null&&pv<500?"#ff6b6b":"#5aa9ff",!pLive);
  $("prefill-sub").textContent=n?(pLive?"live tok/s":"last read, tok/s")+` · average ${fmt(n.avg_prefill)}`:"";
  const t=g&&g.temp, tc=t==null?"#8a939f":t>=85?"#ff6b6b":t>=80?"#f2c94c":"#3fcf8e";
  gauge($("g-temp"),t,100,t==null?"–":fmt(t)+"°",tc,false);
  $("temp-sub").textContent=g?(g.heat_slowdown?"SLOWING DOWN FROM HEAT":t>=85?"hot for AI work":t>=80?"warmer than usual":"normal"):"nvidia-smi not answering";
  if(n){const acc=n.last_accept;
    rows($("model"),[["Drafts accepted (MTP)",acc==null?"–":fmt(acc)+"%",acc!=null&&acc<40?"#f2c94c":null],
      ["Accepted, since start",n.accept_all==null?"–":fmt(n.accept_all)+"%"],
      ["Conversation in memory",`${fmt(n.kv_tokens)} tok (${fmt(n.kv_ratio*100)}%)`],
      ["Requests done",`${fmt(n.requests)}${n.failed?` · ${fmt(n.failed)} failed`:""}`,n.failed?"#ff6b6b":null],
      ["Tokens written / read",`${fmt(n.written)} / ${fmt(n.read)}`],
      ["Reused from cache",`${fmt(n.reused)} tok`],["Running for",dur(n.uptime)]]);}
  else rows($("model"),[["Status","start NInfer with the MTP launcher","#ff6b6b"]]);
  const spill=s.spill_mb;
  if(g){const vp=g.vram_used/g.vram_total*100;
    rows($("gpu"),[["Card",g.name],["Load",fmt(g.load)+"%"],["Power",`${fmt(g.power)} / ${fmt(g.power_limit)} W`],
      ["Clock",fmt(g.clock)+" MHz"],["Fan",fmt(g.fan)+"%",g.fan>=90?"#f2c94c":null],
      ["VRAM",`${fmt(g.vram_used/1024,1)} / ${fmt(g.vram_total/1024,1)} GB`,vp>98?"#f2c94c":null],
      ["NInfer in system RAM",spill==null?"–":fmt(spill/1024,1)+" GB"+(spill>6500?" (check for spill)":""),spill>6500?"#f2c94c":null],
      ["Heat slowdown",g.heat_slowdown?"YES":"no",g.heat_slowdown?"#ff6b6b":"#3fcf8e"],
      ["GPU energy today",s.today&&s.today.gpu_wh!=null?`${fmt(s.today.gpu_wh/1000,2)} kWh${RATE?` · ${CURSYM}${fmt(s.today.gpu_wh/1000*RATE,2)}`:""}`:"–"]]);
    if(g.heat_slowdown)warn.push("The GPU is slowing itself down from heat. Check airflow, dust and fans.");
    else if(t>=85)warn.push(`GPU at ${t} °C, hot for AI work. If it keeps climbing, stop and check cooling.`);}
  if(n&&n.processing>0&&n.decode!=null&&n.decode<60&&g&&g.power<90)
    warn.push("Writing is very slow while the GPU is barely working. NInfer has probably spilled out of VRAM: close GPU-heavy apps (Chrome with graphics acceleration, games, video editors) and restart NInfer.");
  $("warn").style.display=warn.length?"block":"none";$("warn").innerHTML=warn.map(w=>"⚠ "+w).join("<br>");
  chart(s.history);costs(s);
}
let VIEW="live",HIST=null,MON=new Date().toISOString().slice(0,7);
let PSEL=+(localStorage.getItem("psel")||0);
let RATE=+(localStorage.getItem("kwhRate")||0), CURSYM=localStorage.getItem("kwhSym")||"$";
function setRate(){const v=prompt("Your electricity price per kWh (just the number, e.g. 12.5). Leave empty to hide cost.",RATE||"");if(v===null)return;
  RATE=parseFloat(v)||0;localStorage.setItem("kwhRate",RATE);const s=prompt("Currency symbol:",CURSYM);if(s){CURSYM=s;localStorage.setItem("kwhSym",s)}drawHist()}const CUR=d=>priceOf(PRICES[PSEL],d);
const tk=x=>x>=1e6?fmt(x/1e6,2)+"M":x>=1e3?fmt(x/1e3,0)+"K":fmt(x);
function hrs(s){return s>=3600?fmt(s/3600,1)+" h":fmt(s/60,0)+" min"}
function sumDays(list){const s={read:0,reused:0,written:0,requests:0,dsec:0,psec:0,busy_sec:0,gpu_wh:0,busy_wh:0,temp_max:null,days:0};
  for(const d of list){for(const k of ["read","reused","written","requests","dsec","psec","busy_sec","gpu_wh","busy_wh"])s[k]+=d[k]||0;
    if(d.temp_max!=null)s.temp_max=Math.max(s.temp_max||0,d.temp_max);if(d.written>0||d.read>0)s.days++}return s}
function view(v){VIEW=v;for(const k of ["live","hist","chats"]){$(k).style.display=v===k?"":"none";$("t-"+k).classList.toggle("on",v===k)}
  if(v==="hist")loadHist();if(v==="chats")loadChats()}
let CHATS=null;
async function loadChats(){try{CHATS=await (await fetch("/api/chats",{cache:"no-store"})).json()}catch(e){return}drawChats()}
function drawChats(){const ps=$("psel2");if(!ps.options.length)ps.innerHTML=PRICES.map((P,i)=>`<option value="${i}">${P[0]} · ${P[1]}</option>`).join("");ps.value=PSEL;
  if(!CHATS)return;const days=+$("crange").value,cut=days?Date.now()-days*864e5:0,local=$("onlyLocal").checked;
  const list=CHATS.list.filter(c=>(!local||(c.model||"").includes("local-qwen4"))&&(!cut||new Date(c.last).getTime()>=cut));
  const P=PRICES[PSEL],cost=c=>priceOf(P,{read:c.input-c.cached,reused:c.cached,written:c.output});
  const tot={input:0,cached:0,output:0,reasoning:0,requests:0};for(const c of list)for(const k in tot)tot[k]+=c[k];
  const tile=(k,v,d)=>`<div class="tile"><div class="k">${k}</div><div class="v">${v}</div><div class="d">${d||""}</div></div>`;
  const allP=PRICES.map(Q=>[Q[1],priceOf(Q,{read:tot.input-tot.cached,reused:tot.cached,written:tot.output})]).sort((a,b)=>a[1]-b[1]);
  $("ctiles").innerHTML=tile("Chats",fmt(list.length),`${fmt(tot.requests)} requests`)+tile(`Est. cost (${P[1]})`,"$"+fmt(cost(tot),2),`range $${fmt(allP[0][1],2)} (${allP[0][0]}) – $${fmt(allP.at(-1)[1],2)} (${allP.at(-1)[0]})`)+
    tile("New input",tk(tot.input-tot.cached),`${tk(tot.cached)} cached (${tot.input?fmt(tot.cached/tot.input*100):0}%)`)+tile("Output",tk(tot.output),`${tk(tot.reasoning)} of it thinking`);
  const dt=s=>s?new Date(s).toLocaleString(undefined,{day:"numeric",month:"short",hour:"numeric",minute:"2-digit"}):"–";
  const HIDE=$("hideNames").checked,PJ={};let pn=0;const pname=c=>HIDE?(PJ[c.project]??=("Project "+String.fromCharCode(65+(pn++%26)))):c.project;
  $("ctable").innerHTML=`<tr><th>Chat</th><th>Project</th><th>Last active</th><th>Requests</th><th>New input</th><th>Cached</th><th>Output (thinking)</th><th>Peak context</th><th>Est. cost</th></tr>`+
   (list.length?list.map((c,ci)=>{const ttl=HIDE?`Chat ${ci+1}`:(c.title||"");const pk=c.peak_ctx,lim=131072,col=pk>lim*0.9?"#ff6b6b":pk>lim*0.7?"#f2c94c":"inherit";
     return `<tr><td style="max-width:340px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis" title="${ttl.replace(/"/g,"&quot;")}">${ttl.replace(/</g,"&lt;")}${(c.model||"").includes("local-qwen4")?"":` <span style="color:var(--dim);font-size:11px">${(c.model||"").replace(/</g,"&lt;")}</span>`}</td><td>${pname(c).replace(/</g,"&lt;")}</td><td>${dt(c.last)}</td><td>${fmt(c.requests)}</td><td>${tk(c.input-c.cached)}</td><td>${tk(c.cached)}</td><td>${tk(c.output)} (${tk(c.reasoning)})</td><td style="color:${col}">${tk(pk)}</td><td>$${fmt(cost(c),2)}</td></tr>`}).join("")
   :`<tr><td colspan="9" style="text-align:left;color:var(--dim)">No chats in this range.</td></tr>`);}
function moveMonth(k){const [y,m]=MON.split("-").map(Number);const d=new Date(y,m-1+k,1);MON=d.getFullYear()+"-"+String(d.getMonth()+1).padStart(2,"0");drawHist()}
async function loadHist(){try{HIST=await (await fetch("/api/history",{cache:"no-store"})).json()}catch(e){return}drawHist()}
function drawHist(){if(!HIST)return;
  const ps=$("psel");if(!ps.options.length)ps.innerHTML=PRICES.map((P,i)=>`<option value="${i}">${P[0]} · ${P[1]}</option>`).join("");ps.value=PSEL;
  $("barsTitle").textContent=`Est. API cost per day (${PRICES[PSEL][1]} prices)`;const [y,m]=MON.split("-").map(Number);
  $("mname").textContent=new Date(y,m-1,1).toLocaleString(undefined,{month:"long",year:"numeric"});
  const nd=new Date(y,m,0).getDate(),dayList=[];for(let i=1;i<=nd;i++){const k=`${MON}-${String(i).padStart(2,"0")}`;dayList.push([k,HIST[k]])}
  const s=sumDays(dayList.filter(x=>x[1]).map(x=>x[1]));
  const tile=(k,v,d)=>`<div class="tile"><div class="k">${k}</div><div class="v">${v}</div><div class="d">${d||""}</div></div>`;
  $("mtiles").innerHTML=tile(`Est. cost (${PRICES[PSEL][1]})`,"$"+fmt(CUR(s),2),(()=>{const v=PRICES.map(P=>[P[1],priceOf(P,s)]).sort((a,b)=>a[1]-b[1]);return `range: $${fmt(v[0][1],2)} (${v[0][0]}) – $${fmt(v.at(-1)[1],2)} (${v.at(-1)[0]})`})())+
    tile("Tokens written",tk(s.written),`${tk(s.read)} read · ${tk(s.reused)} reused`)+
    tile("Requests",fmt(s.requests),`${s.days} active day${s.days==1?"":"s"}`)+
    tile("Busy time",hrs(s.busy_sec),"reading or writing")+
    tile("Avg writing speed",s.dsec?fmt(s.written/s.dsec)+" tok/s":"–","decode")+
    tile("Avg reading speed",s.psec?fmt(s.read/s.psec)+" tok/s":"–","prefill")+
    tile("Peak GPU temp",s.temp_max==null?"–":fmt(s.temp_max)+" °C","under ~83 °C is comfortable")+
    `<div class="tile" style="cursor:pointer" onclick="setRate()" title="Click to set your electricity price"><div class="k">GPU energy</div><div class="v">${fmt(s.gpu_wh/1000,2)} kWh</div><div class="d">${fmt(s.busy_wh/1000,2)} kWh while the model worked · ${RATE?`≈ ${CURSYM}${fmt(s.gpu_wh/1000*RATE,2)} at ${CURSYM}${RATE}/kWh`:"click to add your price per kWh"}</div></div>`;
  // bars
  const c=$("bars"),dpr=devicePixelRatio||1,w=c.clientWidth,h=c.clientHeight;c.width=w*dpr;c.height=h*dpr;const x=c.getContext("2d");x.scale(dpr,dpr);
  const vals=dayList.map(([k,d])=>d?CUR(d):0),mx=Math.max(1,...vals),bw=w/nd;x.font="10px Segoe UI";
  vals.forEach((v,i)=>{const bh=v/mx*(h-30);x.fillStyle=v>0?"#3fcf8e":"#252b33";x.fillRect(i*bw+2,h-18-Math.max(bh,2),bw-4,Math.max(bh,2));
    x.fillStyle="#6b7480";if(nd<=31&&(i%2==0||bw>22))x.fillText(i+1,i*bw+bw/2-5,h-4);
    if(v>0&&bw>26){x.fillStyle="#c9d1d9";x.fillText("$"+fmt(v,v<10?2:0),i*bw+2,h-22-bh)}});
  // days table
  const rows=dayList.filter(x=>x[1]&&(x[1].written||x[1].read)).reverse();
  $("dtable").innerHTML=`<tr><th>Day</th><th>Written</th><th>Read</th><th>Reused</th><th>Requests</th><th>Busy</th><th>Writing</th><th>Reading</th><th>Peak °C</th><th>GPU kWh</th><th>Est. cost</th></tr>`+
   (rows.length?rows.map(([k,d])=>`<tr><td>${new Date(k+"T12:00").toLocaleDateString(undefined,{weekday:"short",day:"numeric",month:"short"})}</td><td>${tk(d.written)}</td><td>${tk(d.read)}</td><td>${tk(d.reused)}</td><td>${fmt(d.requests)}</td><td>${hrs(d.busy_sec)}</td><td>${d.dsec?fmt(d.written/d.dsec):"–"}</td><td>${d.psec?fmt(d.read/d.psec):"–"}</td><td>${d.temp_max==null?"–":fmt(d.temp_max)}</td><td>${fmt((d.gpu_wh||0)/1000,2)}</td><td>$${fmt(CUR(d),2)}</td></tr>`).join("")
   :`<tr><td colspan="11" style="text-align:left;color:var(--dim)">Nothing recorded this month.</td></tr>`);
  // months table
  const months={};for(const [k,d] of Object.entries(HIST)){(months[k.slice(0,7)] ||= []).push(d)}
  const mk=Object.keys(months).sort().reverse();
  $("mtable").innerHTML=`<tr><th>Month</th><th>Active days</th><th>Written</th><th>Read</th><th>Requests</th><th>Busy</th><th>Writing</th><th>Reading</th><th>GPU kWh</th><th>Est. cost (${PRICES[PSEL][1]})</th><th>Cheapest listed</th></tr>`+
   mk.map(k=>{const s=sumDays(months[k]),[yy,mm]=k.split("-").map(Number);return `<tr class="click ${k===MON?"sel":""}" onclick="MON='${k}';drawHist()"><td>${new Date(yy,mm-1,1).toLocaleString(undefined,{month:"short",year:"numeric"})}</td><td>${s.days}</td><td>${tk(s.written)}</td><td>${tk(s.read)}</td><td>${fmt(s.requests)}</td><td>${hrs(s.busy_sec)}</td><td>${s.dsec?fmt(s.written/s.dsec):"–"}</td><td>${s.psec?fmt(s.read/s.psec):"–"}</td><td>${fmt(s.gpu_wh/1000,2)}</td><td>$${fmt(CUR(s),2)}</td><td>$${fmt(Math.min(...PRICES.map(P=>priceOf(P,s))),2)}</td></tr>`}).join("");
}
setInterval(()=>{if(VIEW==="hist")loadHist();if(VIEW==="chats")loadChats()},30000);
{const q=new URLSearchParams(location.search);$("hideNames").checked=q.get("hide")==="1"||localStorage.getItem("hideNames")==="1";const tb=q.get("tab");if(tb==="history")view("hist");else if(tb==="chats")view("chats");}
tick();setInterval(tick,1000);addEventListener("resize",()=>tick());
</script></body></html>"""


if __name__ == "__main__":
    threading.Thread(target=poller, daemon=True).start()
    threading.Thread(target=spill_poller, daemon=True).start()
    if DEMO:
        with open(os.path.join(EXAMPLE_DIR, "chats.json"), encoding="utf-8") as f:
            chats_state["list"], chats_state["scanned"] = json.load(f), time.time()
    else:
        threading.Thread(target=chats_poller, daemon=True).start()
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        print(f"Port {PORT} is busy: the dashboard is probably already running. Opening it.")
        webbrowser.open(f"http://127.0.0.1:{PORT}")
        raise SystemExit
    print(f"Qwen4 speed dashboard: http://127.0.0.1:{PORT}   (close this window to stop)")
    webbrowser.open(f"http://127.0.0.1:{PORT}")
    srv.serve_forever()
