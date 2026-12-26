# Local AI dashboard: live speeds, GPU health, electricity, and what the same work would cost on an API or a subscription.
# From https://github.com/StephenLovino/qwen4-local-setup . Needs Python 3.9+ and an NVIDIA GPU (nvidia-smi); no packages.
# Usage: python speed-dashboard.py            your own PC (NInfer on 127.0.0.1:8091)
#        python speed-dashboard.py --demo     the example data, read-only
#        python speed-dashboard.py --metrics http://127.0.0.1:PORT/metrics     another port
# It only reads: the engine's /metrics, nvidia-smi, Codex's own logs, and Windows' GPU memory counters or Linux's power
# sensor and system log. Nothing leaves your PC. Serves http://127.0.0.1:8099 (this PC only). Close the window to stop.
import glob, json, os, subprocess, sys, threading, time, urllib.parse, urllib.request, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEMO = "--demo" in sys.argv
NINFER = os.environ.get("DASH_METRICS", "http://127.0.0.1:8091/metrics")
if "--metrics" in sys.argv[:-1]:
    NINFER = sys.argv[sys.argv.index("--metrics") + 1]
PORT = int(os.environ.get("DASH_PORT", "8097" if DEMO else "8099"))
NO_WINDOW = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW on Windows; must be 0 on Linux
HERE = os.path.dirname(os.path.abspath(__file__))
TOTALS_FILE = os.path.join(HERE, "speed-dashboard-totals.json")
HISTORY_FILE = os.path.join(HERE, "speed-dashboard-history.json")
SETTINGS_FILE = os.path.join(HERE, "speed-dashboard-settings.json")


def example(name):
    with open(os.path.join(HERE, "example-data", name), encoding="utf-8") as f:
        return json.load(f)


state = {"ninfer": None, "gpu": None, "spill_mb": None, "history": [], "totals": None}
try:
    with open(TOTALS_FILE, encoding="utf-8") as f:
        totals = json.load(f)
except Exception:
    totals = {"read": 0, "reused": 0, "written": 0, "since": time.strftime("%Y-%m-%d"), "fresh": True}
state["totals"] = totals
try:
    with open(HISTORY_FILE, encoding="utf-8") as f:
        days = json.load(f)
    history_fresh = False
except Exception:
    days, history_fresh = {}, True
if DEMO:
    totals, days, history_fresh, INFO = example("totals.json"), example("history.json"), False, example("info.json")
    state["totals"], state["demo"] = totals, INFO["banner"]


def day_rec(d):
    return days.setdefault(d, {"read": 0, "reused": 0, "written": 0, "requests": 0, "dsec": 0.0, "psec": 0.0,
                               "busy_sec": 0, "temp_max": None})


def today_rec():
    """Today's record. In the demo the live readings go nowhere, so the example data stays as it is."""
    if DEMO:
        return {"read": 0, "reused": 0, "written": 0, "requests": 0, "dsec": 0.0, "psec": 0.0, "busy_sec": 0, "temp_max": None}
    return day_rec(time.strftime("%Y-%m-%d"))


lock = threading.Lock()

# Prices are kept in US$ and shown in the currency chosen on the page. rate: how much of that currency is one US$.
# kwh: a whole bill, taxes included, divided by its kWh. gpu: what the graphics card cost. rest_w: board, RAM, drives and
# fans, which no sensor reports. psu: share of the wall power that reaches the parts.
# plan_x: a guess, how many times its price a subscription gives in API-priced use.
settings = {"cur": "USD", "rate": 1.0, "kwh": 0.20, "gpu": None, "rest_w": 25.0, "psu": 0.88, "plan_x": 5.0, "bill_day": 1}
try:
    if DEMO:
        settings.update(example("settings.json"))
    else:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            settings.update(json.load(f))
except (OSError, ValueError):
    pass
CURRENCIES = ("USD", "EUR", "GBP", "PHP", "INR", "IDR", "VND", "THB", "MYR", "SGD", "JPY", "KRW", "CNY", "TWD", "AUD", "NZD", "CAD",
              "MXN", "BRL", "ZAR", "NGN", "TRY", "AED", "CHF", "SEK", "NOK", "DKK", "PLN", "CZK")


def save_json(path, data):
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        f.write(data if isinstance(data, str) else json.dumps(data))
    os.replace(path + ".tmp", path)


def change_setting(key, value):
    """One setting from the page. False if it makes no sense."""
    try:
        v = float(value) if key != "cur" else 0.0
    except ValueError:
        return False
    with lock:
        if key == "cur":               # "EUR:0.92": the currency, and how much of it is one US$
            code, _, rate = value.partition(":")
            try:
                rate = 1.0 if code == "USD" else float(rate)
            except ValueError:
                return False
            if code not in CURRENCIES or not 0 < rate < 1e6:
                return False
            settings["cur"], settings["rate"] = code, rate
        elif key in ("kwh", "gpu", "plan_x"):
            if not 0 < v < 1e6:        # also refuses nan
                return False
            settings[key] = v
            settings[key + "_set"] = True
        elif key == "bill_day":
            if v not in range(1, 29):
                return False
            settings[key], settings["bill_day_set"] = int(v), True
        else:
            return False
        snap = json.dumps(settings)
    if not DEMO:
        save_json(SETTINGS_FILE, snap)
    return True


def cpu_sensor():
    """The processor's own power reading (AMD: the built-in graphics reports the whole package, PPT)."""
    for d in glob.glob("/sys/class/hwmon/hwmon*"):
        try:
            with open(d + "/name") as f, open(d + "/power1_label") as g:
                if f.read().strip() == "amdgpu" and g.read().strip() == "PPT":
                    return d + "/power1_input"
        except OSError:
            pass
    return None


CPU_SENSOR = cpu_sensor()


def read_cpu_w():
    try:
        with open(CPU_SENSOR) as f:
            return int(f.read()) / 1e6
    except (OSError, TypeError, ValueError):
        return None


def wall_w(gpu_w, cpu_w):
    """Estimate of what the whole PC takes from the socket, without the monitor."""
    return (gpu_w + (50.0 if cpu_w is None else cpu_w) + settings["rest_w"]) / settings["psu"]


def read_metrics():
    try:
        with urllib.request.urlopen(NINFER, timeout=2) as r:
            text = r.read().decode("utf-8", "replace")
    except Exception:
        return None
    if text.lstrip().startswith("{"):
        return strata_metrics(text)
    m = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        k, _, v = line.rpartition(" ")
        try:
            m[k] = float(v)
        except ValueError:
            pass
    m["_engine"] = "NInfer" if any(k.startswith("ninfer:") for k in m) else "llama.cpp"
    return m


def strata_metrics(text):
    # Strata answers /metrics with JSON: translate its totals into the NInfer names the rest of the dashboard uses.
    try:
        d = json.loads(text)
    except ValueError:
        return None
    if not d.get("totals"):
        return None
    t, live, eng = d.get("totals") or {}, d.get("live") or {}, d.get("engine") or {}
    num = lambda x: float(x or 0)
    prompt, reused = num(t.get("prompt_tokens") or t.get("prompt")), num(t.get("reused"))   # Basalt says prompt/written
    read = max(prompt - reused, 0.0)
    psec, dsec, out = num(t.get("prompt_ms")) / 1000, num(t.get("decode_ms")) / 1000, num(t.get("output_tokens") or t.get("written"))
    busy = (live.get("state") or "idle") != "idle"
    ctx = num(eng.get("max_context")) or 1
    held = num(live.get("prompt_total") or live.get("prompt_tokens")) + num(live.get("generated"))
    return {"_engine": eng.get("label") or ("Basalt" if (eng.get("quant") or "").upper().startswith("NVFP4") or "basalt" in str(eng.get("model", "")) else "Strata"),
            "llamacpp:prompt_tokens_total": read, "llamacpp:prompt_seconds_total": psec,
            "llamacpp:tokens_predicted_total": out, "llamacpp:tokens_predicted_seconds_total": dsec,
            "llamacpp:prompt_tokens_seconds": read / psec if psec else 0.0,
            "llamacpp:predicted_tokens_seconds": out / dsec if dsec else 0.0,
            "llamacpp:requests_processing": 1.0 if busy else 0.0, "llamacpp:requests_deferred": num(live.get("queued")),
            "llamacpp:kv_cache_tokens": held, "llamacpp:kv_cache_usage_ratio": held / ctx,
            "ninfer:requests_total": num(t.get("requests")), "ninfer:requests_failed_total": 0.0,
            "ninfer:reused_prompt_tokens_total": reused, "ninfer:uptime_seconds": max(num(d.get("time")) - num(t.get("since")), 0.0),
            "ninfer:draft_tokens_total": num(t.get("drafts_offered")), "ninfer:draft_accepted_tokens_total": num(t.get("drafts_accepted"))}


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
    if os.name != "nt":
        return None  # a Windows (WDDM) counter; the Linux driver does not page VRAM to RAM this way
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
            n = {"engine": m.get("_engine", "NInfer"), "phase": phase, "decode": decode, "prefill": prefill,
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
            tot = dict.fromkeys(cur, 0) if DEMO else totals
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
        else:
            prev = None
        with lock:
            if g and g.get("temp") is not None:
                rec = today_rec()
                rec["temp_max"] = max(rec["temp_max"] or 0, g["temp"])
                if g.get("power") is not None:
                    cpu = read_cpu_w()
                    wall = wall_w(g["power"], cpu)
                    g["cpu_power"], g["wall"] = cpu, wall
                    # a gap over 10 s means the PC slept or hung: do not count it at today's power
                    dt = time.time() - last_tick if last_tick and time.time() - last_tick < 10 else 0.0
                    wh = g["power"] * dt / 3600
                    if "pc_wh" not in rec:      # days before this was measured have only the graphics card
                        rec["pc_wh"] = rec.get("gpu_wh", 0.0)
                    rec["gpu_wh"] = rec.get("gpu_wh", 0.0) + wh
                    rec["pc_wh"] += wall * dt / 3600
                    rec["meas_s"] = rec.get("meas_s", 0.0) + dt
                    if n and n.get("processing", 0) > 0:
                        rec["busy_wh"] = rec.get("busy_wh", 0.0) + wh
            last_tick = time.time()
            state["ninfer"], state["gpu"] = n, g
            state["history"].append({"t": t, "decode": n and n["decode"], "prefill": n and n["prefill"],
                                     "temp": g and g["temp"]})
            state["history"] = state["history"][-300:]  # 5 minutes
        if not DEMO and time.time() - last_save > 30:
            try:
                with lock:
                    snap, tsnap = json.dumps(days), json.dumps(totals)
                if m:
                    save_json(TOTALS_FILE, tsnap)
                if not history_fresh or m or days:
                    save_json(HISTORY_FILE, snap)
                last_save = time.time()
            except Exception:
                pass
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


boots = []      # [start, end] of every time the PC was on, from the system log


def boots_poller():
    while True:
        try:
            out = subprocess.run(["journalctl", "--list-boots", "-o", "json", "--no-pager"], capture_output=True, text=True, timeout=30).stdout
            boots[:] = [[b["first_entry"] / 1e6, b["last_entry"] / 1e6] for b in json.loads(out)]
        except Exception:
            pass
        time.sleep(600)


def day_start(d, add=0):
    y, m, dd = map(int, d.split("-"))
    return time.mktime((y, m, dd + add, 0, 0, 0, 0, 0, -1))


def on_seconds(d, now):
    a, b = day_start(d), min(day_start(d, 1), now)
    spans = [x[:] for x in boots]
    if spans:
        spans[-1][1] = now      # this one is still running
    return sum(max(0.0, min(b, y) - max(a, x)) for x, y in spans)


IDLE_GPU_W, IDLE_CPU_W = 17.0, 30.0


def day_energy(d, now):
    """(Wh of the whole PC that day, rough?). Measured if the dashboard watched most of the day. If not: the recorded
    graphics card energy, plus the other parts for as long as the PC was on. Before the system log: the card alone."""
    r = days.get(d) or {}
    if "est_wh" in r:       # the example data brings its own figure
        return r["est_wh"], r.get("rough", False)
    on = on_seconds(d, now)
    if r.get("meas_s") and r["meas_s"] >= 0.8 * on:
        return r["pc_wh"], False
    if not boots or day_start(d) < boots[0][0] - 86400:
        return r.get("pc_wh", r.get("gpu_wh", 0.0)), True
    h = on / 3600
    est = (max(r.get("gpu_wh", 0.0), IDLE_GPU_W * h) + h * (IDLE_CPU_W + settings["rest_w"])) / settings["psu"]
    return max(est, r.get("pc_wh", 0.0)), True


def coming_bill(now=None):
    """What this PC adds to the bill of the running period: so far, and by its end at the pace of the last two weeks."""
    now = now or time.time()
    t, bd = time.localtime(now), int(settings["bill_day"])
    m0 = t.tm_mon if t.tm_mday >= bd else t.tm_mon - 1
    start, end = (time.mktime((t.tm_year, m, bd, 0, 0, 0, 0, 0, -1)) for m in (m0, m0 + 1))
    name = lambda x: time.strftime("%Y-%m-%d", time.localtime(x))
    today = name(now)
    if not boots:
        return None
    back = [name(day_start(today, -i)) for i in range(1, 15)]
    back = [d for d in back if day_start(d) >= boots[0][0]]
    if not back:
        return None
    e = [day_energy(d, now) for d in back]
    avg = sum(x[0] for x in e) / len(e)
    period = [name(day_start(name(start), i)) for i in range(int((now - start) / 86400) + 1)]
    so_far = sum(day_energy(d, now)[0] for d in period)
    return {"start": name(start), "end": name(end), "so_far_wh": so_far, "expected_wh": so_far + avg * (end - now) / 86400,
            "avg_wh": avg, "days": len(back), "measured": sum(not x[1] for x in e),
            "on_h": sum(on_seconds(d, now) for d in back) / len(back) / 3600}


def known_days():
    """Every day with a record, and the days in between that only the system log knows."""
    names = set(days)
    if boots and names:
        first, today = min(names), time.strftime("%Y-%m-%d")
        for i in range(1000):
            d = time.strftime("%Y-%m-%d", time.localtime(day_start(first, i)))
            if d > today:
                break
            if on_seconds(d, time.time()):
                names.add(d)
    return names


def history_page():
    """The days as recorded, with the best figure for each day's electricity, and days that have only that."""
    now = time.time()
    with lock:
        out = {d: dict(r) for d, r in days.items()}
        for d in known_days():
            wh, rough = day_energy(d, now)
            r = out.setdefault(d, {"read": 0, "reused": 0, "written": 0, "requests": 0, "dsec": 0, "psec": 0, "busy_sec": 0, "temp_max": None})
            r["est_wh"], r["rough"] = wh, rough
    return out


def elec_total():
    """Energy of every recorded day in Wh, estimated where the whole PC was not measured."""
    now = time.time()
    since = sorted(d for d, r in days.items() if "pc_wh" in r)
    return {"wh": sum(day_energy(d, now)[0] for d in known_days()), "pc_since": since[0] if since else None}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        # Only for this PC's own browser: a web page that points its own name at 127.0.0.1 gets nothing.
        if self.headers.get("Host", "").rpartition(":")[0] not in ("127.0.0.1", "localhost"):
            self.send_response(403); self.end_headers(); return
        if self.path.startswith("/api/chats"):
            with lock:
                body = json.dumps(chats_state).encode()
            ctype = "application/json"
        elif self.path.startswith("/api/history"):
            body = json.dumps(history_page()).encode()
            ctype = "application/json"
        elif self.path.startswith("/api"):
            with lock:
                state["today"] = None if DEMO else days.get(time.strftime("%Y-%m-%d"))
                state["settings"], state["elec"], state["bill"] = settings, elec_total(), coming_bill()
                state["today_wh"] = day_energy(time.strftime("%Y-%m-%d"), time.time())[0]
                body = json.dumps(state).encode()
            ctype = "application/json"
        elif self.path.split("?")[0] in ("/", "/index.html"):
            body, ctype = PAGE.replace("__DEMO_DAY__", INFO["exported"] if DEMO else "").encode("utf-8"), "text/html; charset=utf-8"
        else:
            self.send_response(404); self.end_headers(); return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


def _do_POST(self):
    # Settings. Only from this page: the custom header makes browsers refuse it from other sites.
    origin = self.headers.get("Origin", "")
    if self.headers.get("X-Dashboard") != "1" or (origin and origin not in (f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}")):
        self.send_response(403); self.end_headers(); return
    path, _, q = self.path.partition("?")
    if path == "/api/settings":
        key, _, value = q.partition("=")
        if not change_setting(key, urllib.parse.unquote(value)):
            self.send_response(400); self.end_headers(); return
    else:
        self.send_response(404); self.end_headers(); return
    self.send_response(202); self.send_header("Content-Type", "application/json"); self.end_headers()
    self.wfile.write(b'{"ok":true}')


Handler.do_POST = _do_POST


PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Local AI dashboard</title><link rel="icon" type="image/svg+xml" href="data:image/svg+xml,%3Csvg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 256 256%22%3E%3Crect width=%22256%22 height=%22256%22 rx=%2244%22 fill=%22%2316161a%22/%3E%3Cpath fill=%22%23fafafa%22 fill-rule=%22evenodd%22 transform=%22translate%2810 72%29 scale%284.667%29%22 d=%22m4.7144 15.9555 4.7174-2.6471.079-.2307-.079-.1275h-.2307l-.7893-.0486-2.6956-.0729-2.3375-.0971-2.2646-.1214-.5707-.1215-.5343-.7042.0546-.3522.4797-.3218.686.0608 1.5179.1032 2.2767.1578 1.6514.0972 2.4468.255h.3886l.0546-.1579-.1336-.0971-.1032-.0972L6.973 9.8356l-2.55-1.6879-1.3356-.9714-.7225-.4918-.3643-.4614-.1578-1.0078.6557-.7225.8803.0607.2246.0607.8925.686 1.9064 1.4754 2.4893 1.8336.3643.3035.1457-.1032.0182-.0728-.164-.2733-1.3539-2.4467-1.445-2.4893-.6435-1.032-.17-.6194c-.0607-.255-.1032-.4674-.1032-.7285L6.287.1335 6.6997 0l.9957.1336.419.3642.6192 1.4147 1.0018 2.2282 1.5543 3.0296.4553.8985.2429.8318.091.255h.1579v-.1457l.1275-1.706.2368-2.0947.2307-2.6957.0789-.7589.3764-.9107.7468-.4918.5828.2793.4797.686-.0668.4433-.2853 1.8517-.5586 2.9021-.3643 1.9429h.2125l.2429-.2429.9835-1.3053 1.6514-2.0643.7286-.8196.85-.9046.5464-.4311h1.0321l.759 1.1293-.34 1.1657-1.0625 1.3478-.8804 1.1414-1.2628 1.7-.7893 1.36.0729.1093.1882-.0183 2.8535-.607 1.5421-.2794 1.8396-.3157.8318.3886.091.3946-.3278.8075-1.967.4857-2.3072.4614-3.4364.8136-.0425.0304.0486.0607 1.5482.1457.6618.0364h1.621l3.0175.2247.7892.522.4736.6376-.079.4857-1.2142.6193-1.6393-.3886-3.825-.9107-1.3113-.3279h-.1822v.1093l1.0929 1.0686 2.0035 1.8092 2.5075 2.3314.1275.5768-.3218.4554-.34-.0486-2.2039-1.6575-.85-.7468-1.9246-1.621h-.1275v.17l.4432.6496 2.3436 3.5214.1214 1.0807-.17.3521-.6071.2125-.6679-.1214-1.3721-1.9246L14.38 17.959l-1.1414-1.9428-.1397.079-.674 7.2552-.3156.3703-.7286.2793-.6071-.4614-.3218-.7468.3218-1.4753.3886-1.9246.3157-1.53.2853-1.9004.17-.6314-.0121-.0425-.1397.0182-1.4328 1.9672-2.1796 2.9446-1.7243 1.8456-.4128.164-.7164-.3704.0667-.6618.4008-.5889 2.386-3.0357 1.4389-1.882.929-1.0868-.0062-.1579h-.0546l-6.3385 4.1164-1.1293.1457-.4857-.4554.0608-.7467.2307-.2429 1.9064-1.3114Z%22/%3E%3Cpath fill=%22%23fafafa%22 fill-rule=%22evenodd%22 transform=%22translate%28134 72%29 scale%284.667%29%22 d=%22M22.2819 9.8211a5.9847 5.9847 0 0 0-.5157-4.9108 6.0462 6.0462 0 0 0-6.5098-2.9A6.0651 6.0651 0 0 0 4.9807 4.1818a5.9847 5.9847 0 0 0-3.9977 2.9 6.0462 6.0462 0 0 0 .7427 7.0966 5.98 5.98 0 0 0 .511 4.9107 6.051 6.051 0 0 0 6.5146 2.9001A5.9847 5.9847 0 0 0 13.2599 24a6.0557 6.0557 0 0 0 5.7718-4.2058 5.9894 5.9894 0 0 0 3.9977-2.9001 6.0557 6.0557 0 0 0-.7475-7.0729zm-9.022 12.6081a4.4755 4.4755 0 0 1-2.8764-1.0408l.1419-.0804 4.7783-2.7582a.7948.7948 0 0 0 .3927-.6813v-6.7369l2.02 1.1686a.071.071 0 0 1 .038.052v5.5826a4.504 4.504 0 0 1-4.4945 4.4944zm-9.6607-4.1254a4.4708 4.4708 0 0 1-.5346-3.0137l.142.0852 4.783 2.7582a.7712.7712 0 0 0 .7806 0l5.8428-3.3685v2.3324a.0804.0804 0 0 1-.0332.0615L9.74 19.9502a4.4992 4.4992 0 0 1-6.1408-1.6464zM2.3408 7.8956a4.485 4.485 0 0 1 2.3655-1.9728V11.6a.7664.7664 0 0 0 .3879.6765l5.8144 3.3543-2.0201 1.1685a.0757.0757 0 0 1-.071 0l-4.8303-2.7865A4.504 4.504 0 0 1 2.3408 7.872zm16.5963 3.8558L13.1038 8.364 15.1192 7.2a.0757.0757 0 0 1 .071 0l4.8303 2.7913a4.4944 4.4944 0 0 1-.6765 8.1042v-5.6772a.79.79 0 0 0-.407-.667zm2.0107-3.0231l-.142-.0852-4.7735-2.7818a.7759.7759 0 0 0-.7854 0L9.409 9.2297V6.8974a.0662.0662 0 0 1 .0284-.0615l4.8303-2.7866a4.4992 4.4992 0 0 1 6.6802 4.66zM8.3065 12.863l-2.02-1.1638a.0804.0804 0 0 1-.038-.0567V6.0742a4.4992 4.4992 0 0 1 7.3757-3.4537l-.142.0805L8.704 5.459a.7948.7948 0 0 0-.3927.6813zm1.0976-2.3654l2.602-1.4998 2.6069 1.4998v2.9994l-2.5974 1.4997-2.6067-1.4997Z%22/%3E%3Cpath d=%22M36 44L220 212%22 stroke=%22%2316161a%22 stroke-width=%2254%22/%3E%3Cpath d=%22M36 44L220 212%22 stroke=%22%23ff3b30%22 stroke-width=%2234%22/%3E%3C/svg%3E">
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{color-scheme:dark;--bg:#09090b;--card:#0c0c0f;--raise:#18181b;--line:#27272a;--text:#fafafa;--dim:#a1a1aa;--green:#4ade80;--yellow:#facc15;--red:#f87171;--blue:#3987e5;--r:12px;
 --font:Inter,Geist,"Segoe UI",system-ui,-apple-system,sans-serif}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:14px/1.5 var(--font);-webkit-font-smoothing:antialiased}
.page{max-width:1280px;margin:0 auto;padding:20px 24px 48px}
button,select{font:500 13px/1.2 var(--font)}button:focus-visible,select:focus-visible,summary:focus-visible,a:focus-visible{outline:2px solid #71717a;outline-offset:2px}
a{color:var(--text);text-underline-offset:3px}
h1{font-size:18px;font-weight:600;letter-spacing:-.02em;margin:0}
.top{position:sticky;top:0;z-index:20;background:#09090be6;backdrop-filter:blur(8px);border-bottom:1px solid var(--line)}
.top>div{max-width:1280px;margin:0 auto;padding:12px 24px;display:flex;align-items:center;gap:12px;flex-wrap:wrap}
.pill{display:inline-flex;align-items:center;padding:3px 10px;border-radius:8px;font-size:12px;font-weight:500;border:1px solid var(--line);color:var(--dim)}
.pill:empty{display:none}.pill::before{content:"";flex:none;width:6px;height:6px;border-radius:50%;background:#71717a;margin-right:7px}#sub::before{display:none}
.pill.writing{color:var(--text)}.pill.writing::before{background:var(--green)}.pill.reading{color:var(--text)}.pill.reading::before{background:var(--blue)}.pill.off::before{background:var(--red)}
.seg{display:inline-flex;flex-wrap:wrap;gap:2px;background:var(--raise);border-radius:10px;padding:3px}
.tab{background:none;border:0;color:var(--dim);padding:7px 12px;border-radius:7px;cursor:pointer}.tab:hover{color:var(--text)}.tab.on{background:var(--bg);color:var(--text);box-shadow:0 1px 2px #0008}
.end{margin-left:auto;display:flex;align-items:center;gap:8px}
.grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:16px}.wide{grid-column:1/-1}
.card,.tile{background:var(--card);border:1px solid var(--line);border-radius:var(--r);padding:20px}
.gap,#hist>.card+.card{margin-top:16px}
.mnav button{width:36px;height:36px;background:var(--bg);border:1px solid var(--line);color:var(--text);border-radius:8px;cursor:pointer;font-size:16px}.mnav button:hover{background:var(--raise)}
.card h2{font-size:14px;letter-spacing:-.01em;margin:0 0 12px;font-weight:600}
.stat{font-size:30px;line-height:1.1;font-weight:600;letter-spacing:-.03em;font-variant-numeric:tabular-nums}.stat small{font-size:13px;font-weight:400;letter-spacing:0;color:var(--dim);margin-left:6px}.stat.old{color:var(--dim)}
.sub{color:var(--dim);font-size:12.5px;margin-top:4px}
.spark{position:relative;height:64px;margin-top:14px}.spark svg{width:100%;height:100%;display:block;overflow:visible}.spark .at{position:absolute;top:-20px;right:0;font-size:12px;color:var(--dim);background:var(--card);padding-left:6px}
.spark .none{position:absolute;inset:0;display:flex;align-items:flex-end;color:#71717a;font-size:12px;border-bottom:1px solid var(--line);padding-bottom:6px}
.rows>div{display:flex;justify-content:space-between;gap:16px;padding:8px 0;border-bottom:1px solid var(--line);font-variant-numeric:tabular-nums}
.rows>div:last-child{border:0;padding-bottom:0}.rows>div>span:first-child{color:var(--dim);flex:none;max-width:60%}.rows>div>span:last-child{text-align:right}
small{font-size:12px}.rows small,.cost small,#vtable small{display:block;color:var(--dim);font-weight:400}
.warn{margin-top:16px;padding:12px 16px;border-radius:var(--r);border:1px solid #7f1d1d;color:#fca5a5;display:none}
.mnav{display:flex;align-items:center;gap:10px;margin-bottom:16px;flex-wrap:wrap}.mnav h3{margin:0;font-size:16px;font-weight:600;letter-spacing:-.02em;min-width:140px;text-align:center}
.mnav label{color:var(--dim);font-size:13px;display:inline-flex;align-items:center;gap:6px}input[type=checkbox]{accent-color:#fafafa}
.tiles{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:16px;margin-bottom:16px}
.tile{padding:16px 20px}.tile .k{color:var(--dim);font-size:13px}.tile .v{font-size:24px;line-height:1.25;font-weight:600;letter-spacing:-.03em;margin-top:4px;font-variant-numeric:tabular-nums}.tile .d{font-size:12px;color:var(--dim);margin-top:4px}
.scroll{overflow-x:auto}.scroll td,.scroll th{white-space:nowrap}
table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums;font-size:13px}th,td{padding:10px 8px;border-bottom:1px solid var(--line);text-align:right}th{color:var(--dim);font-weight:500}th:first-child,td:first-child{text-align:left;padding-left:0}th:last-child,td:last-child{padding-right:0}
tr:last-child td{border-bottom:0}td{transition:background .1s}tr:hover td{background:#18181b80}tr.click{cursor:pointer}tr.sel td{background:var(--raise)}
.cost{display:grid;overflow-x:auto;grid-template-columns:minmax(190px,1.6fr) repeat(4,minmax(92px,1fr));font-variant-numeric:tabular-nums;font-size:13px}
.cost>div{padding:10px 8px;border-bottom:1px solid var(--line)}.cost .h{color:var(--dim)}.cost .r{text-align:right}.cost .tot{font-weight:600}
.plans{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px}.plan{border:1px solid var(--line);border-radius:10px;padding:16px}.plan .rows>div:last-child,.plan .rows>div:last-child>span{font-weight:600;color:var(--text)}
.plan h3{margin:0 0 8px;font-size:14px;font-weight:600;display:flex;justify-content:space-between;align-items:center;gap:10px}
select{appearance:none;background:var(--bg) url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='16' height='16' fill='none' stroke='%23a1a1aa' stroke-width='2' viewBox='0 0 24 24'%3E%3Cpath d='m6 9 6 6 6-6'/%3E%3C/svg%3E") no-repeat right 10px center;color:var(--text);border:1px solid var(--line);border-radius:8px;height:36px;padding:0 34px 0 12px;max-width:100%;cursor:pointer}select:hover{border-color:#3f3f46}
.i{position:relative;display:inline-flex;align-items:center;justify-content:center;width:16px;height:16px;border-radius:50%;border:1px solid #52525b;color:var(--dim);font:500 10px/1 var(--font);margin-left:7px;cursor:help;vertical-align:1px}
.i:hover{border-color:var(--text);color:var(--text)}
.i .tip{display:none;position:absolute;top:22px;left:-10px;z-index:30;width:320px;padding:12px 14px;border-radius:10px;background:var(--raise);border:1px solid #3f3f46;color:#d4d4d8;font:400 12.5px/1.5 var(--font);letter-spacing:0;text-align:left;box-shadow:0 12px 32px #000a}
.i:hover .tip{display:block}.tip b{color:#fff;font-weight:600}
.sbtn{display:inline-flex;align-items:center;justify-content:center;height:36px;background:var(--bg);border:1px solid var(--line);color:var(--text);border-radius:8px;padding:0 14px;cursor:pointer;transition:background .12s}
.sbtn:hover:not(:disabled){background:var(--raise)}.sbtn:disabled{opacity:.45;cursor:default}
.ask{width:min(400px,calc(100vw - 32px));box-sizing:border-box;padding:20px;border:1px solid var(--line);border-radius:var(--r);background:var(--card);color:var(--text)}.ask::backdrop{background:#000a}.ask label{display:block;line-height:1.5}.ask input{width:100%;box-sizing:border-box;height:38px;margin-top:14px;padding:0 12px;font:inherit;color:var(--text);background:var(--bg);border:1px solid var(--line);border-radius:8px}.ask div{display:flex;justify-content:flex-end;gap:8px;margin-top:18px}
.sbtn.on{background:#fafafa;border-color:#fafafa;color:#09090b}.sbtn.on:hover:not(:disabled){background:#e4e4e7}.sbtn.stop{color:var(--red)}td .sbtn{height:30px;padding:0 12px}
#bars{display:flex;align-items:flex-end;gap:2px;height:200px;padding-top:24px}#bars>div{position:relative;flex:1;min-width:0;height:100%;display:flex;flex-direction:column;justify-content:flex-end;align-items:center}
#bars i{display:block;width:100%;max-width:24px;background:var(--blue);border-radius:4px 4px 0 0}#bars i.z{background:var(--line);height:1px;border-radius:0}#bars u{text-decoration:none;color:var(--dim);font-size:11px;height:20px;padding-top:4px}#bars b{font-weight:500;font-size:11.5px;margin-bottom:4px;white-space:nowrap}
#bars em{display:none;position:absolute;bottom:100%;left:50%;transform:translateX(-50%);z-index:9;font-style:normal;font-size:12px;white-space:nowrap;background:var(--raise);border:1px solid #3f3f46;border-radius:8px;padding:6px 10px;margin-bottom:-14px}#bars>div:hover em{display:block}#bars>div:hover i:not(.z){filter:brightness(1.2)}#bars>div:nth-child(-n+3) em{left:0;transform:none}#bars>div:nth-last-child(-n+3) em{left:auto;right:0;transform:none}
@media(max-width:1000px){.grid,.tiles{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(max-width:760px){.plans{grid-template-columns:minmax(0,1fr)}}
@media(max-width:620px){.grid{grid-template-columns:minmax(0,1fr)}.tiles{gap:10px}.tile{padding:14px}.tile .v{font-size:19px}.page{padding:14px 14px 40px}.top>div{padding:10px 14px}.end{margin-left:0}.card{padding:16px}.top{position:static}}
@media(prefers-reduced-motion:reduce){*{transition:none!important}}
.shell{display:grid;grid-template-columns:248px minmax(0,1fr);min-height:100vh}
.side{position:sticky;top:0;align-self:start;height:100vh;z-index:20;display:flex;flex-direction:column;gap:20px;padding:20px 14px;border-right:1px solid var(--line);background:#0b0b0d}
.brand{display:flex;align-items:center;gap:10px;padding:0 6px}.brand b{font-size:15px;font-weight:600;letter-spacing:-.02em}.brand .pill{margin-left:auto}
.mark{display:grid;place-items:center;width:30px;height:30px;border-radius:8px;background:#fafafa;color:#09090b}
.ic{width:17px;height:17px;flex:none;fill:none;stroke:currentColor;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
.side nav{display:flex;flex-direction:column;gap:2px}.nav{display:flex;align-items:center;gap:10px;height:36px;padding:0 10px;background:none;border:0;border-radius:8px;color:var(--dim);cursor:pointer;text-align:left}.nav:hover{background:#18181b80;color:var(--text)}.nav.on{background:var(--raise);color:var(--text)}
.sbox{margin-top:auto;display:flex;flex-direction:column;gap:8px;border:1px solid var(--line);border-radius:var(--r);padding:12px}.sbox .lbl{font-size:13px;font-weight:500}.sbox .pill{border:0;padding:0;font-size:12.5px;line-height:1.4;align-items:flex-start}.sbox .pill::before{margin-top:5px}
#sub:empty{display:none}#sub{color:var(--dim);font-size:12px}.two{display:grid;grid-template-columns:1fr 1fr;gap:8px}
.sfoot{display:flex;align-items:center;justify-content:space-between}.sfoot .tab{padding:7px 9px}#fx{font-size:12px}
.sbox .tip{top:auto;bottom:22px}
.page{width:100%;margin:0 auto;padding:22px 28px 48px}.page>h1{font-size:22px;margin-bottom:16px}
.lg{width:16px;height:16px;flex:none;vertical-align:-3px;margin-right:8px}.lg.x{display:inline-grid;place-items:center;border-radius:4px;background:#3f3f46;color:#fafafa;font:600 10px/1 var(--font);vertical-align:0}
.k .lg{width:14px;height:14px;margin-right:6px;vertical-align:-2px}.cost .h .lg{margin-right:8px}
.versus{display:grid;grid-template-columns:minmax(0,1fr) auto minmax(0,1fr) auto minmax(0,1fr);gap:14px;align-items:center;margin:4px 0 18px}.versus>span{color:var(--dim);font-size:12px;font-weight:500}
.vbox{border:1px solid var(--line);border-radius:10px;padding:14px 16px;height:100%}.vbox.win{border-color:#4ade8080;background:#4ade800a}.vbox .k{font-size:13px;color:var(--dim)}.vbox .v{font-size:24px;font-weight:600;letter-spacing:-.03em;margin:4px 0;font-variant-numeric:tabular-nums}.vbox .d{font-size:12px;color:var(--dim)}
.verdict{font-size:14px;margin:0 0 16px}.verdict b{font-weight:600}
.fgroups{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px}
.frow{position:relative;padding:9px 0;border-top:1px solid var(--line)}.frow .t{display:flex;justify-content:space-between;gap:10px;font-size:13px;font-variant-numeric:tabular-nums}.frow .t b{font-weight:600}.frow small{color:var(--dim)}
.fbar{display:flex;gap:2px;height:14px;margin:6px 0 4px}.fbar i{display:block;min-width:2px;background:var(--blue)}.fbar i.tp{background:#c98500}.fbar i:last-child{border-radius:0 4px 4px 0}.frow:hover .fbar i{filter:brightness(1.15)}
.frow em{display:none;position:absolute;right:0;bottom:calc(100% - 8px);z-index:9;font-style:normal;font-size:12px;background:var(--raise);border:1px solid #3f3f46;border-radius:8px;padding:6px 10px}.frow:hover em{display:block}
.badge{display:inline-block;margin-left:8px;padding:1px 7px;border-radius:6px;font-size:11px;font-weight:500;color:var(--green);border:1px solid #4ade8055}
.key{display:flex;flex-wrap:wrap;gap:6px 16px;margin-top:14px;color:var(--dim);font-size:12px}.key i{display:inline-block;width:10px;height:10px;border-radius:3px;margin-right:6px;vertical-align:-1px;background:var(--blue)}.key i.tp{background:#c98500}
.rtop{display:flex;justify-content:space-between;align-items:flex-start;gap:16px;flex-wrap:wrap}.rbig{font-size:44px;line-height:1.1;font-weight:600;letter-spacing:-.04em;font-variant-numeric:tabular-nums}
.hwrap{overflow-x:auto;margin:22px 0 12px;padding-bottom:4px}#heat{display:grid;grid-template-columns:30px repeat(26,minmax(16px,1fr));gap:4px;min-width:560px;font-size:11px;color:var(--dim)}
#heat span{white-space:nowrap;line-height:14px}#heat .wd{align-self:center}#heat b{display:block;height:24px;border-radius:5px;background:#18181b;cursor:default}#heat b.no{background:none;border:1px solid #1c1c20}#heat b.fut{visibility:hidden}#heat b:hover{outline:2px solid #fafafa;outline-offset:1px}
#heat .h1,.hleg .h1{background:#1757ac}#heat .h2,.hleg .h2{background:#257de0}#heat .h3,.hleg .h3{background:#6aabf1}#heat .h4,.hleg .h4{background:#cce3fd}.hleg .h0{background:#18181b}
.hkey{display:flex;justify-content:space-between;gap:10px 20px;flex-wrap:wrap;color:var(--dim);font-size:12.5px}.hleg{display:inline-flex;align-items:center;gap:4px}.hleg i{width:12px;height:12px;border-radius:3px}
.wrow{display:grid;grid-template-columns:190px minmax(0,1fr) 92px 170px;gap:14px;align-items:center;padding:7px 0;border-top:1px solid var(--line);font-size:13px;font-variant-numeric:tabular-nums}.wrow:first-child{border-top:0}.wrow b{text-align:right;font-weight:600}.wrow small{color:var(--dim)}.wrow .fbar{margin:0}
@media(max-width:700px){.wrow{grid-template-columns:minmax(0,1fr) auto;gap:4px 12px}.wrow .fbar{grid-column:1/-1;grid-row:2}.wrow small{grid-column:1/-1}}
.mhead{display:flex;justify-content:space-between;align-items:center;min-height:32px;margin:18px 0 8px;font-size:13px}
.mproj{all:unset;box-sizing:border-box;cursor:pointer;min-width:0}.mproj:focus-visible{outline:2px solid #fafafa;outline-offset:2px;border-radius:8px}
.mproj small{display:block;color:var(--dim);font-size:11.5px}
.mproj:hover{border-color:#52525b}
.mprojs{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px}.mproj{border:1px solid var(--line);border-radius:10px;padding:12px 14px;font-size:13px;display:flex;flex-direction:column;justify-content:flex-start}.mproj b{font-weight:600}.mproj b,.mproj span{display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.mproj span{margin-top:5px;color:#d4d4d8}.mproj small{margin-top:3px}
@media(max-width:1100px){.mprojs{grid-template-columns:repeat(2,minmax(0,1fr))}}@media(max-width:620px){.mprojs{grid-template-columns:minmax(0,1fr)}}
.roi3{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px;margin:14px 0 18px}#roiChart text{fill:var(--dim);font-size:11.5px}#roiChart svg{display:block;overflow:visible}@media(max-width:700px){.roi3{grid-template-columns:minmax(0,1fr)}}
#htip{position:fixed;z-index:50;pointer-events:none;display:none;font-size:12px;line-height:1.5;background:var(--raise);border:1px solid #3f3f46;border-radius:8px;padding:7px 11px;box-shadow:0 12px 32px #000a}
@media(max-width:1240px){.grid,.tiles{grid-template-columns:repeat(2,minmax(0,1fr))}.fgroups{grid-template-columns:minmax(0,1fr)}}
@media(max-width:940px){.shell{display:block}.side{position:static;height:auto;border-right:0;border-bottom:1px solid var(--line);gap:12px;padding:14px}.side nav{flex-direction:row;flex-wrap:wrap}.sbox{margin-top:0}.sbox .tip{bottom:auto;top:22px}.page{padding:16px 14px 40px}.sfoot{justify-content:flex-start;gap:8px}}
@media(max-width:700px){.versus{grid-template-columns:minmax(0,1fr);gap:8px}.versus>span{text-align:center}}
@media(max-width:620px){.grid{grid-template-columns:minmax(0,1fr)}.nav{padding:0 9px;gap:7px}}
@media(max-height:560px) and (min-width:941px){.side{position:static}}
</style><style>.brand .mark.logo{background:none;border:0;padding:0;width:36px;height:36px;flex:none}.brand{gap:8px}.brand b,.brand .pill{white-space:nowrap}.brand .mark.logo svg{width:100%;height:100%;display:block;border-radius:7px;box-shadow:0 0 0 1px #33333b}.demo{margin-bottom:16px;padding:12px 16px;border:1px solid #854d0e;border-radius:var(--r);color:#fde68a}.demo:empty{display:none}#cur{height:34px}#ltiles{grid-template-columns:repeat(auto-fit,minmax(210px,1fr))}@media(max-width:620px){#ltiles{grid-template-columns:repeat(2,minmax(0,1fr))}}</style></head><body>
<div class="shell"><aside class="side">
 <div class="brand"><span class="mark logo"><svg viewBox="0 0 256 256" aria-hidden="true"><rect width="256" height="256" rx="44" fill="#16161a"/><path fill="#fafafa" fill-rule="evenodd" transform="translate(10 72) scale(4.667)" d="m4.7144 15.9555 4.7174-2.6471.079-.2307-.079-.1275h-.2307l-.7893-.0486-2.6956-.0729-2.3375-.0971-2.2646-.1214-.5707-.1215-.5343-.7042.0546-.3522.4797-.3218.686.0608 1.5179.1032 2.2767.1578 1.6514.0972 2.4468.255h.3886l.0546-.1579-.1336-.0971-.1032-.0972L6.973 9.8356l-2.55-1.6879-1.3356-.9714-.7225-.4918-.3643-.4614-.1578-1.0078.6557-.7225.8803.0607.2246.0607.8925.686 1.9064 1.4754 2.4893 1.8336.3643.3035.1457-.1032.0182-.0728-.164-.2733-1.3539-2.4467-1.445-2.4893-.6435-1.032-.17-.6194c-.0607-.255-.1032-.4674-.1032-.7285L6.287.1335 6.6997 0l.9957.1336.419.3642.6192 1.4147 1.0018 2.2282 1.5543 3.0296.4553.8985.2429.8318.091.255h.1579v-.1457l.1275-1.706.2368-2.0947.2307-2.6957.0789-.7589.3764-.9107.7468-.4918.5828.2793.4797.686-.0668.4433-.2853 1.8517-.5586 2.9021-.3643 1.9429h.2125l.2429-.2429.9835-1.3053 1.6514-2.0643.7286-.8196.85-.9046.5464-.4311h1.0321l.759 1.1293-.34 1.1657-1.0625 1.3478-.8804 1.1414-1.2628 1.7-.7893 1.36.0729.1093.1882-.0183 2.8535-.607 1.5421-.2794 1.8396-.3157.8318.3886.091.3946-.3278.8075-1.967.4857-2.3072.4614-3.4364.8136-.0425.0304.0486.0607 1.5482.1457.6618.0364h1.621l3.0175.2247.7892.522.4736.6376-.079.4857-1.2142.6193-1.6393-.3886-3.825-.9107-1.3113-.3279h-.1822v.1093l1.0929 1.0686 2.0035 1.8092 2.5075 2.3314.1275.5768-.3218.4554-.34-.0486-2.2039-1.6575-.85-.7468-1.9246-1.621h-.1275v.17l.4432.6496 2.3436 3.5214.1214 1.0807-.17.3521-.6071.2125-.6679-.1214-1.3721-1.9246L14.38 17.959l-1.1414-1.9428-.1397.079-.674 7.2552-.3156.3703-.7286.2793-.6071-.4614-.3218-.7468.3218-1.4753.3886-1.9246.3157-1.53.2853-1.9004.17-.6314-.0121-.0425-.1397.0182-1.4328 1.9672-2.1796 2.9446-1.7243 1.8456-.4128.164-.7164-.3704.0667-.6618.4008-.5889 2.386-3.0357 1.4389-1.882.929-1.0868-.0062-.1579h-.0546l-6.3385 4.1164-1.1293.1457-.4857-.4554.0608-.7467.2307-.2429 1.9064-1.3114Z"/><path fill="#fafafa" fill-rule="evenodd" transform="translate(134 72) scale(4.667)" d="M22.2819 9.8211a5.9847 5.9847 0 0 0-.5157-4.9108 6.0462 6.0462 0 0 0-6.5098-2.9A6.0651 6.0651 0 0 0 4.9807 4.1818a5.9847 5.9847 0 0 0-3.9977 2.9 6.0462 6.0462 0 0 0 .7427 7.0966 5.98 5.98 0 0 0 .511 4.9107 6.051 6.051 0 0 0 6.5146 2.9001A5.9847 5.9847 0 0 0 13.2599 24a6.0557 6.0557 0 0 0 5.7718-4.2058 5.9894 5.9894 0 0 0 3.9977-2.9001 6.0557 6.0557 0 0 0-.7475-7.0729zm-9.022 12.6081a4.4755 4.4755 0 0 1-2.8764-1.0408l.1419-.0804 4.7783-2.7582a.7948.7948 0 0 0 .3927-.6813v-6.7369l2.02 1.1686a.071.071 0 0 1 .038.052v5.5826a4.504 4.504 0 0 1-4.4945 4.4944zm-9.6607-4.1254a4.4708 4.4708 0 0 1-.5346-3.0137l.142.0852 4.783 2.7582a.7712.7712 0 0 0 .7806 0l5.8428-3.3685v2.3324a.0804.0804 0 0 1-.0332.0615L9.74 19.9502a4.4992 4.4992 0 0 1-6.1408-1.6464zM2.3408 7.8956a4.485 4.485 0 0 1 2.3655-1.9728V11.6a.7664.7664 0 0 0 .3879.6765l5.8144 3.3543-2.0201 1.1685a.0757.0757 0 0 1-.071 0l-4.8303-2.7865A4.504 4.504 0 0 1 2.3408 7.872zm16.5963 3.8558L13.1038 8.364 15.1192 7.2a.0757.0757 0 0 1 .071 0l4.8303 2.7913a4.4944 4.4944 0 0 1-.6765 8.1042v-5.6772a.79.79 0 0 0-.407-.667zm2.0107-3.0231l-.142-.0852-4.7735-2.7818a.7759.7759 0 0 0-.7854 0L9.409 9.2297V6.8974a.0662.0662 0 0 1 .0284-.0615l4.8303-2.7866a4.4992 4.4992 0 0 1 6.6802 4.66zM8.3065 12.863l-2.02-1.1638a.0804.0804 0 0 1-.038-.0567V6.0742a4.4992 4.4992 0 0 1 7.3757-3.4537l-.142.0805L8.704 5.459a.7948.7948 0 0 0-.3927.6813zm1.0976-2.3654l2.602-1.4998 2.6069 1.4998v2.9994l-2.5974 1.4997-2.6067-1.4997Z"/><path d="M36 44L220 212" stroke="#16161a" stroke-width="54"/><path d="M36 44L220 212" stroke="#ff3b30" stroke-width="34"/></svg></span><b>Local AI</b><span id="phase" class="pill">connecting…</span></div>
 <nav><button class="nav on" id="t-live" onclick="view('live')"><svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><path d="M22 12h-4l-3 9L9 3l-3 9H2"/></svg><span>Live</span></button><button class="nav" id="t-recap" onclick="view('recap')"><svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 4h6v6H4zM14 4h6v6h-6zM4 14h6v6H4zM14 14h6v6h-6z"/></svg><span>Recap</span></button><button class="nav" id="t-hist" onclick="view('hist')"><svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><path d="M3 3v18h18M8 17v-5M13 17V7M18 17v-9"/></svg><span>History</span></button><button class="nav" id="t-chats" onclick="view('chats')"><svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg><span>Chats</span></button></nav>
 <div class="sbox"><div class="lbl">Engine</div><span id="sub"></span></div>
 <div class="sfoot"><select id="cur" aria-label="Currency" onchange="setCur(this.value)"></select><button class="tab" id="fx" onclick="setCur(SET.cur)"></button></div>
</aside>
<main class="page"><h1 id="ptitle">Live</h1>
<div class="demo" id="demo"></div>
<div id="live">
<div class="tiles" id="ltiles"></div>
<div class="grid">
 <div class="card"><h2>Writing speed (decode)<span class="i">i<span class="tip"><b>How fast the model writes its reply</b>, in tokens per second (1 token ≈ ¾ of a word). This is how fast text streams in once it starts.<br><br>On the guide's setup (RTX 5060 Ti 16 GB): <b>~130–180</b> on explanations and thinking, <b>200–245</b> on code. Under ~60 there means something is wrong (usually VRAM spill). Other cards differ.<br><br><b>Hosted AI for comparison</b> (rough, varies by provider and load):<br>• Big frontier models (top ChatGPT / Claude / Gemini tiers): <b>~40–100 tok/s</b><br>• Fast "mini / flash" tiers: <b>~100–250 tok/s</b><br>• Special speed hardware (Groq, Cerebras): <b>500–2,000+</b><br>Faded = nothing writing right now; it shows the last reply.</span></span></h2><div class="stat" id="g-decode"></div><div class="sub" id="decode-sub"></div><div class="spark" id="s-decode" data-k="decode"></div></div>
 <div class="card"><h2>Reading speed (prefill)<span class="i">i<span class="tip"><b>How fast the model reads the conversation</b> before it answers: instructions, tool list, files and earlier messages.<br><br>On the guide's setup: <b>~1,600–1,800 tok/s</b>. A full 40K-token read takes ~25 s there; that is the wait before the first word.<br><br>Usually only new messages are read, because the rest is reused from cache. Long reads happen after a restart, after Codex compacts, or when a 3rd session pushes one out.<br><br><b>Hosted AI for comparison:</b> data-centre GPUs read roughly <b>5,000–50,000+ tok/s</b>, and cache repeated prompts, so the wait before the first word is usually <b>~0.5–3 s</b> even for long chats. <b>This is where local is clearly slower</b>: a cold 40K read takes ~25 s on the guide's setup.</span></span></h2><div class="stat" id="g-prefill"></div><div class="sub" id="prefill-sub"></div><div class="spark" id="s-prefill" data-k="prefill"></div></div>
 <div class="card"><h2>GPU temperature<span class="i">i<span class="tip"><b>The graphics card's core temperature.</b><br><br>The guide's RTX 5060 Ti runs at <b>69–75 °C</b> during AI work.<br>Yellow from 80 °C, red from 85 °C.<br><br>"Heat slowdown: YES" in the GPU panel is the real danger sign: the card is cutting its own speed to cool off.</span></span></h2><div class="stat" id="g-temp"></div><div class="sub" id="temp-sub"></div><div class="spark" id="s-temp" data-k="temp"></div></div>
 <div class="card"><h2>Model<span class="i">i<span class="tip"><b>Drafts accepted (MTP):</b> share of the drafter's guesses the model agreed with on the last finished reply. Higher = faster. Code 75–93%, prose 30–70%.<br><br><b>Conversation in memory:</b> tokens the model is holding.<br><br><b>Reused from cache:</b> tokens it did not have to re-read, which saved time.</span></span></h2><div class="rows" id="model"></div></div>
 <div class="card"><h2>GPU<span class="i">i<span class="tip"><b>Load:</b> how busy the card is.<br><b>Power:</b> low power while "writing" = spill.<br><b>VRAM:</b> the card's own fast memory. The model needs nearly all of it.<br><b>NInfer in system RAM:</b> Windows only. ~4.7 GB is normal with the guide's 196K context; noticeably more can mean it spilled out of VRAM, which makes everything ~8× slower.</span></span></h2><div class="rows" id="gpu"></div></div>
 <div class="card"><h2>Electricity<span class="i">i<span class="tip">The <b>graphics card</b> reports its own power. So does the <b>processor</b> on Linux with an AMD chip that has built-in graphics; on other PCs it counts as 50 W. The rest (board, RAM, drives, fans: about 25 W) and the power supply's loss (about 12%) are estimated. The monitor is not included.<br><br>So the whole-PC figure is an <b>estimate</b>; a plug-in power meter would show the true one.<br><br><b>Forecast:</b> what this PC will add to your bill for the whole billing cycle. It is what the PC used since the bill period began, plus an average day for each day left. Days that were not fully measured are worked out from the hours the PC was on (from its system log, so Linux only), and this gets better as measured days build up. It is only this PC, not the rest of the house.<br><br><b>Price per kWh</b> = a whole bill, taxes included, divided by its kWh. Click it to change it when a new bill comes.</span></span></h2><div class="rows" id="elec"></div></div>
 <div class="card wide"><h2>If you paid a cloud API for this<span class="i">i<span class="tip"><b>What the same work would cost on a pay-per-token API</b>, using each provider's standard list prices per million tokens (input / cache read / output) from their official pricing pages. Claude: checked 26 Dec 2026. Others: 10 Dec 2026. Lists are in US$; the currency menu converts.<br><br><b>Read</b> = new prompt tokens (input price).<br><b>Reused</b> = tokens served from cache (cheaper cache-read price).<br><b>Written</b> = reply + thinking tokens (output price).<br><br><b>OpenAI:</b> short-context rates (prompts up to 272K tokens; Codex stays below that).<br><b>DeepSeek:</b> off-peak rates. Weekday peak hours (01–04 and 06–10 UTC) cost 2×.<br><b>Haiku 5.5:</b> prices for prompts up to 100K tokens; a longer prompt costs 5×.<br><br>Rough guide only: a cloud model would use a different number of tokens, and other providers price differently. Locally you pay only electricity: the first line.</span></span></h2><div class="cost" id="cost"></div><div class="sub" id="cost-sub" style="margin-top:10px"></div></div>
 <div class="card wide"><h2>Or a flat subscription<span class="i">i<span class="tip"><b>What a month at your pace would cost on a plan.</b> Your pace is everything counted above, spread over the days since then and taken to 30 days.<br><br>You start on the $100 plan, move to the $200 plan when it runs out, and pay API prices for what is left.<br><br><b>The amount a plan includes is a guess.</b> Neither company publishes it in tokens; it also depends on the model and resets weekly. The blue number sets it: 5× means a $100 plan gives $500 of use at API prices. Click it to try your own.<br><br>Published: Claude Max is $100, Ultra $200 with twice Max's weekly use. ChatGPT Pro has $100, $200 and $500 levels; twice the use at $200 is assumed. Checked 26 Dec 2026, before tax.</span></span></h2><div class="plans" id="plans"></div><div class="sub" id="plans-sub" style="margin-top:12px"></div></div>
</div>
<div class="warn" id="warn"></div>
</div>
<div id="recap" style="display:none">
 <div class="card"><div class="rtop"><div><div class="sub" id="rlabel" style="margin:0 0 4px"></div><div class="rbig" id="rtotal"></div><div class="sub" id="rsplit"></div></div>
  <div class="seg" id="rrange"><button class="tab" data-d="0" onclick="recapRange(0)">All</button><button class="tab" data-d="30" onclick="recapRange(30)">30 days</button><button class="tab" data-d="7" onclick="recapRange(7)">7 days</button></div></div>
  <div class="hwrap"><div id="heat"></div></div>
  <div class="hkey"><span id="rfun"></span><span class="hleg">Less <i class="h0"></i><i class="h1"></i><i class="h2"></i><i class="h3"></i><i class="h4"></i> More</span></div></div>
 <div class="tiles gap" id="rtiles" style="margin-bottom:0"></div>
 <div class="card gap" id="made"><div class="rtop"><div><h2 style="margin:0 0 4px">What it worked on</h2><div class="sub" id="madeSum" style="margin:0"></div></div>
  <label style="color:var(--dim);font-size:13px" title="Replace chat and project names, e.g. before sharing a screenshot"><input type="checkbox" id="hideNames2" onchange="$('hideNames').checked=this.checked;localStorage.setItem('hideNames',this.checked?1:0);drawChats();drawRecap()"> hide names</label></div><div id="madeBody"></div></div>
 <div class="card gap" id="worth"><div class="rtop" style="margin-bottom:14px"><h2 style="margin:0"><span id="worthTitle">What this is worth</span><span class="i">i<span class="tip"><b>The same tokens, bought from a provider.</b><br><br><b>API:</b> every token at list price.<br><b>Flat plan:</b> the monthly fee, one for each 30 days in the range (at least one). When the use it includes runs out, the rest is paid at API prices.<br><br>No provider says how much use a plan includes. The page assumes a multiple of the price; click it under the chart to change it. Real plans also have weekly limits.<br><br>These are the providers' own models, so the answers would not be the same as your local model's.</span></span></h2><span class="mnav" style="margin:0"><label>Price as: <select id="psel3" onchange="pick(this.value)"></select></label></span></div><div id="worthBody"></div></div>
 <div class="card gap" id="roi"><h2>When does the graphics card pay for itself?<span class="i">i<span class="tip"><b>Card price ÷ what you save each month.</b><br><br>You save what the plan or the API would cost, minus this PC's electricity. The monthly pace comes from your last 30 days, or from all days while there are fewer.<br><br><b>Plans:</b> only the fee is counted. A plan could run out before all this work is done.<br><b>API:</b> the model chosen in “Price as”.<br><br>Only the graphics card is counted, not the rest of the PC or what you could resell it for. A provider's model would not give the same answers as your local one.</span></span></h2><div class="sub" id="roiSub"></div><div id="roiBody"></div><div id="roiChart"></div></div>
 <div class="card gap"><h2>API price on every model</h2><div id="wmodels"></div></div>
</div>
<div id="chats" style="display:none">
 <div class="mnav"><span style="color:var(--dim);font-size:13px">Price as:</span><select id="psel2" onchange="pick(this.value)"></select>
  <label style="color:var(--dim);font-size:13px;margin-left:14px"><input type="checkbox" id="onlyLocal" checked onchange="drawChats()"> local model only</label><label style="color:var(--dim);font-size:13px;margin-left:14px" title="Replace chat titles and project names, e.g. before sharing a screenshot"><input type="checkbox" id="hideNames" onchange="localStorage.setItem('hideNames',this.checked?1:0);drawChats()"> hide names</label>
  <select id="crange" onchange="drawChats()"><option value="7">Last 7 days</option><option value="30" selected>Last 30 days</option><option value="0">All time</option></select>
  <span class="i">i<span class="tip"><b>One row per Codex chat</b>, read from Codex's own session logs (~/.codex/sessions). These count every request the way an API bills it: the whole conversation is sent each time, and the repeated part is <b>cached</b> (much cheaper).<br><br><b>New input</b> = prompt tokens not in cache. <b>Cached</b> = repeated prompt tokens. <b>Output</b> = replies + thinking (thinking shown in brackets).<br><b>Peak context</b> = the largest single request; it turns yellow, then red, near the model's own limit.<br><br>Includes chats from before the dashboard existed. Updates every 30 s.</span></span></div>
 <div class="tiles" id="ctiles"></div>
 <div class="card"><h2>Chats</h2><div class="scroll"><table id="ctable"></table></div></div>
</div>
<div id="hist" style="display:none">
 <div class="mnav"><button onclick="moveMonth(-1)">‹</button><h3 id="mname"></h3><button onclick="moveMonth(1)">›</button><span style="margin-left:18px;color:var(--dim);font-size:13px">Price as:</span><select id="psel" onchange="pick(this.value)"></select>
  <span class="i">i<span class="tip"><b>History</b> is saved every 30 s to <b>speed-dashboard-history.json</b> next to the dashboard, one entry per day. It is only recorded while the dashboard window is open, so keep it running while you work.<br><br><b>Est. cost</b> = the same tokens at the list prices of the model picked in "Price as" (Anthropic, OpenAI or DeepSeek). The tiles also show the cheapest and most expensive of the listed models.<br><b>Busy</b> = time the model was reading or writing.<br><b>Electricity</b> = an estimate for the whole PC without the monitor, at your price per kWh (change it on the Live tab). It covers everything the PC did, not only AI. Days marked * are worked out from the hours the PC was on.<br><b>Writing / reading speed</b> = average over the whole day.</span></span></div>
 <div class="card" id="flat" style="margin-bottom:16px"><h2><span id="flatTitle">Flat plan or API?</span><span class="i">i<span class="tip"><b>The same month's work, paid two ways.</b><br><br><b>API:</b> every token at the list price of the model shown.<br><b>Flat plan:</b> the monthly fee. When the use it includes runs out, the rest is paid at API prices.<br><br>No provider says how much use a plan includes. The page assumes a multiple of the price; click it under the chart to change it. Real plans also have weekly limits, so a few very heavy days can run out sooner.<br><br>A plan would run the provider's own model, not your local one.</span></span></h2><div id="flatBody"></div></div>
 <div class="tiles" id="mtiles"></div>
 <div class="card"><h2 id="barsTitle">Est. API cost per day</h2><div id="bars"></div></div>
 <div class="card"><h2>Days</h2><div class="scroll"><table id="dtable"></table></div><div class="sub" style="margin-top:10px">* not measured all day: worked out from the graphics card and the hours the PC was on. Where the hours are not known (Windows), a day counts only the time the dashboard was open.</div></div>
 <div class="card"><h2>Months compared</h2><div class="scroll"><table id="mtable"></table></div></div>
</div>
<script>
const $=id=>document.getElementById(id);
const fmt=(x,d=0)=>x==null||isNaN(x)?"–":Number(x).toLocaleString(undefined,{maximumFractionDigits:d,minimumFractionDigits:d});
function stat(el,v,unit,old){el.className="stat"+(old?" old":"");el.innerHTML=v+(unit?`<small>${unit}</small>`:"")}
// The last 5 minutes under each number, each on its own scale; point at it to read a moment.
const SPK={decode:["tok/s",0],prefill:["tok/s",0],temp:["°C",0]};let SHIST=[],SPX={};
function spark(k){const el=$("s-"+k),now=Date.now()/1000,n=300,pts=SHIST.filter(p=>p[k]!=null&&now-p.t<n);
  if(!pts.length){el.innerHTML='<span class="none">Nothing in the last 5 minutes</span>';return}
  const lo=k==="temp"?30:0,top=Math.max(k==="temp"?90:1,...pts.map(p=>p[k])),X=p=>300-(now-p.t)/n*300,Y=p=>62-(Math.min(p[k],top)-lo)/(top-lo)*58;
  const runs=[];let last=null;for(const p of pts){if(!last||p.t-last.t>3)runs.push([]);runs.at(-1).push(p);last=p}
  const line=r=>r.map((p,i)=>(i?"L":"M")+X(p).toFixed(1)+" "+Y(p).toFixed(1)).join("")+(r.length===1?"h1.5":"");
  let extra="",at="";if(SPX[k]!=null){const q=pts.reduce((a,b)=>Math.abs(X(b)-SPX[k])<Math.abs(X(a)-SPX[k])?b:a);
    extra=`<path d="M${X(q)} 0V62" stroke="#71717a" vector-effect="non-scaling-stroke"/>`;at=`<span class="at">${fmt(q[k])} ${SPK[k][0]} · ${dur(now-q.t)} ago</span>`}
  el.innerHTML=`<svg viewBox="0 0 300 64" preserveAspectRatio="none" role="img" aria-label="Last 5 minutes"><path d="M0 63H300" stroke="var(--line)" vector-effect="non-scaling-stroke"/>${extra}${runs.map(r=>`<path d="${line(r)}V62H${X(r[0]).toFixed(1)}Z" fill="var(--blue)" opacity=".12"/><path d="${line(r)}" fill="none" stroke="var(--blue)" stroke-width="2" stroke-linejoin="round" stroke-linecap="round" vector-effect="non-scaling-stroke"/>`).join("")}</svg>${at}`}
for(const k in SPK){const e=$("s-"+k);e.addEventListener("mousemove",v=>{const b=e.getBoundingClientRect();SPX[k]=(v.clientX-b.left)/b.width*300;spark(k)});e.addEventListener("mouseleave",()=>{SPX[k]=null;spark(k)})}
function rows(el,list){el.innerHTML=list.map(([k,v,c])=>`<div><span>${k}</span><span style="color:${c||'inherit'}">${v}</span></div>`).join("")}
function dur(s){if(s==null)return"–";s=Math.round(s);const h=Math.floor(s/3600),m=Math.floor(s%3600/60);return h?`${h}h ${m}m`:m?`${m}m ${s%60}s`:`${s}s`}
const LOGO={"Anthropic": "m4.7144 15.9555 4.7174-2.6471.079-.2307-.079-.1275h-.2307l-.7893-.0486-2.6956-.0729-2.3375-.0971-2.2646-.1214-.5707-.1215-.5343-.7042.0546-.3522.4797-.3218.686.0608 1.5179.1032 2.2767.1578 1.6514.0972 2.4468.255h.3886l.0546-.1579-.1336-.0971-.1032-.0972L6.973 9.8356l-2.55-1.6879-1.3356-.9714-.7225-.4918-.3643-.4614-.1578-1.0078.6557-.7225.8803.0607.2246.0607.8925.686 1.9064 1.4754 2.4893 1.8336.3643.3035.1457-.1032.0182-.0728-.164-.2733-1.3539-2.4467-1.445-2.4893-.6435-1.032-.17-.6194c-.0607-.255-.1032-.4674-.1032-.7285L6.287.1335 6.6997 0l.9957.1336.419.3642.6192 1.4147 1.0018 2.2282 1.5543 3.0296.4553.8985.2429.8318.091.255h.1579v-.1457l.1275-1.706.2368-2.0947.2307-2.6957.0789-.7589.3764-.9107.7468-.4918.5828.2793.4797.686-.0668.4433-.2853 1.8517-.5586 2.9021-.3643 1.9429h.2125l.2429-.2429.9835-1.3053 1.6514-2.0643.7286-.8196.85-.9046.5464-.4311h1.0321l.759 1.1293-.34 1.1657-1.0625 1.3478-.8804 1.1414-1.2628 1.7-.7893 1.36.0729.1093.1882-.0183 2.8535-.607 1.5421-.2794 1.8396-.3157.8318.3886.091.3946-.3278.8075-1.967.4857-2.3072.4614-3.4364.8136-.0425.0304.0486.0607 1.5482.1457.6618.0364h1.621l3.0175.2247.7892.522.4736.6376-.079.4857-1.2142.6193-1.6393-.3886-3.825-.9107-1.3113-.3279h-.1822v.1093l1.0929 1.0686 2.0035 1.8092 2.5075 2.3314.1275.5768-.3218.4554-.34-.0486-2.2039-1.6575-.85-.7468-1.9246-1.621h-.1275v.17l.4432.6496 2.3436 3.5214.1214 1.0807-.17.3521-.6071.2125-.6679-.1214-1.3721-1.9246L14.38 17.959l-1.1414-1.9428-.1397.079-.674 7.2552-.3156.3703-.7286.2793-.6071-.4614-.3218-.7468.3218-1.4753.3886-1.9246.3157-1.53.2853-1.9004.17-.6314-.0121-.0425-.1397.0182-1.4328 1.9672-2.1796 2.9446-1.7243 1.8456-.4128.164-.7164-.3704.0667-.6618.4008-.5889 2.386-3.0357 1.4389-1.882.929-1.0868-.0062-.1579h-.0546l-6.3385 4.1164-1.1293.1457-.4857-.4554.0608-.7467.2307-.2429 1.9064-1.3114Z", "OpenAI": "M22.2819 9.8211a5.9847 5.9847 0 0 0-.5157-4.9108 6.0462 6.0462 0 0 0-6.5098-2.9A6.0651 6.0651 0 0 0 4.9807 4.1818a5.9847 5.9847 0 0 0-3.9977 2.9 6.0462 6.0462 0 0 0 .7427 7.0966 5.98 5.98 0 0 0 .511 4.9107 6.051 6.051 0 0 0 6.5146 2.9001A5.9847 5.9847 0 0 0 13.2599 24a6.0557 6.0557 0 0 0 5.7718-4.2058 5.9894 5.9894 0 0 0 3.9977-2.9001 6.0557 6.0557 0 0 0-.7475-7.0729zm-9.022 12.6081a4.4755 4.4755 0 0 1-2.8764-1.0408l.1419-.0804 4.7783-2.7582a.7948.7948 0 0 0 .3927-.6813v-6.7369l2.02 1.1686a.071.071 0 0 1 .038.052v5.5826a4.504 4.504 0 0 1-4.4945 4.4944zm-9.6607-4.1254a4.4708 4.4708 0 0 1-.5346-3.0137l.142.0852 4.783 2.7582a.7712.7712 0 0 0 .7806 0l5.8428-3.3685v2.3324a.0804.0804 0 0 1-.0332.0615L9.74 19.9502a4.4992 4.4992 0 0 1-6.1408-1.6464zM2.3408 7.8956a4.485 4.485 0 0 1 2.3655-1.9728V11.6a.7664.7664 0 0 0 .3879.6765l5.8144 3.3543-2.0201 1.1685a.0757.0757 0 0 1-.071 0l-4.8303-2.7865A4.504 4.504 0 0 1 2.3408 7.872zm16.5963 3.8558L13.1038 8.364 15.1192 7.2a.0757.0757 0 0 1 .071 0l4.8303 2.7913a4.4944 4.4944 0 0 1-.6765 8.1042v-5.6772a.79.79 0 0 0-.407-.667zm2.0107-3.0231l-.142-.0852-4.7735-2.7818a.7759.7759 0 0 0-.7854 0L9.409 9.2297V6.8974a.0662.0662 0 0 1 .0284-.0615l4.8303-2.7866a4.4992 4.4992 0 0 1 6.6802 4.66zM8.3065 12.863l-2.02-1.1638a.0804.0804 0 0 1-.038-.0567V6.0742a4.4992 4.4992 0 0 1 7.3757-3.4537l-.142.0805L8.704 5.459a.7948.7948 0 0 0-.3927.6813zm1.0976-2.3654l2.602-1.4998 2.6069 1.4998v2.9994l-2.5974 1.4997-2.6067-1.4997Z", "DeepSeek": "M23.748 4.482c-.254-.124-.364.113-.512.234-.051.039-.094.09-.137.136-.372.397-.806.657-1.373.626-.829-.046-1.537.214-2.163.848-.133-.782-.575-1.248-1.247-1.548-.352-.156-.708-.311-.955-.65-.172-.241-.219-.51-.305-.774-.055-.16-.11-.323-.293-.35-.2-.031-.278.136-.356.276-.313.572-.434 1.202-.422 1.84.027 1.436.633 2.58 1.838 3.393.137.093.172.187.129.323-.082.28-.18.552-.266.833-.055.179-.137.217-.329.14a5.526 5.526 0 01-1.736-1.18c-.857-.828-1.631-1.742-2.597-2.458a11.365 11.365 0 00-.689-.471c-.985-.957.13-1.743.388-1.836.27-.098.093-.432-.779-.428-.872.004-1.67.295-2.687.684a3.055 3.055 0 01-.465.137 9.597 9.597 0 00-2.883-.102c-1.885.21-3.39 1.102-4.497 2.623C.082 8.606-.231 10.684.152 12.85c.403 2.284 1.569 4.175 3.36 5.653 1.858 1.533 3.997 2.284 6.438 2.14 1.482-.085 3.133-.284 4.994-1.86.47.234.962.327 1.78.397.63.059 1.236-.03 1.705-.128.735-.156.684-.837.419-.961-2.155-1.004-1.682-.595-2.113-.926 1.096-1.296 2.746-2.642 3.392-7.003.05-.347.007-.565 0-.845-.004-.17.035-.237.23-.256a4.173 4.173 0 001.545-.475c1.396-.763 1.96-2.015 2.093-3.517.02-.23-.004-.467-.247-.588zM11.581 18c-2.089-1.642-3.102-2.183-3.52-2.16-.392.024-.321.471-.235.763.09.288.207.486.371.739.114.167.192.416-.113.603-.673.416-1.842-.14-1.897-.167-1.361-.802-2.5-1.86-3.301-3.307-.774-1.393-1.224-2.887-1.298-4.482-.02-.386.093-.522.477-.592a4.696 4.696 0 011.529-.039c2.132.312 3.946 1.265 5.468 2.774.868.86 1.525 1.887 2.202 2.891.72 1.066 1.494 2.082 2.48 2.914.348.292.625.514.891.677-.802.09-2.14.11-3.054-.614zm1-6.44a.306.306 0 01.415-.287.302.302 0 01.2.288.306.306 0 01-.31.307.303.303 0 01-.304-.308zm3.11 1.596c-.2.081-.399.151-.59.16a1.245 1.245 0 01-.798-.254c-.274-.23-.47-.358-.552-.758a1.73 1.73 0 01.016-.588c.07-.327-.008-.537-.239-.727-.187-.156-.426-.199-.688-.199a.559.559 0 01-.254-.078c-.11-.054-.2-.19-.114-.358.028-.054.16-.186.192-.21.356-.202.767-.136 1.146.016.352.144.618.408 1.001.782.391.451.462.576.685.914.176.265.336.537.445.848.067.195-.019.354-.25.452z", "Google": "M12.48 10.92v3.28h7.84c-.24 1.84-.853 3.187-1.787 4.133-1.147 1.147-2.933 2.4-6.053 2.4-4.827 0-8.6-3.893-8.6-8.72s3.773-8.72 8.6-8.72c2.6 0 4.507 1.027 5.907 2.347l2.307-2.307C18.747 1.44 16.133 0 12.48 0 5.867 0 .307 5.387.307 12s5.56 12 12.173 12c3.573 0 6.267-1.173 8.373-3.36 2.16-2.16 2.84-5.213 2.84-7.667 0-.76-.053-1.467-.173-2.053H12.48z", "MiniMax": "M16.278 2c1.156 0 2.093.927 2.093 2.07v12.501a.74.74 0 00.744.709.74.74 0 00.743-.709V9.099a2.06 2.06 0 012.071-2.049A2.06 2.06 0 0124 9.1v6.561a.649.649 0 01-.652.645.649.649 0 01-.653-.645V9.1a.762.762 0 00-.766-.758.762.762 0 00-.766.758v7.472a2.037 2.037 0 01-2.048 2.026 2.037 2.037 0 01-2.048-2.026v-12.5a.785.785 0 00-.788-.753.785.785 0 00-.789.752l-.001 15.904A2.037 2.037 0 0113.441 22a2.037 2.037 0 01-2.048-2.026V18.04c0-.356.292-.645.652-.645.36 0 .652.289.652.645v1.934c0 .263.142.506.372.638.23.131.514.131.744 0a.734.734 0 00.372-.638V4.07c0-1.143.937-2.07 2.093-2.07zm-5.674 0c1.156 0 2.093.927 2.093 2.07v11.523a.648.648 0 01-.652.645.648.648 0 01-.652-.645V4.07a.785.785 0 00-.789-.78.785.785 0 00-.789.78v14.013a2.06 2.06 0 01-2.07 2.048 2.06 2.06 0 01-2.071-2.048V9.1a.762.762 0 00-.766-.758.762.762 0 00-.766.758v3.8a2.06 2.06 0 01-2.071 2.049A2.06 2.06 0 010 12.9v-1.378c0-.357.292-.646.652-.646.36 0 .653.29.653.646V12.9c0 .418.343.757.766.757s.766-.339.766-.757V9.099a2.06 2.06 0 012.07-2.048 2.06 2.06 0 012.071 2.048v8.984c0 .419.343.758.767.758.423 0 .766-.339.766-.758V4.07c0-1.143.937-2.07 2.093-2.07z"},LOGOC={Anthropic:"#d97757",OpenAI:"#fafafa",DeepSeek:"#4d6bfe",Google:"#4285f4",MiniMax:"#f0436a"};
const logo=k=>LOGO[k]?`<svg class="lg" viewBox="0 0 24 24" fill="${LOGOC[k]}" fill-rule="evenodd" aria-hidden="true"><path d="${LOGO[k]}"/></svg>`:`<span class="lg x" aria-hidden="true">${k[0]}</span>`;
const PC='<svg class="lg ic" viewBox="0 0 24 24" aria-hidden="true"><path d="M3 4h18v12H3zM8 20h8M12 16v4"/></svg>';
const PRICES=[
 ["Anthropic","Claude Fable 5.2",8,0.20,40],["Anthropic","Claude Opus 5.6",4,0.20,20],["Anthropic","Claude Sonnet 5.6",2,0.10,10],["Anthropic","Claude Haiku 5.5",0.10,0.01,0.50],
 ["OpenAI","GPT-6.3 Astra",8,0.40,40],["OpenAI","GPT-6.2 Sol",2,0.10,10],["OpenAI","GPT-6.1 Terra",1,0.05,5],["OpenAI","GPT-6 Luna",0.10,0.01,0.50],
 ["DeepSeek","DeepSeek V4 Pro",0.66,0.022,1.98],["DeepSeek","DeepSeek Flash",0.15,0.003,0.60]];
// The example data ends on a fixed day; "today" stays there, so it never looks empty.
const DEMO="__DEMO_DAY__",NOW=()=>DEMO?new Date(DEMO+"T20:00"):new Date();
const ymd=d=>d.getFullYear()+"-"+String(d.getMonth()+1).padStart(2,"0")+"-"+String(d.getDate()).padStart(2,"0");
// One place for money. Everything is kept in US$ and shown in the currency picked at the bottom left.
let SET={cur:"USD",rate:1,kwh:0,gpu:null};
const NAMES="USD EUR GBP PHP INR IDR VND THB MYR SGD JPY KRW CNY TWD AUD NZD CAD MXN BRL ZAR NGN TRY AED CHF SEK NOK DKK PLN CZK".split(" ");
const sign=c=>new Intl.NumberFormat("en",{style:"currency",currency:c,currencyDisplay:"narrowSymbol"}).formatToParts(1).find(p=>p.type==="currency").value;
const SIGN=()=>{const g=SET.cur==="USD"?"$":sign(SET.cur);return /[A-Za-z]$/.test(g)?g+" ":g==="$"&&SET.cur!=="USD"?SET.cur.slice(0,2)+"$":g};
const money=(usd,d)=>{const v=usd*SET.rate;return SIGN()+fmt(v,Math.abs(v)>=1000?0:(d??(v&&Math.abs(v)<0.1?3:2)))};   // no cents on big amounts
const unitPrice=usd=>SIGN()+Number(usd*SET.rate).toLocaleString(undefined,{maximumFractionDigits:usd*SET.rate>=10?1:3});
const elec=wh=>money(wh/1000*SET.kwh), kwh=wh=>fmt(wh/1000,wh<100?3:2)+" kWh";
const dayWh=d=>d.est_wh??d.pc_wh??d.gpu_wh??0;
const byName=n=>PRICES.find(P=>P[1]===n);
const priceOf=(P,d)=>d.read/1e6*P[2]+d.reused/1e6*P[3]+d.written/1e6*P[4];
function costRows(tk){const r=tk.read/1e6,c=tk.reused/1e6,w=tk.written/1e6;
  let last="";return PRICES.map(([pv,n,i,cr,o])=>{const head=pv!==last?`<div class="h" style="grid-column:1/-1;padding-top:12px;color:var(--text)">${logo(pv)}${pv}</div>`:"";last=pv;
  return head+`<div>${n}<small>${unitPrice(i)} / ${unitPrice(cr)} / ${unitPrice(o)}</small></div><div class="r">${money(r*i,2)}</div><div class="r">${money(c*cr,2)}</div><div class="r">${money(w*o,2)}</div><div class="r tot">${money(r*i+c*cr+w*o,2)}</div>`}).join("")}
function costs(s){const n=s.ninfer,T=s.totals;if(!T){$("cost").innerHTML="";return}
  $("cost").innerHTML=`<div class="h">All time (since ${T.since})</div><div class="h r">Read<br>${fmt(T.read/1e6,2)}M tok</div><div class="h r">Reused<br>${fmt(T.reused/1e6,2)}M tok</div><div class="h r">Written<br>${fmt(T.written/1e6,2)}M tok</div><div class="h r">Total</div>`+(s.elec?`<div style="grid-column:1/4">${PC}What you pay here: electricity<small>everything this PC did on those days${s.elec.pc_since?"; before "+dayName(s.elec.pc_since)+" worked out from the hours it was on":""}</small></div><div class="r">${kwh(s.elec.wh)}</div><div class="r tot">${elec(s.elec.wh)}</div>`:"")+costRows(T);
  $("cost-sub").textContent=(n?`This engine run alone (${dur(n.uptime)}): about ${["Claude Opus 5.6","GPT-6.3 Astra","DeepSeek V4 Pro"].map(k=>money(priceOf(byName(k),n))+" at "+k).join(", ")} prices. `:"")+`Prices shown: input / cache read / output, ${SET.cur==="USD"?"US$":SET.cur+" (US$ list prices × "+SET.rate+")"} per million tokens. All-time counts start from when the dashboard first ran.`;}
const PLANS=[["Claude","Anthropic","Claude Opus 5.6",[["Max",100],["Ultra",200]]],["ChatGPT","OpenAI","GPT-6.2 Sol",[["Pro $100",100],["Pro $200",200],["Pro $500",500]]]];
const planModel=p=>byName(localStorage.getItem("plan"+p[0]))||byName(p[2]);
function pickPlan(k,v){localStorage.setItem("plan"+k,v);tick()}
function plans(s){const T=s.totals;if(!T)return;const box=$("plans"),days=Math.max(1,(NOW()-new Date(T.since+"T00:00"))/864e5);
  if(!box.children.length)box.innerHTML=PLANS.map(p=>`<div class="plan"><h3><span>${logo(p[1])}${p[0]}</span><select onchange="pickPlan('${p[0]}',this.value)" title="Price your work as this model">${PRICES.filter(P=>P[0]===p[1]).map(P=>`<option ${P===planModel(p)?"selected":""}>${P[1]}</option>`).join("")}</select></h3><div class="rows"></div></div>`).join("");
  PLANS.forEach((p,i)=>{const use=priceOf(planModel(p),T)/days*30,L=[["Your pace, at API prices",money(use)+" a month"]];let paid=0,left=use,last="";
    for(const [name,price] of p[3]){const inc=price*SET.plan_x;paid=price;left=Math.max(0,use-inc);last=name;
      L.push([`${name}, ${money(price)} a month`,left?`used up after ${fmt(inc/use*30,inc/use*30<10?1:0)} of 30 days<small>includes about ${money(inc)} of use</small>`:"lasts the whole month",left?"var(--yellow)":"var(--green)"]);if(!left)break}
    if(left)L.push(["Then top up at API prices",money(left)]);
    L.push([left?`${last} + top-up`:`${last} is enough`,money(paid+left)+" a month"]);
    rows(box.children[i].querySelector(".rows"),L)});
  $("plans-sub").innerHTML=`Assumes a plan gives <a href="#" onclick="setNum('plan_x');return false" >${SET.plan_x}×</a> its price in use: a guess, click to change. This PC at the same pace: ≈ ${elec(s.bill?s.bill.avg_wh*30:(s.elec?s.elec.wh:0)/days*30)} of electricity a month.`}
const dayName=d=>new Date(d+"T12:00").toLocaleDateString(undefined,{day:"numeric",month:"short"});
function headline(s){const g=s.gpu,b=s.bill,T=s.totals,tile=(k,v,d)=>`<div class="tile"><div class="k">${k}</div><div class="v">${v}</div><div class="d">${d}</div></div>`;
  jset("ltiles",(b?tile(`Forecast: added to your bill by ${dayName(b.end)}`,"≈ "+elec(b.expected_wh),`≈ ${elec(b.so_far_wh)} used since ${dayName(b.start)}`):"")+
   tile("Today",s.today_wh?"≈ "+elec(s.today_wh):"–",s.today_wh?kwh(s.today_wh):"electricity, not measured yet")+tile("Power now",g&&g.wall?`≈ ${fmt(g.wall)} W`:"–",g&&g.wall?elec(g.wall)+" an hour":"")+
   (T?tile(logo("Anthropic")+"Same work on Claude Opus 5.6",money(priceOf(byName("Claude Opus 5.6"),T)),`API price, since ${dayName(T.since)}`):""))}
async function tick(){
  let s;try{s=await (await fetch("/api",{cache:"no-store"})).json()}catch(e){$("phase").className="pill off";$("phase").textContent="offline";return}
  const n=s.ninfer,g=s.gpu,warn=[];useSettings(s.settings);
  $("demo").textContent=s.demo||"";
  if(!n){$("phase").className="pill off";$("phase").textContent="no model";$("sub").textContent="Not answering. Start your model, or see the guide for another port.";}
  else{const p=n.phase;$("phase").className="pill "+(p==="writing"?"writing":p==="reading"?"reading":"");
    $("phase").textContent=p==="writing"?"writing":p==="reading"?"reading":p==="busy"?"busy":"idle";
    $("sub").textContent=(n.engine||"NInfer")+" · "+(n.waiting>0?`${fmt(n.waiting)} waiting`:`${fmt(n.processing)} running`);}
  const dLive=n&&n.decode!=null, pLive=n&&n.prefill!=null;
  const dv=n?(dLive?n.decode:n.last_decode):null, pv=n?(pLive?n.prefill:n.last_prefill):null;
  stat($("g-decode"),fmt(dv),dv==null?"":"tok/s",!dLive);
  $("decode-sub").textContent=n?(dLive?"live":dv==null?"no reply yet":"last reply")+` · average ${fmt(n.avg_decode)}`:"no chat model loaded";
  stat($("g-prefill"),fmt(pv),pv==null?"":"tok/s",!pLive);
  $("prefill-sub").textContent=n?(pLive?"live":pv==null?"nothing read yet":"last read")+` · average ${fmt(n.avg_prefill)}`:"no chat model loaded";
  const t=g&&g.temp;
  stat($("g-temp"),t==null?"–":fmt(t)+" °C","",false);
  $("temp-sub").textContent=g?(g.heat_slowdown?"SLOWING DOWN FROM HEAT":t>=85?"hot for AI work":t>=80?"warmer than usual":"normal"):"nvidia-smi not answering";
  if(n){const acc=n.last_accept;
    rows($("model"),[["Drafts accepted (MTP)",acc==null?"–":fmt(acc)+"%",acc!=null&&acc<40?"var(--yellow)":null],
      ["Accepted, since start",n.accept_all==null?"–":fmt(n.accept_all)+"%"],
      ["Conversation in memory",`${fmt(n.kv_tokens)} tok (${fmt(n.kv_ratio*100)}%)`],
      ["Requests done",`${fmt(n.requests)}${n.failed?` · ${fmt(n.failed)} failed`:""}`,n.failed?"var(--red)":null],
      ["Tokens written / read",`${fmt(n.written)} / ${fmt(n.read)}`],
      ["Reused from cache",`${fmt(n.reused)} tok`],["Running for",dur(n.uptime)]]);}
  else rows($("model"),[["Loaded","nothing"],["To start one","open your engine, e.g. NInfer"]]);
  const spill=s.spill_mb;
  const price=["Price per kWh",`<a href="#" onclick="setNum('kwh');return false">${money(SET.kwh)}</a><small>${SET.kwh_set?"click to change":"a guess, click to set yours"}</small>`];
  if(!g){rows($("gpu"),[["Card","not found"],["Needs","an NVIDIA card and its driver"]]);rows($("elec"),[["Card / processor now","–"],price])}
  if(g){const vp=g.vram_used/g.vram_total*100;
    rows($("gpu"),[["Card",g.name],["Load",fmt(g.load)+"%"],["Power",`${fmt(g.power)} / ${fmt(g.power_limit)} W`],
      ["Clock",fmt(g.clock)+" MHz"],["Fan",fmt(g.fan)+"%",g.fan>=90?"var(--yellow)":null],
      ["VRAM",`${fmt(g.vram_used/1024,1)} / ${fmt(g.vram_total/1024,1)} GB`,vp>98?"var(--yellow)":null],
      ...(spill==null?[]:[["NInfer in system RAM",fmt(spill/1024,1)+" GB"+(spill>5200?" (spilling?)":" (normal)"),spill>5200?"var(--yellow)":null]]),
      ["Heat slowdown",g.heat_slowdown?"YES":"no",g.heat_slowdown?"var(--red)":"var(--green)"]]);
    const T=s.today||{};
    const B=s.bill;
    rows($("elec"),[["Card / processor now",`${fmt(g.power)} W / ${g.cpu_power==null?"50 W assumed":fmt(g.cpu_power)+" W"}`],["Today",`≈ ${elec(s.today_wh||0)}`],
      ...(B?[["Bill period",`<a href="#" onclick="setNum('bill_day');return false">${dayName(B.start)} – ${dayName(B.end)}</a><small>${SET.bill_day_set?"":"assumed, click to change"}</small>`],["Average day",`≈ ${elec(B.avg_wh)}<small>PC on ${fmt(B.on_h,1)} h, last ${B.days} days</small>`],
       [`Forecast by ${dayName(B.end)}`,`≈ ${elec(B.expected_wh)}<small>${kwh(B.expected_wh)}, this PC only</small>`]]:[]),
      price]);
    if(g.heat_slowdown)warn.push("The GPU is slowing itself down from heat. Check airflow, dust and fans.");
    else if(t>=85)warn.push(`GPU at ${t} °C, hot for AI work. If it keeps climbing, stop and check the cooling.`);}
  if(n&&n.processing>0&&n.decode!=null&&n.decode<60&&g&&g.power<90)
    warn.push("Writing is very slow while the GPU is barely working. The model has probably spilled out of VRAM: close GPU-heavy apps (Chrome with graphics acceleration, games, video editors) and restart it.");
  $("warn").style.display=warn.length?"block":"none";$("warn").innerHTML=warn.map(w=>"⚠ "+w).join("<br>");
  SHIST=s.history;for(const k in SPK)spark(k);headline(s);costs(s);plans(s);
}
let VIEW="live",HIST=null,MON=ymd(NOW()).slice(0,7);
let PSEL=PRICES.findIndex(P=>P[1]===localStorage.getItem("pricedAs"));if(PSEL<0)PSEL=Math.min(+(localStorage.getItem("psel")||0)+1,PRICES.length-1);
function pick(v){PSEL=+v;localStorage.setItem("pricedAs",PRICES[PSEL][1]);if(VIEW==="hist")drawHist();if(VIEW==="chats")drawChats();drawRecap()}
function useSettings(n){if(!n)return;const was=JSON.stringify(SET);SET=n;
  const c=$("cur");if(!c.options.length)c.innerHTML=NAMES.map(k=>`<option>${k}</option>`).join("");if(document.activeElement!==c)c.value=n.cur;
  $("fx").textContent=n.cur==="USD"?"":`$1 = ${n.rate}`;$("fx").title="Your exchange rate. Click to change it.";
  if(JSON.stringify(n)!==was){if(VIEW==="hist")drawHist();drawRecap();if(VIEW==="chats")drawChats()}}
// The page's own question box: an app window has no prompt(), and may have no confirm(). Gives the text typed, true for a yes, or null.
function askBox(text,o={}){return new Promise(done=>{const d=document.createElement("dialog"),f=document.createElement("form"),p=document.createElement("label"),row=document.createElement("div");
  d.className="ask";f.method="dialog";p.textContent=text;f.append(p);let i=null;
  if("value" in o){i=document.createElement("input");i.type="text";i.inputMode="decimal";i.value=o.value;i.id="askin";p.htmlFor="askin";f.append(i)}
  const b=(t,v,c)=>{const e=document.createElement("button");e.className="sbtn "+c;e.value=v;e.textContent=t;row.append(e);return e};
  if(!o.only){const c=b("Cancel","",""); c.type="button";c.onclick=()=>d.close("")}
  const ok=b(o.ok||"OK","ok","on");f.append(row);d.append(f);document.body.append(d);
  d.addEventListener("close",()=>{const v=d.returnValue==="ok"?(i?i.value:true):null;d.remove();done(v)});
  d.showModal();if(i)i.select();else ok.focus()})}
async function setSetting(k,v){let r;try{r=await fetch(`/api/settings?${k}=${encodeURIComponent(v)}`,{method:"POST",headers:{"X-Dashboard":"1"}})}catch(e){return}
  if(!r.ok)askBox("That is not a valid number.",{only:1});tick()}
async function setCur(c){let v=c;$("cur").blur();
  if(c!=="USD"){const rate=await askBox(`How many ${c} is 1 US dollar? The prices are in dollars, so the page needs today's rate.`,{value:c===SET.cur?SET.rate:"",ok:"Save"});
    if(rate===null||!rate.trim()){$("cur").value=SET.cur;return}v=c+":"+rate.trim().replace(",",".")}
  setSetting("cur",v)}
async function setNum(k){const own=k==="kwh"||k==="gpu",show=own?(SET[k]==null?"":+(SET[k]*SET.rate).toFixed(k==="kwh"?4:2)):SET[k];
  const v=await askBox(k==="gpu"?`What did you pay for the graphics card, in ${SET.cur}?`:k==="bill_day"?"On which day of the month does your bill period start? 1 to 28, from the dates on your bill.":k==="plan_x"?"How many times its price does a subscription give you in use at API prices? For example 5: a $100 plan gives $500 of use.":`Electricity price in ${SET.cur} per kWh: the total of your bill divided by its kWh.`,{value:show,ok:"Save"});
  if(v===null||!v.trim())return;let t=v.trim().replace(/[^0-9.,]/g,"");t=/,\d{1,2}$/.test(t)||k==="kwh"?t.replace(",","."):t.replace(/,/g,"");setSetting(k,own?Number(t)/SET.rate:t)}
const CUR=d=>priceOf(PRICES[PSEL],d);
const tk=x=>x>=1e6?fmt(x/1e6,2)+"M":x>=1e3?fmt(x/1e3,0)+"K":fmt(x);
function hrs(s){return s>=3600?fmt(s/3600,1)+" h":fmt(s/60,0)+" min"}
function sumDays(list){const s={read:0,reused:0,written:0,requests:0,dsec:0,psec:0,busy_sec:0,gpu_wh:0,busy_wh:0,pc_wh:0,gpu_only:0,temp_max:null,days:0};
  for(const d of list){for(const k of ["read","reused","written","requests","dsec","psec","busy_sec","gpu_wh","busy_wh"])s[k]+=d[k]||0;s.pc_wh+=dayWh(d);if(d.rough)s.gpu_only++;
    if(d.temp_max!=null)s.temp_max=Math.max(s.temp_max||0,d.temp_max);if(d.written>0||d.read>0)s.days++}return s}
const jesc=t=>String(t??"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const jset=(id,h)=>{const e=$(id);if(e._h!==h){e._h=h;e.innerHTML=h}};   // redraw only on a change, so a click is never lost
function view(v){VIEW=v;$("ptitle").textContent={live:"Live",recap:"Recap",hist:"History",chats:"Chats"}[v];for(const k of ["live","recap","hist","chats"]){$(k).style.display=v===k?"":"none";$("t-"+k).classList.toggle("on",v===k)}
  if(v==="hist"||v==="recap")loadHist();if(v==="chats"||v==="recap")loadChats()}
let CHATS=null;
async function loadChats(){try{CHATS=await (await fetch("/api/chats",{cache:"no-store"})).json()}catch(e){return}drawChats();drawRecap()}
function drawChats(){const ps=$("psel2");if(!ps.options.length)ps.innerHTML=PRICES.map((P,i)=>`<option value="${i}">${P[0]} · ${P[1]}</option>`).join("");ps.value=PSEL;
  if(!CHATS)return;const days=+$("crange").value,cut=days?NOW()-days*864e5:0,local=$("onlyLocal").checked;
  const list=CHATS.list.filter(c=>(!local||isLocal(c.model))&&(!cut||new Date(c.last).getTime()>=cut));
  const P=PRICES[PSEL],cost=c=>priceOf(P,{read:c.input-c.cached,reused:c.cached,written:c.output});
  const tot={input:0,cached:0,output:0,reasoning:0,requests:0};for(const c of list)for(const k in tot)tot[k]+=c[k];
  const tile=(k,v,d)=>`<div class="tile"><div class="k">${k}</div><div class="v">${v}</div><div class="d">${d||""}</div></div>`;
  const allP=PRICES.map(Q=>[Q[1],priceOf(Q,{read:tot.input-tot.cached,reused:tot.cached,written:tot.output})]).sort((a,b)=>a[1]-b[1]);
  $("ctiles").innerHTML=tile("Chats",fmt(list.length),`${fmt(tot.requests)} requests`)+tile(`Est. cost (${P[1]})`,money(cost(tot),2),`range ${money(allP[0][1],2)} (${allP[0][0]}) – ${money(allP.at(-1)[1],2)} (${allP.at(-1)[0]})`)+
    tile("New input",tk(tot.input-tot.cached),`${tk(tot.cached)} cached (${tot.input?fmt(tot.cached/tot.input*100):0}%)`)+tile("Output",tk(tot.output),`${tk(tot.reasoning)} of it thinking`);
  const dt=s=>s?new Date(s).toLocaleString(undefined,{day:"numeric",month:"short",hour:"numeric",minute:"2-digit"}):"–";
  const HIDE=$("hideNames").checked,PJ={};let pn=0;const pname=c=>HIDE?(PJ[c.project]??=("Project "+String.fromCharCode(65+(pn++%26)))):c.project;
  $("ctable").innerHTML=`<tr><th>Chat</th><th>Project</th><th>Last active</th><th>Requests</th><th>New input</th><th>Cached</th><th>Output (thinking)</th><th>Peak context</th><th>Est. cost</th></tr>`+
   (list.length?list.map((c,ci)=>{const ttl=HIDE?`Chat ${ci+1}`:(c.title||"");const pk=c.peak_ctx,lim=c.window||131072,col=pk>lim*0.9?"var(--red)":pk>lim*0.7?"var(--yellow)":"inherit";
     return `<tr><td style="max-width:340px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis" title="${ttl.replace(/"/g,"&quot;")}">${ttl.replace(/</g,"&lt;")}${isLocal(c.model)?"":` <span style="color:var(--dim);font-size:11px">${(c.model||"").replace(/</g,"&lt;")}</span>`}</td><td>${pname(c).replace(/</g,"&lt;")}</td><td>${dt(c.last)}</td><td>${fmt(c.requests)}</td><td>${tk(c.input-c.cached)}</td><td>${tk(c.cached)}</td><td>${tk(c.output)} (${tk(c.reasoning)})</td><td style="color:${col}">${tk(pk)}</td><td>${money(cost(c),2)}</td></tr>`}).join("")
   :`<tr><td colspan="9" style="text-align:left;color:var(--dim)">No chats in this range.</td></tr>`);}
function moveMonth(k){const [y,m]=MON.split("-").map(Number);const d=new Date(y,m-1+k,1);MON=d.getFullYear()+"-"+String(d.getMonth()+1).padStart(2,"0");drawHist()}
async function loadHist(){try{HIST=await (await fetch("/api/history",{cache:"no-store"})).json()}catch(e){return}drawHist();drawRecap()}
// Pays off once card + electricity costs less than the alternative. All in US$ a month.
let ROI=null;
function drawRoi(keys,first,today){if(!first){ROI=null;jset("roiSub","Nothing recorded yet.");jset("roiBody","");jset("roiChart","");return}
  if(!SET.gpu){ROI=null;jset("roiSub",`<a href="#" onclick="setNum('gpu');return false">Enter what your graphics card cost</a> to see when it pays for itself.`);jset("roiBody","");jset("roiChart","");return}
  const age=Math.round((today-new Date(first+"T00:00"))/864e5)+1,span=Math.min(30,age),from=ymd(plusDays(today,1-span)),m=sumDays(Object.keys(HIST).filter(k=>k>=from&&k>=first).map(k=>HIST[k])),f=30/span;
  const card=SET.gpu,el=m.pc_wh/1000*SET.kwh*f,api=priceOf(CURP(),m)*f,x=SET.plan_x;
  const W=[["$100 plan","Claude Max or ChatGPT Pro",100,"#6aabf1"],["$200 plan","Claude Ultra or ChatGPT Pro",200,"#257de0"],["API",CURP()[1],api,"#c98500"]].map(([n,d,c,col])=>({n,d,c,col,t:c>el?card/(c-el):null,top:n==="API"?null:c+Math.max(0,api-c*x)}));
  ROI={card,el,W};const time=t=>t==null?"never at this pace":t<2?`${fmt(Math.max(1,Math.ceil(t*30)))} day${Math.ceil(t*30)>1?"s":""}`:t<24?`${fmt(t,1)} months`:`${fmt(t/12,1)} years`;
  jset("roiSub",`Your graphics card: <a href="#" onclick="setNum('gpu');return false">${money(SET.gpu)}</a> (click to change) · electricity ≈ ${money(el)} a month`);
  jset("roiBody",`<div class="roi3">${W.map(o=>`<div class="vbox"><div class="k">Instead of ${o.n==="API"?"the API":"a "+o.n}</div><div class="v">${time(o.t)}</div><div class="d">${o.d}: ${money(o.c)} a month<br>${o.c>el?`saves ${money(o.c-el)} a month, ${money(Math.abs((o.c-el)*12-card))} ${(o.c-el)*12<card?"still to go":"ahead"} after a year`:"cheaper than your electricity"}${o.top>o.c+0.5&&o.top>el?`<br>with API top-up when it runs out: ${time(card/(o.top-el))}`:""}</div></div>`).join("")}</div>`);
  roiChart()}
function roiChart(){const box=$("roiChart");if(!ROI||!box.clientWidth)return;const {card,el,W}=ROI,w=box.clientWidth,h=250,L=58,R=92,T=16,B=30;
  const ts=W.map(o=>o.t).filter(t=>t!=null),X=Math.min(60,Math.max(3,Math.ceil(Math.max(...ts,0)*1.35))),Y=Math.max(card+el*X,card*1.1)*1.45,px=t=>L+t/X*(w-L-R),py=v=>h-B-v/Y*(h-T-B);
  const step=X<=6?1:X<=14?2:X<=30?6:12,ys=[0,card,Y*0.98].slice(0,2);let g="";
  for(const v of ys)g+=`<line x1="${L}" x2="${w-R}" y1="${py(v)}" y2="${py(v)}" stroke="#27272a"/><text x="${L-8}" y="${py(v)+4}" text-anchor="end">${money(v,0)}</text>`;
  for(let t=0;t<=X;t+=step)g+=`<text x="${px(t)}" y="${h-10}" text-anchor="middle">${t===0?"start":t+" mo"}</text>`;
  const lines=[{n:"This PC",a:card,b:el,col:"#fafafa"},...W.map(o=>({n:o.n,a:0,b:o.c,col:o.col,t:o.t}))];let ends=[];
  for(const l of lines){const t1=l.b>0?Math.min(X,(Y-l.a)/l.b):X;g+=`<line x1="${px(0)}" y1="${py(l.a)}" x2="${px(t1)}" y2="${py(l.a+l.b*t1)}" stroke="${l.col}" stroke-width="2" stroke-linecap="round"/>`;ends.push({n:l.n,x:px(t1)+8,y:py(l.a+l.b*t1)+4,edge:t1>=X})}
  ends=ends.sort((a,b)=>a.y-b.y);for(let i=1;i<ends.length;i++)for(let j=0;j<i;j++)if(Math.abs(ends[i].x-ends[j].x)<74&&ends[i].y-ends[j].y<14)ends[i].y=ends[j].y+14;
  for(const e of ends)g+=`<text x="${e.x}" y="${e.y}" style="fill:#d4d4d8">${e.n}</text>`;
  for(const o of W)if(o.t!=null&&o.t<=X)g+=`<circle cx="${px(o.t)}" cy="${py(o.c*o.t)}" r="5" fill="${o.col}" stroke="#0c0c0f" stroke-width="2"/>`;
  if(g.includes("NaN"))return;
  {const l=$("roiX");if(l&&l.style.display!=="none")return}   // someone is reading it with the mouse
  jset("roiChart",`<svg width="${w}" height="${h}" role="img" aria-label="Total spent over time: this PC against a $100 plan, a $200 plan and the API">${g}<line id="roiX" y1="${T}" y2="${h-B}" stroke="#71717a" style="display:none"/></svg><div class="sub">Total spent over time. A dot marks where the card has paid for itself.</div>`);
  box._g={L,R,w,X}}
addEventListener("resize",()=>{if(VIEW==="recap")roiChart()});
const CURP=()=>PRICES[PSEL];
const isLocal=m=>/local|qwen|nemotron|gemma|llama|mistral|devstral|gpt-oss|glimmer/i.test(m||"");   // by its name in Codex
// The Codex chats on local models, by project. Same range as the totals above.
function drawMade(){const from=RDAYS?ymd(plusDays(NOW(),1-RDAYS)):"",H=$("hideNames").checked,pj={};$("hideNames2").checked=H;
  for(const c of (CHATS&&CHATS.list)||[])if(isLocal(c.model)&&c.output&&(!from||ymd(new Date(c.last))>=from))(pj[c.project||"No project"]??=[]).push(c);
  const P=Object.entries(pj).map(([n,l])=>[n,l.sort((a,b)=>new Date(b.last)-new Date(a.last))]).sort((a,b)=>new Date(b[1][0].last)-new Date(a[1][0].last)),nc=P.reduce((a,p)=>a+p[1].length,0),pl=(n,w)=>`${fmt(n)} ${w}${n===1?"":"s"}`;
  $("madeSum").textContent=nc?pl(nc,"Codex chat")+" in "+pl(P.length,"project"):"No saved Codex chats on a local model in this range.";
  const day=t=>new Date(t).toLocaleDateString(undefined,{day:"numeric",month:"short"});
  jset("madeBody",P.length?`<div class="mprojs" style="margin-top:14px">${P.slice(0,6).map(([n,l],k)=>`<button class="mproj" onclick="view('chats')"><b>${H?"Project "+String.fromCharCode(65+k):jesc(n)}</b><small>${pl(l.length,"chat")} · ${tk(l.reduce((a,c)=>a+c.output,0))} tokens written · ${day(l[0].last)}</small>${l.slice(0,3).map((c,j)=>`<span>${H?"Chat "+(j+1):jesc(c.title||"Untitled chat")}</span>`).join("")}${l.length>3?`<small>and ${l.length-3} more</small>`:""}</button>`).join("")}</div>`:"")}
// Everything at once: total tokens, a square per day, streaks. Days are local dates, like the server's.
let RDAYS=+(localStorage.getItem("recapDays")||0);
const plusDays=(d,n)=>new Date(d.getFullYear(),d.getMonth(),d.getDate()+n);
const allTok=d=>d?d.read+d.reused+d.written:0,big=x=>x>=1e9?fmt(x/1e9,2)+" billion":x>=1e6?fmt(x/1e6,1)+" million":fmt(x);
function recapRange(n){RDAYS=n;localStorage.setItem("recapDays",n);drawRecap()}
function drawRecap(){if(!HIST||VIEW!=="recap")return;drawMade();const now=NOW(),today=plusDays(now,0),keys=Object.keys(HIST).filter(k=>allTok(HIST[k])).sort(),first=keys[0];
  for(const b of $("rrange").children)b.classList.toggle("on",+b.dataset.d===RDAYS);
  const from=RDAYS?ymd(plusDays(today,1-RDAYS)):"",inR=Object.keys(HIST).filter(k=>k>=from).sort(),s=sumDays(inR.map(k=>HIST[k])),act=inR.filter(k=>allTok(HIST[k]));
  $("rlabel").textContent=first?`Tokens used on this PC, ${RDAYS?"last "+RDAYS+" days":"since "+dayName(first)}`:"Tokens used on this PC";
  $("rtotal").textContent=big(allTok(s));$("rsplit").textContent=`${tk(s.written)} written · ${tk(s.read)} read · ${tk(s.reused)} read again from memory`;
  // 26 weeks, Sunday on top
  const start=plusDays(today,-today.getDay()-25*7),max=Math.max(1,...keys.map(k=>allTok(HIST[k])));let h="<span></span>",pm=-1;
  for(let w=0;w<26;w++){const d=plusDays(start,w*7+6),m=d.getMonth();h+=`<span>${m!==pm&&w<25?d.toLocaleString(undefined,{month:"short"}):""}</span>`;pm=m}
  for(let r=0;r<7;r++){h+=`<span class="wd">${["","Mon","","Wed","","Fri",""][r]}</span>`;
    for(let w=0;w<26;w++){const d=plusDays(start,w*7+r),k=ymd(d),t=allTok(HIST[k]);h+=`<b data-k="${k}" class="${d>today?"fut":!first||k<first?"no":t?"h"+Math.max(1,Math.ceil(t/max*4)):"h0"}"></b>`}}
  jset("heat",h);{const w=$("heat").parentElement;if(!w._s){w._s=1;w.scrollLeft=w.scrollWidth}}
  // streaks: days in a row with work; today still counts as open
  const on=k=>allTok(HIST[k])>0;let best=0,run=0;if(first)for(let d=new Date((act[0]||first)+"T00:00");ymd(d)<=ymd(today);d=plusDays(d,1)){run=on(ymd(d))?run+1:0;best=Math.max(best,run)}
  let cur=0,d=on(ymd(today))?today:plusDays(today,-1);while(on(ymd(d))){cur++;d=plusDays(d,-1)}
  const top=act.reduce((a,k)=>!a||allTok(HIST[k])>allTok(HIST[a])?k:a,null),long=act.reduce((a,k)=>!a||HIST[k].busy_sec>HIST[a].busy_sec?k:a,null),n=x=>`${x} day${x===1?"":"s"}`;
  const by={};for(const c of (CHATS&&CHATS.list)||[])if(isLocal(c.model)&&(!from||ymd(new Date(c.last))>=from))by[c.model]=(by[c.model]||0)+c.output;
  const fav=Object.entries(by).sort((a,b)=>b[1]-a[1])[0],nice=m=>jesc(m.split("/").at(-1));
  // War and Peace is about 587,000 words; a token is about three quarters of a word
  const books=s.written*0.75/587000;$("rfun").textContent=s.written?`It wrote about ${tk(s.written*0.75)} words, ${books>=1.5?"as long as "+fmt(books,books<10?1:0)+" copies of War and Peace.":"about "+fmt(books*100)+"% of War and Peace."}`:"Nothing in this range yet.";
  const T=(k,v,d)=>`<div class="tile"><div class="k">${k}</div><div class="v">${v}</div><div class="d">${d||""}</div></div>`;
  jset("rtiles",T("Active days",fmt(act.length),RDAYS?`of the last ${RDAYS}`:first?`of ${Math.round((today-new Date(first+"T00:00"))/864e5)+1} since it started counting`:"")+T("Current streak",n(cur),"days in a row, up to today")+T("Longest streak",n(best),RDAYS?"in this range":"so far")+
   T("Busiest day",top?dayName(top):"–",top?big(allTok(HIST[top]))+" tokens":"")+T("Requests",fmt(s.requests),act.length?`about ${fmt(s.requests/act.length)} per active day`:"")+T("Time working",hrs(s.busy_sec),long?`most on ${dayName(long)}: ${hrs(HIST[long].busy_sec)}`:"")+
   T("Most used model",fav?nice(fav[0]):"–",fav?"by words written in saved Codex chats":"no saved chats in this range")+T(PC+"Electricity","≈ "+elec(s.pc_wh),`used ${RDAYS?"in the last "+RDAYS+" days":first?"since "+dayName(first):"so far"}, estimate`));
  const ps=$("psel3");if(!ps.options.length)ps.innerHTML=PRICES.map((P,i)=>`<option value="${i}">${P[0]} · ${P[1]}</option>`).join("");ps.value=PSEL;
  const span=RDAYS||(first?Math.round((today-new Date(first+"T00:00"))/864e5)+1:1);
  drawFlat(s,`What this is worth, ${RDAYS?"last "+RDAYS+" days":first?"since "+dayName(first):"so far"}`,"worth",Math.max(1,Math.ceil(span/30)));
  drawRoi(keys,first,today);
  const L=PRICES.map(P=>[P,priceOf(P,s)]),top1=Math.max(0.0001,...L.map(x=>x[1])),pc=s.pc_wh/1000*SET.kwh;
  const bar=(ic,n,v,txt,sub,c)=>`<div class="wrow"><span>${ic}${n}</span><div class="fbar"><i class="${c}" style="width:${v/top1*100}%"></i></div><b>${txt}</b><small>${sub}</small></div>`;
  jset("wmodels",allTok(s)?L.sort((a,b)=>b[1]-a[1]).map(([P,v])=>bar(logo(P[0]),P[1],v,money(v),pc>0?`${fmt(v/pc,v/pc<10?1:0)}× your electricity`:"","tp")).join("")+bar(PC,"This PC",pc,"≈ "+elec(s.pc_wh),"electricity",""):'<div class="sub">Nothing recorded here.</div>')}
{const tip=document.createElement("div");tip.id="htip";document.body.append(tip);const box=$("heat");
 box.addEventListener("mousemove",e=>{const k=e.target.dataset&&e.target.dataset.k;if(!k){tip.style.display="none";return}const d=HIST&&HIST[k],t=allTok(d);
  tip.innerHTML=`<b>${new Date(k+"T12:00").toLocaleDateString(undefined,{weekday:"short",day:"numeric",month:"short",year:"numeric"})}</b><br>${t?`${big(t)} tokens<br>${fmt(d.requests)} requests, ${hrs(d.busy_sec)}`:e.target.classList.contains("no")?"not recorded yet":"no work"}`;
  tip.style.display="block";const w=tip.offsetWidth;tip.style.left=Math.max(8,Math.min(innerWidth-w-8,e.clientX-w/2))+"px";tip.style.top=Math.max(8,e.clientY-tip.offsetHeight-14)+"px"});
 box.addEventListener("mouseleave",()=>tip.style.display="none");
 const rc=$("roiChart"),off=()=>{tip.style.display="none";const l=$("roiX");if(l)l.style.display="none"};
 rc.addEventListener("mousemove",e=>{const G=rc._g,l=$("roiX");if(!G||!l||!ROI)return;const x=e.clientX-rc.getBoundingClientRect().left;if(x<G.L||x>G.w-G.R){off();return}
  const t=(x-G.L)/(G.w-G.L-G.R)*G.X;l.setAttribute("x1",x);l.setAttribute("x2",x);l.style.display="";
  tip.innerHTML=`<b>After ${fmt(t,1)} months</b><br>This PC: ${money(ROI.card+ROI.el*t)}<br>`+ROI.W.map(o=>`${o.n}: ${money(o.c*t)}`).join("<br>");
  tip.style.display="block";const w=tip.offsetWidth;tip.style.left=Math.max(8,Math.min(innerWidth-w-8,e.clientX+14))+"px";tip.style.top=Math.max(8,e.clientY-tip.offsetHeight-14)+"px"});
 rc.addEventListener("mouseleave",off)}
// Flat plan against API for the month on screen. The provider chosen in "Price as" leads; both share one scale.
function flatModel(p){return PRICES[PSEL][0]===p[1]?PRICES[PSEL]:planModel(p)}
function flatPick(k,v){const p=PLANS.find(p=>p[0]===k);if(PRICES[PSEL][0]===p[1])pick(PRICES.indexOf(byName(v)));else localStorage.setItem("plan"+k,v);drawHist();drawRecap()}
function drawFlat(s,label,to="flat",months=1){const x=SET.plan_x,ways=p=>{const use=priceOf(flatModel(p),s);
    return [{n:"API, pay per use",fee:0,top:use,use},...p[3].map(([n,f])=>({n,fee:f*months,inc:f*months*x,top:Math.max(0,use-f*months*x),use}))]},sum=o=>o.fee+o.top;
  $(to+"Title").textContent=label;
  if(!(s.read+s.reused+s.written)){jset(to+"Body",'<div class="sub">Nothing recorded here.</div>');return}
  const own=PLANS.find(p=>p[1]===PRICES[PSEL][0]),lead=own||PLANS[0],L=ways(lead),api=own?L[0].use:CUR(s),flat=L.slice(1).reduce((a,b)=>sum(b)<sum(a)?b:a),
    mx=Math.max(...PLANS.flatMap(p=>ways(p).map(sum)),0.01),win=sum(flat)<api,full=n=>/^Pro/.test(n)?"ChatGPT "+n:"Claude "+n,
    vb=(w,k,v,d)=>`<div class="vbox ${w?"win":""}"><div class="k">${k}</div><div class="v">${v}</div><div class="d">${d}</div></div>`;
  jset(to+"Body",`<div class="versus">${vb(!win,logo(PRICES[PSEL][0])+PRICES[PSEL][1]+" API",money(api),"pay for every token")}<span>vs</span>${vb(win,logo(lead[1])+full(flat.n),money(sum(flat)),flat.top?`${money(flat.fee)} ${months>1?`for ${months} months`:"plan"} + ${money(flat.top)} API after it runs out`:months>1?`${months} months, covers all of this work`:"covers all of this work")}<span>vs</span>${vb(false,PC+"This PC","≈ "+elec(s.pc_wh),"electricity used, estimate")}</div>
   <p class="verdict">${own?"":PRICES[PSEL][0]+" has no flat plan here, so this compares with "+lead[0]+". "}${win?`<b>The flat plan would be cheaper by ${money(api-sum(flat))}.</b> `:`<b>API would be cheaper by ${money(sum(flat)-api)}.</b> `}A ${money(lead[3][0][1])} plan starts to pay off once a month's API use passes ${money(lead[3][0][1])}.</p>
   <div class="fgroups">${PLANS.map(p=>{const W=ways(p),best=W.reduce((a,b)=>sum(b)<sum(a)?b:a);return `<div class="plan"><h3><span>${logo(p[1])}${p[0]}</span><select aria-label="${p[0]} model" onchange="flatPick('${p[0]}',this.value)">${PRICES.filter(P=>P[0]===p[1]).map(P=>`<option ${P===flatModel(p)?"selected":""}>${P[1]}</option>`).join("")}</select></h3>${W.map(o=>`<div class="frow"><div class="t"><span>${o.n}${o===best?'<span class="badge">cheapest</span>':""}</span><b>${money(sum(o))}</b></div><div class="fbar">${o.fee?`<i style="width:${o.fee/mx*100}%"></i>`:""}${o.top>0.005?`<i class="tp" style="width:${o.top/mx*100}%"></i>`:""}</div><small>${!o.fee?"no monthly fee":o.top?`fee ${money(o.fee)}, covers ${fmt(o.inc/o.use*100)}% of the work, then API`:`fee ${money(o.fee)}, covers it all`}</small><em>${o.fee?`Fee ${money(o.fee)} + `:""}API ${money(o.top)}</em></div>`).join("")}</div>`}).join("")}</div>
   <div class="key"><span><i></i>Plan fee</span><span><i class="tp"></i>API use</span><span>Assumes a plan includes <a href="#" onclick="setNum('plan_x');return false">${x}×</a> its price in use: a guess, click to change.</span></div>`)}
function drawHist(){if(!HIST)return;
  const ps=$("psel");if(!ps.options.length)ps.innerHTML=PRICES.map((P,i)=>`<option value="${i}">${P[0]} · ${P[1]}</option>`).join("");ps.value=PSEL;
  $("barsTitle").textContent=`Est. API cost per day (${PRICES[PSEL][1]} prices)`;const [y,m]=MON.split("-").map(Number);
  $("mname").textContent=new Date(y,m-1,1).toLocaleString(undefined,{month:"long",year:"numeric"});
  const nd=new Date(y,m,0).getDate(),dayList=[];for(let i=1;i<=nd;i++){const k=`${MON}-${String(i).padStart(2,"0")}`;dayList.push([k,HIST[k]])}
  const s=sumDays(dayList.filter(x=>x[1]).map(x=>x[1]));
  const tile=(k,v,d)=>`<div class="tile"><div class="k">${k}</div><div class="v">${v}</div><div class="d">${d||""}</div></div>`;
  $("mtiles").innerHTML=tile(`${logo(PRICES[PSEL][0])}Est. cost (${PRICES[PSEL][1]})`,money(CUR(s),2),(()=>{const v=PRICES.map(P=>[P[1],priceOf(P,s)]).sort((a,b)=>a[1]-b[1]);return `range: ${money(v[0][1],2)} (${v[0][0]}) – ${money(v.at(-1)[1],2)} (${v.at(-1)[0]})`})())+
    tile("Tokens written",tk(s.written),`${tk(s.read)} read · ${tk(s.reused)} reused`)+
    tile("Requests",fmt(s.requests),`${s.days} active day${s.days==1?"":"s"}`)+
    tile("Busy time",hrs(s.busy_sec),"reading or writing")+
    tile("Avg writing speed",s.dsec?fmt(s.written/s.dsec)+" tok/s":"–","decode")+
    tile("Avg reading speed",s.psec?fmt(s.read/s.psec)+" tok/s":"–","prefill")+
    tile("Peak GPU temp",s.temp_max==null?"–":fmt(s.temp_max)+" °C","under ~83 °C is comfortable")+
    tile("Electricity (estimate)","≈ "+elec(s.pc_wh),`${kwh(s.pc_wh)} at ${money(SET.kwh)}/kWh${s.gpu_only?` · ${s.gpu_only} day${s.gpu_only===1?"":"s"} estimated from hours on`:""}`);
  drawFlat(s,`Flat plan or API? ${$("mname").textContent}${MON===ymd(NOW()).slice(0,7)?" so far":""}`);
  // bars
  const vals=dayList.map(([k,d])=>d?CUR(d):0),mx=Math.max(0.01,...vals);
  jset("bars",vals.map((v,i)=>`<div>${v===mx&&v>0.01?`<b>${money(v,0)}</b>`:""}<i class="${v>0?"":"z"}" style="${v>0?`height:${Math.max(1.5,v/mx*78)}%`:""}"></i><u>${i%2?"":i+1}</u><em>${dayName(dayList[i][0])} · ${money(v)}</em></div>`).join(""));
  // days table
  const rows=dayList.filter(x=>x[1]&&(x[1].written||x[1].read||dayWh(x[1])>1)).reverse();
  $("dtable").innerHTML=`<tr><th>Day</th><th>Written</th><th>Read</th><th>Reused</th><th>Requests</th><th>Busy</th><th>Writing</th><th>Reading</th><th>Peak °C</th><th>kWh</th><th>Electricity</th><th>API price</th></tr>`+
   (rows.length?rows.map(([k,d])=>`<tr><td>${new Date(k+"T12:00").toLocaleDateString(undefined,{weekday:"short",day:"numeric",month:"short"})}</td><td>${tk(d.written)}</td><td>${tk(d.read)}</td><td>${tk(d.reused)}</td><td>${fmt(d.requests)}</td><td>${hrs(d.busy_sec)}</td><td>${d.dsec?fmt(d.written/d.dsec):"–"}</td><td>${d.psec?fmt(d.read/d.psec):"–"}</td><td>${d.temp_max==null?"–":fmt(d.temp_max)}</td><td>${fmt(dayWh(d)/1000,2)}${d.rough?"*":""}</td><td>${elec(dayWh(d))}</td><td>${money(CUR(d),2)}</td></tr>`).join("")
   :`<tr><td colspan="12" style="text-align:left;color:var(--dim)">Nothing recorded this month.</td></tr>`);
  // months table
  const months={};for(const [k,d] of Object.entries(HIST)){(months[k.slice(0,7)] ||= []).push(d)}
  const mk=Object.keys(months).sort().reverse();
  $("mtable").innerHTML=`<tr><th>Month</th><th>Active days</th><th>Written</th><th>Read</th><th>Requests</th><th>Busy</th><th>Writing</th><th>Reading</th><th>kWh</th><th>Electricity</th><th>API price (${PRICES[PSEL][1]})</th><th>Cheapest listed</th></tr>`+
   mk.map(k=>{const s=sumDays(months[k]),[yy,mm]=k.split("-").map(Number);return `<tr class="click ${k===MON?"sel":""}" onclick="MON='${k}';drawHist()"><td>${new Date(yy,mm-1,1).toLocaleString(undefined,{month:"short",year:"numeric"})}</td><td>${s.days}</td><td>${tk(s.written)}</td><td>${tk(s.read)}</td><td>${fmt(s.requests)}</td><td>${hrs(s.busy_sec)}</td><td>${s.dsec?fmt(s.written/s.dsec):"–"}</td><td>${s.psec?fmt(s.read/s.psec):"–"}</td><td>${fmt(s.pc_wh/1000,2)}</td><td>${elec(s.pc_wh)}</td><td>${money(CUR(s),2)}</td><td>${money(Math.min(...PRICES.map(P=>priceOf(P,s))),2)}</td></tr>`}).join("");
}
setInterval(()=>{if(VIEW==="hist")loadHist();if(VIEW==="chats"||VIEW==="recap"&&!menuOpen())loadChats()},30000);
// Recap follows the counters while it is on screen. It waits up to 30 s for an open menu, which a redraw would close.
let SELAT=0;for(const t of ["focusin","pointerdown","keydown"])addEventListener(t,e=>{if(e.target.tagName==="SELECT")SELAT=Date.now()},true);
const menuOpen=()=>{const a=document.activeElement;return !!a&&a.tagName==="SELECT"&&Date.now()-SELAT<30000};
const recapLive=()=>{if(VIEW!=="recap"||document.hidden||menuOpen())return;loadHist()};
setInterval(recapLive,3000);addEventListener("visibilitychange",recapLive);
{const q=new URLSearchParams(location.search);$("hideNames").checked=q.get("hide")==="1"||localStorage.getItem("hideNames")==="1";const tb=q.get("tab");if(tb==="history")view("hist");else if(tb==="chats")view("chats");else if(tb==="recap")view("recap");}
addEventListener("mouseover",e=>{const i=e.target.closest&&e.target.closest(".i");if(!i)return;const t=i.querySelector(".tip"),w=Math.min(320,innerWidth-24),x=i.getBoundingClientRect().left;
  t.style.width=w+"px";t.style.left=Math.max(12-x,Math.min(-10,innerWidth-24-w-x))+"px"});
tick();setInterval(tick,1000);
</script></main></div></body></html>"""


if __name__ == "__main__":
    threading.Thread(target=poller, daemon=True).start()
    threading.Thread(target=spill_poller, daemon=True).start()
    if DEMO:
        chats_state["list"], chats_state["scanned"] = example("chats.json"), time.time()
    else:
        threading.Thread(target=chats_poller, daemon=True).start()
        if sys.platform.startswith("linux"):
            threading.Thread(target=boots_poller, daemon=True).start()
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        print(f"Port {PORT} is busy: the dashboard is probably already running. Opening it.")
        if not os.environ.get("DASH_NO_BROWSER"):
            webbrowser.open(f"http://127.0.0.1:{PORT}")
        raise SystemExit
    print(f"Local AI dashboard: http://127.0.0.1:{PORT}   (close this window to stop)")
    if not os.environ.get("DASH_NO_BROWSER"):  # for starting it at login without a tab popping up
        webbrowser.open(f"http://127.0.0.1:{PORT}")
    srv.serve_forever()
