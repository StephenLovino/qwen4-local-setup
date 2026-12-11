# Run Qwen4-35B-A3B locally, for any graphics card

![Run Qwen4-35B-A3B on your own PC](images/hero.png)

Qwen4-35B-A3B is a 35B "mixture of experts" model, and only about 3B of it works on each word. That makes it fast enough to run at home, even on modest cards. Which program to use depends on your graphics card.

> In testing, it ran cooler than AAA gaming on the same PC (see [Is it safe for my GPU?](#is-it-safe-for-my-gpu-heat)). You use this guide at your own risk; see the [Disclaimer](#disclaimer).

## Easiest way: let an AI walk you through it

Open one of these. The chat starts with a message that points the AI at this guide; press Enter to send it:

- **[Set up with Claude](https://claude.ai/new?q=Help%20me%20run%20the%20Qwen4-35B-A3B%20AI%20model%20locally%20on%20my%20Windows%20PC.%20First%20read%20this%20setup%20guide%2C%20including%20its%20%27Instructions%20for%20AI%20assistants%27%20section%20at%20the%20end%3A%20https%3A%2F%2Fraw.githubusercontent.com%2FStephenLovino%2Fqwen4-local-setup%2Fmain%2FREADME.md%20-%20then%20follow%20those%20instructions%20and%20walk%20me%20through%20it%20one%20step%20at%20a%20time.)**
- **[Set up with ChatGPT](https://chatgpt.com/?q=Help%20me%20run%20the%20Qwen4-35B-A3B%20AI%20model%20locally%20on%20my%20Windows%20PC.%20First%20read%20this%20setup%20guide%2C%20including%20its%20%27Instructions%20for%20AI%20assistants%27%20section%20at%20the%20end%3A%20https%3A%2F%2Fraw.githubusercontent.com%2FStephenLovino%2Fqwen4-local-setup%2Fmain%2FREADME.md%20-%20then%20follow%20those%20instructions%20and%20walk%20me%20through%20it%20one%20step%20at%20a%20time.)**
- **Gemini or any other AI:** copy the message below into a new chat.

```text
Help me run the Qwen4-35B-A3B AI model locally on my Windows PC. First read this setup guide, including its 'Instructions for AI assistants' section at the end: https://raw.githubusercontent.com/StephenLovino/qwen4-local-setup/main/README.md - then follow those instructions and walk me through it one step at a time.
```

If the AI says it can't open links, paste this whole page into the chat instead.

The AI will ask for your PC details. To get them in one go, download [check-my-pc.ps1](check-my-pc.ps1) and run it in PowerShell from the folder you saved it in. It only reads your hardware info; it changes and sends nothing:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\check-my-pc.ps1
```

Then paste what it prints into the chat.

Prefer to do it yourself? The full guide follows.

## 1. Pick your path

![Which path is mine?](images/pick-your-path.png)

### VRAM vs RAM: why it matters

Your PC has two kinds of memory, and the model runs very differently depending on where it sits:

| | **VRAM** (graphics card memory) | **RAM** (system memory) |
|---|---|---|
| Where it is | On the graphics card | On the motherboard |
| Speed for AI | **Very fast**, about 450 GB/s on an RTX 5060 Ti | Much slower to the GPU, about 30–60 GB/s across PCIe |
| Typical size | 8–24 GB | 16–64 GB |
| Where to check | Task Manager → Performance → **GPU** → "Dedicated GPU memory" | Task Manager → Performance → **Memory** |

**Goal: fit as much of the model in VRAM as you can.** Every part of the model that spills into RAM has to cross to the card while it writes, and that is what slows things down. Roughly:
- **All in VRAM** (16 GB card, 2-bit model): **~240 tok/s on code, ~130–150 on prose and long chats**
- **Mostly in VRAM, some in RAM** (12 GB card): **~70 tok/s**
- **Mostly in RAM** (8 GB card): **~25–30 tok/s**

RAM is the backup. It lets smaller cards run the model at all, but it can't match VRAM speed. That's also why the guide uses a 2-bit model on 16 GB cards: it's a little less precise than 4-bit, but it fits entirely in VRAM and runs about 1.5x faster.

> **Shared GPU memory doesn't count.** Task Manager also shows "Shared GPU memory". That's just RAM the card can borrow, at RAM speed. Only "Dedicated GPU memory" is VRAM.

### Find your row

| VRAM | Example cards | RAM | Use | Where the model sits | Writing speed |
|---|---|---|---|---|---|
| **24 GB+** | RTX 3090, 4090, 5090 | 16 GB+ | **Path A: NInfer**, 4-bit | All in VRAM | ~300+ tok/s (reported, not measured here) |
| **16 GB** | RTX 5060 Ti 16 GB, 4060 Ti 16 GB, 4080, 5070 Ti, 5080 | 16 GB+ | **Path A: NInfer**, 2-bit | All in VRAM | **~240 tok/s on code, ~130–150 on prose** (measured) |
| **12 GB** | RTX 3060 12 GB, 4070, 5070 | **32 GB+** | **Path A: NInfer**, 2-bit, RAM mode | Mostly VRAM, rest in RAM | **~70 tok/s** (measured, 12 GB card simulated) |
| **12–16 GB**, RTX 50 only | RTX 5070, 5060 Ti, 5070 Ti, 5080 | **24 GB+** | **Path B: Basalt**, 4-bit (full quality) | VRAM + RAM by design | **~100–150 tok/s** on 16 GB (measured); 12 GB not measured |
| **8 GB** | RTX 3070, 4060, 5060 | 32 GB | **Path C: llama.cpp** + Unsloth model | Mostly in RAM | **~30 tok/s** (measured, real RTX 5060 8 GB); NInfer RAM mode ~24 (simulated) |
| **6 GB or less**, or no NVIDIA card | GTX 10/16, AMD, Intel, laptops, CPU only | 16 GB+ | **Path C: llama.cpp** (or the Unsloth app) | Mostly or all in RAM | ~8–30 tok/s (estimate, depends on CPU and RAM) |

If you only have **16 GB of RAM**, use Path C whatever your card, unless your card has 16 GB+ of VRAM.
Examples:
- **RTX 4070 12 GB + 32 GB RAM:** NInfer with part of the model in RAM, ~70 tok/s. Fast enough for Codex.
- **RTX 5070 12 GB + 32 GB RAM:** the same NInfer setup (~70 tok/s, 2-bit), or Basalt for 4-bit quality.
- **RTX 4060 8 GB + 32 GB RAM:** llama.cpp with Unsloth's 3-bit model, ~30 tok/s. Good for chat, slow for long coding sessions.
- **RTX 3060 12 GB + 16 GB RAM:** not enough RAM for NInfer's RAM mode. Use llama.cpp with Unsloth's 2-bit model.
- **Laptop with Intel/AMD graphics + 32 GB RAM:** llama.cpp (CPU or Vulkan build), ~8–15 tok/s.

Rough rules:
- **NInfer** is fastest when the whole model fits in VRAM (16 GB+). With 12 GB plus 32 GB of RAM it still does well, keeping the most-used parts on the card and the rest in RAM. On 8 GB the RAM traffic slows it down to llama.cpp speed.
- **Windows lets a graphics card lock about half your RAM, minus 4 GB.** That's why NInfer's RAM mode needs 32 GB: with 16 GB of RAM it would read from the SSD and get slow.
- **Basalt** only runs on **RTX 50-series** cards. It's built to keep the most-used parts on the card and the rest in RAM, and it gives full 4-bit quality.
- **llama.cpp** runs on almost anything, but it's the slowest of the three on NVIDIA cards that can run NInfer. **Unsloth** makes the best small models for it, and its free Unsloth app runs the same models in a chat window.

**Measured how:** speeds marked "measured" were tested on an RTX 5060 Ti 16 GB with 31 GB RAM. The 8 GB and 12 GB NInfer numbers come from the same card, limited to what an 8 GB or 12 GB card holds. The llama.cpp 8 GB number is from a real RTX 5060 8 GB. Your speed may differ.

You need an SSD with enough free space for the downloads (sizes are listed below), plus about 10 GB to spare.

---

## Path A: NInfer (NVIDIA RTX 20-series or newer, 12 GB+)

### Downloads
1. **NInfer-all (the program):** https://github.com/iamwavecut/ninfer-all/releases. Take the Windows CUDA zip from the latest release. Only this fork runs these models; the regular NInfer refuses them.
2. **The model**, picked by your VRAM:

   | VRAM | Model | Size |
   |---|---|---|
   | 12 or 16 GB | https://huggingface.co/WaveCut/Qwen4-35B-A3B-GSQ-RCO-IQ2_S-NInfer-v3 (2-bit) | 14 GB |
   | 24 GB+ | https://huggingface.co/WaveCut/Qwen4-35B-A3B-UD-IQ4_XS-NInfer-v3 (4-bit, made from Unsloth's quant, best quality) | 20 GB |

3. **The n-gram table:** https://huggingface.co/WaveCut/Qwen4-35B-A3B-ngram-table-NInfer-v3
   - For the 2-bit (GSQ-RCO) model, take the **Q8_0** file (20 GB) or the BF16 file. The smaller tables don't work with it.
   - For the 4-bit (UD) model, take any table. IQ4_NL (11 GB) is fine if disk space is short.
### Start it: 16 GB or more (everything on the card)
Unzip NInfer, then run this from that folder. Change the two file paths to where you saved the files:

```powershell
.\ninfer-serve.exe "D:\models\Qwen4-35B-A3B-GSQ-RCO-IQ2_S-ninfer-v3.ninfer" --ngram-table "D:\models\Qwen4-35B-A3B-ngram-table-Q8_0-ninfer-v3.ninfer" --model-id Qwen4-35B-A3B --host 127.0.0.1 --port 8091 --max-context 131072 --kv-dtype rk8v4 --prefill-chunk 512 --host-cache-mib 2048 --vision --vision-residency overlay --vision-max-merged 2048 --spec mtp --draft-tokens 3
```

- **Drafter:** `--spec mtp --draft-tokens 3` is the best all-round choice. On an RTX 5060 Ti 16 GB it measured ~133 tok/s on prose (DFlash2: ~107), ~150 after a 124K-token chat (DFlash2: ~92) and ~240 on code (DFlash2: ~249). For code-only use, `--spec dflash2 --draft-tokens 6 --draft-min-p 0.6` is a hair faster.
- **16 GB cards:** keep `--kv-dtype rk8v4` and `--prefill-chunk 512`. Without them it runs out of graphics memory and slows down.
- **24 GB cards:** use the same command with your model and table files.
- **If the log says** something `exceeds its WDDM dedicated VRAM budget`, the model doesn't fit on the card. Close other GPU apps, lower `--max-context` (try 65536), or use the RAM mode below.

### Start it: 12 GB card + 32 GB RAM (part of the model in RAM)

The same files, but the model's "experts" live in RAM and the card keeps a cache of the most-used ones:

```powershell
.\ninfer-serve.exe "D:\models\Qwen4-35B-A3B-GSQ-RCO-IQ2_S-ninfer-v3.ninfer" --ngram-table "D:\models\Qwen4-35B-A3B-ngram-table-Q8_0-ninfer-v3.ninfer" --model-id Qwen4-35B-A3B --host 127.0.0.1 --port 8091 --max-context 32768 --kv-dtype rk8v4 --prefill-chunk 512 --host-cache-mib 2048 --expert-residency host --expert-cache-mib 4608 --spec dflash2 --draft-tokens 6 --draft-min-p 0.6
```

- `--expert-cache-mib` is how much of the card holds model parts: about **4608** on a 12 GB card. If the log warns about the VRAM budget, lower it in steps of 512.
- It locks about 7–10 GB of RAM. To leave more for your browser, add `--expert-host-mib 6144` (or another number in MB). Anything that doesn't fit is read from the SSD, which is slower.
- `--max-context 32768` keeps memory use down. Try 65536 once it runs well.
- **8 GB cards** can use this too, with `--expert-cache-mib 1024`, but it measured ~24 tok/s, a bit slower than llama.cpp. Path C is usually the better pick there.
### Why it's so fast: the drafter (MTP)

Normally a model writes one word (token) at a time, and each word means reading the model from memory again. A
**drafter** guesses the next few words ahead. The model then checks all the guesses in a single pass and keeps the ones it
agrees with. When the guesses are right, you get several words for the price of one. When they're wrong, nothing is lost:
the model throws them away and writes the word itself, so **the answer is exactly the same as without a drafter**. Only the
speed changes.

Qwen4 comes with its own built-in drafter, called **MTP** ("multi-token prediction"). NInfer also offers a separate, bigger
drafter called **DFlash2**. Which one is faster depends on what you're writing:

| Drafter | Setting | Prose and chat | Long chat (124K) | Code |
|---|---|---|---|---|
| **MTP** (recommended) | `--spec mtp --draft-tokens 3` | **~133 tok/s** | **~150 tok/s** | ~240 tok/s |
| DFlash2 | `--spec dflash2 --draft-tokens 6 --draft-min-p 0.6` | ~107 tok/s | ~92 tok/s | ~249 tok/s |
| None | `--spec none` | slowest | slowest | slowest |

Measured on an RTX 5060 Ti 16 GB with the 2-bit model.

- **Why code is faster:** code is predictable (brackets, repeated names), so more guesses are right. Ordinary prose is
  harder to guess.
- **Why more guesses isn't always better:** each wrong guess still costs work, and on this kind of model (a "mixture of
  experts") checking guesses wakes up extra parts of the model. Three short MTP guesses beat six DFlash2 guesses except on
  pure code.
- **It depends on your card.** It's a big win when the whole model is in VRAM (16 GB+). On 12 GB it should still help, but that's not measured here. On **8 GB**, leave it off: other people's tests found it no faster or slower (see Path C).
- **How to see it working:** the log line `mtp accepted 4,039/15,594` counts the guesses that were kept. A higher share
  means faster writing.

### What it looks like when it's working

A real NInfer window on an RTX 5060 Ti 16 GB, serving Codex during a long coding session:

![NInfer server log while Codex is working](images/ninfer-log.png)

How to read it:
- **`throughput | 5.0s | decode 150 tok/s`** is the writing speed over the last 5 seconds. About 130–170 tok/s is typical for prose and long chats; code reaches ~240.
- **`req#64 done | … prompt 84,619 | … cache 83,489 (98.7%)`**: this request sent an 84K-token conversation, and 98.7% of it was reused from the previous turn, so the reply started in about a second (`TTFT 1.1s`).
- **`prefill … tok/s`** is how fast it reads new prompt text.
- **`mtp accepted 4,039/15,594`** counts the guessed-ahead (draft) tokens that were kept. This is what makes it fast.

---

## Path B: Basalt (RTX 50-series)

Basalt needs an **RTX 50-series** card (it uses their 4-bit hardware) and a driver that shows **CUDA 13** in `nvidia-smi`. Your VRAM and RAM together should be at least about 22 GB. It was measured on a 16 GB card. On 12 GB it should work with a smaller context (`--max-context 65536`), but that hasn't been measured. 8 GB cards haven't been tested; use Path C there.

### Downloads
1. **Basalt (the program):** https://github.com/jesdga95/basalt/releases. Take `basalt-vX.Y.Z-windows-x64.zip`.
2. **The model pack (34 GB):** https://huggingface.co/jesdga/Qwen4-35B-A3B-Basalt. Take the `Qwen4-35B-A3B-NVFP4.basalt` file.

### Set it up
In the unzipped Basalt folder:

```powershell
python -m venv .venv
```

```powershell
.venv\Scripts\python -m pip install -r requirements.txt
```

If you get an error about a missing `cublas64_13.dll` or `cudart64_13.dll`, install NVIDIA's CUDA 13 runtime into the same `.venv` (`nvidia-cuda-runtime` and `nvidia-cublas`). Then add `.venv\Lib\site-packages\nvidia\cu13\bin\x86_64` to your PATH.

### Start it

```powershell
.\bin\basalt.exe serve "D:\models\Qwen4-35B-A3B-NVFP4.basalt" --host 127.0.0.1 --port 8091 --alias Qwen4-35B-A3B --vision dynamic --image-remote-only --kv int8 --max-context 131072 --resident-budget-gib 2 --max-running 1 --checkpoint-pool-mib 768 --conversation-cache-slots 2
```

- `--resident-budget-gib` is how much RAM (in GB) Basalt holds for the model. Use **2** with 32 GB of RAM, **4–6** with 48–64 GB, and **1** with 16 GB (also set `--max-context 32768` and close your browser).
- Starting needs about that number **+ 7.5 GB of free RAM**. If you get `--resident-budget-gib … too high`, close some apps or use a lower number.
- **12 GB cards:** use `--max-context 65536` or lower.
- If you get "RAM low" while it's running, close browser tabs. It doesn't need a restart.

---

## Path C: llama.cpp + Unsloth models (8 GB or smaller cards, AMD/Intel, or CPU only)

This is the path that runs on almost anything. It's slower than NInfer and Basalt, so use it when those don't fit your PC. It uses **Unsloth's "UD" (Dynamic) quants**, which kept their quality better than plain quants of the same size in testing.

### Downloads
1. **llama.cpp:** https://github.com/ggml-org/llama.cpp/releases. Use build b12977 or newer.
   - Any NVIDIA card: the `win-cuda-12.x-x64` zip, plus the matching `cudart` zip.
   - AMD, Intel or GTX 900 and older: the `win-vulkan-x64` zip.
   - No GPU: the `win-cpu-x64` zip.
2. **The model (by Unsloth):** https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF. Download **both** files in one folder (the `-00001-` file and the `-00002-` file). The second file is always 11.5 GB; it stays on the SSD and doesn't use RAM.

   Pick the folder by your VRAM + RAM added together:

   | VRAM + RAM | Folder | First file | Notes |
   |---|---|---|---|
   | ~20–24 GB (e.g. 6–8 GB card + 16 GB RAM) | `UD-IQ2_XXS` | 11.9 GB | Close your browser while using it; set a 32K context |
   | ~28–36 GB (e.g. 8 GB card + 24–32 GB RAM) | `UD-IQ3_XXS` | 17.2 GB | **Best pick for most people.** Scored 15/15 on a small coding test |
   | ~40 GB+ (e.g. 12 GB card + 32 GB RAM) | `UD-Q4_K_XL` | 24.7 GB | Best quality |

   Rule: **the first file + about 6 GB** should fit in your VRAM + RAM together. Avoid the 1-bit folders unless nothing else fits; their quality drops a lot.

### Start it
Unzip llama.cpp, then run this from that folder. Change the path, and set `-t` to your CPU's **physical** core count:

```powershell
.\llama-server.exe -m "D:\models\Qwen4-35B-A3B-UD-IQ3_XXS-00001-of-00002.gguf" --host 127.0.0.1 --port 8091 --alias Qwen4-35B-A3B -ngl 99 --n-cpu-moe 30 -c 32768 -fa on -ctk q8_0 -ctv q8_0 --jinja -t 6 --temp 1.0 --top-p 0.95 --top-k 20
```

**Tune `--n-cpu-moe`:** it says how many of the model's 40 layers keep their experts on the CPU.
- If it fails to start or runs out of memory, **raise** it, up to 40.
- If `nvidia-smi` shows lots of free VRAM, **lower** it, a few at a time, until VRAM is about 90% used.
- Each step down makes it faster.

Other settings:
- **Context:** `-c 32768` is a good start on 6–8 GB cards. Coding agents want 65536 or more if your card can hold it.
- **Old cards:** if they error on `-fa on`, remove it and use `-ctk f16 -ctv f16` with a smaller `-c`.
- **No GPU:** remove `-ngl 99` and `--n-cpu-moe 30`.
- **Don't add MTP or another drafter on 8 GB cards.** Most of the model sits in RAM there, and checking drafted words pulls in extra parts from RAM. Owners of 8 GB RTX 4060 cards measured it as a wash or slower ([26.5 vs 28.3 tok/s](https://dev.to/8gblab/qwen4-35b-a3b-hits-3043-toks-on-8gb-vram-speculative-decoding-acceptance-rate-decided-it-1515), [51.2 vs 50.2 on Strata](https://dev.to/8gblab/qwen4-35b-a3b-hits-5122-toks-on-8gb-vram-the-official-strata-release-beat-the-pr-trial-49ed)).

On small cards, reading long prompts is the slow part: a 30K-token prompt can take a minute or two. That's fine for chat. Coding agents like Codex feel slow here, so use a smaller context or keep chats short.

### Easier option: the Unsloth app (chat only)

If you just want to chat and don't need Codex or Hermes, [Unsloth Studio](https://unsloth.ai/docs/get-started/unsloth-studio) is a free app from the makers of these models. It runs the same Unsloth GGUF files in a chat window, with no commands to type. Get the desktop app from the [Unsloth GitHub page](https://github.com/unslothai/unsloth) or unsloth.ai, then search for `unsloth/Qwen4-35B-A3B-GGUF` in it and pick the same folder size as in the table above.

- It's in **beta**, so expect changes.
- It uses the same kind of engine as llama.cpp, so expect about the same speed.
- It hasn't been tested with this guide's settings. For Codex or Hermes, use llama.cpp above, since this guide's app setup is written for it.

---

## Connect your app (all paths)

![How your apps reach the model](images/how-it-connects.png)

Each path runs the same OpenAI-compatible API:
- Base URL: `http://127.0.0.1:8091/v1`
- Model: `Qwen4-35B-A3B`
- API key: any text (it isn't checked)

Because every path uses the same address and model name, you can switch programs without changing your app settings.

**Check that it's running first:** open http://127.0.0.1:8091/v1/models in your browser. It should list `Qwen4-35B-A3B`.

### Codex (app or CLI), through opencodex

Codex only talks to OpenAI by default. [opencodex](https://github.com/lidge-jun/opencodex) (MIT, by lidge-jun) is a small proxy on your PC that lets Codex use other models, including this one. It needs [Node.js](https://nodejs.org) installed.

1. Install opencodex and run its setup:

   ```powershell
   npm install -g @bitkyc08/opencodex
   ```

   ```powershell
   ocx setup
   ```

2. Add the local model as a provider. Open `%USERPROFILE%\.opencodex\config.json` and make a copy of it first. Then add this inside `"providers": { ... }`. If there are other providers there, put a comma between them:

   ```json
   "local-qwen4": {
     "adapter": "openai-chat",
     "baseUrl": "http://127.0.0.1:8091/v1",
     "allowPrivateNetwork": true,
     "modelContextWindows":         { "Qwen4-35B-A3B": 131072 },
     "modelAutoCompactTokenLimits": { "Qwen4-35B-A3B": 80000 },
     "modelInputModalities":        { "Qwen4-35B-A3B": ["text", "image"] }
   }
   ```

   - The context window must match the server's `--max-context`. If you used a smaller context (for example `32768` on Path C), use that number here, and set the auto-compact value to about 60% of it.
   - Only keep the `modelInputModalities` line (screenshots in Codex) when the model can see images: NInfer with `--vision`, or Basalt with `--vision dynamic`. Otherwise remove it.

3. Load it into Codex:

   ```powershell
   ocx sync
   ```

4. Fully close Codex and open it again. Pick `local-qwen4/Qwen4-35B-A3B` in the model picker, then **start a new chat**. Older chats keep the model they started with.

If something goes wrong:
- **"Codex ran out of room in the model's context window"**: the auto-compact number is too high. Lower it, run `ocx sync`, restart Codex, and start a new chat. Files it already edited stay on disk.
- **The model isn't in the picker**: run `ocx sync` again, then restart Codex.
- **To go back to plain Codex:** run `ocx stop`. It stops the proxy and restores normal Codex.

### Hermes Agent

[Hermes Agent](https://github.com/NousResearch/hermes-agent) can use any OpenAI-compatible server as a custom provider.

1. Close Hermes. Open its `config.yaml` and make a copy of it first:
   - Windows desktop app: `%LOCALAPPDATA%\hermes\config.yaml`
   - Command-line install: `~/.hermes/config.yaml`
2. Add this under `providers:`. Keep the two-space indents exactly as shown:

   ```yaml
   providers:
     local-qwen4:
       name: Qwen4-35B-A3B (local)
       base_url: http://127.0.0.1:8091/v1
       model: Qwen4-35B-A3B
       discover_models: true
       models:
         Qwen4-35B-A3B:
           context_length: 131072
       context_length: 131072
   ```

   If `providers:` already exists, add only the `local-qwen4:` block under it, at the same indent as the other providers. Match `context_length` to the server's `--max-context`.
3. Start Hermes and pick **Qwen4-35B-A3B (local)** in the model picker. Send one message, and check that it shows up in the model server's window.

Hermes uses a lot of context for its tools and memory. On small cards (Path C with 32K context), expect slower first replies.

### Other apps

Open WebUI, Continue, Cline, Roo, Zed, Jan, AnythingLLM and similar apps: add an "OpenAI-compatible" provider with the base URL, model name and any API key from above. Set the context length to match the server's `--max-context`.

## Tips
- **Context:** if your coding tool has an auto-compact setting, set it to about **60% of your context** (80K for a 131K context). If it's higher, long chats can go over the limit and every request gets rejected.
- **One model at a time:** close other GPU apps (LM Studio, Ollama, games, another model server) before starting one.
- **It uses most of your PC:** most of your graphics memory and several GB of RAM. Close the window when you're done to get it all back. If your daily PC struggles, run it on a second PC and connect over your home network with that PC's IP address in place of `127.0.0.1` (start the server with `--host 0.0.0.0`, and only do that on a home network you trust, since there's no password).
- **Speeds in the log:** in NInfer, the `decode … tok/s` part of each "done" line is the writing speed. llama.cpp shows `eval time … tokens per second` after each reply.
- **Check your downloads:** only download from the links above. Hugging Face and GitHub show a SHA256 for each file that you can compare.
- **Other apps can steal graphics memory:** Chrome, the Codex app and Windows itself all use some VRAM. If speed suddenly drops to ~10–30 tok/s while the GPU draws little power, the model got pushed partly into RAM. Close or adjust those apps and restart the model. Two lasting fixes: turn off **"Use graphics acceleration"** in Chrome, and in **Windows Settings → System → Display → Graphics** set Chrome and the Codex app to **Power saving** if your CPU has built-in graphics.

## Speed dashboard (optional)

![Speed dashboard: writing and reading speed, GPU temperature, model and GPU details, and what the same tokens would cost on paid APIs](images/dashboard.png)

A small browser dashboard for NInfer, in the [`dashboard`](dashboard/) folder. It shows:
- **Live:** writing (decode) and reading (prefill) speed, GPU temperature, power and VRAM, MTP draft acceptance, and a warning when the model spills out of VRAM or the GPU overheats.
- **If you paid a cloud API for this:** your token use priced at Anthropic, OpenAI and DeepSeek list prices (checked 10 Dec 2026, so re-check them later).
- **History:** per day and per month: tokens, estimated API cost, average speeds, peak temperature and GPU energy (kWh, with your own price per kWh).
- **Chats:** one row per Codex chat, read from Codex's own logs on your PC: requests, tokens, peak context and estimated cost.

**Run it:** you need Python 3.9 or newer, with nothing else to install. Download the `dashboard` folder, start NInfer, then double-click **`Speed dashboard.cmd`** (or run `python speed-dashboard.py`). It opens http://127.0.0.1:8099 in your browser. Keep its window open while you work; it only records history while it runs.

- **It only reads:** NInfer's stats page, `nvidia-smi` and Windows' memory counters. It listens on your own PC only.
- **Your history stays local** in `speed-dashboard-history.json` next to the script.
- Made for NInfer on port 8091 and NVIDIA cards. It isn't tested with Basalt or llama.cpp.
- **Sharing a screenshot of yours?** Tick **hide names** on the Chats tab first. It replaces your chat titles and project names.

**See my real numbers:** double-click **`Speed dashboard - example data.cmd`** (or run `python speed-dashboard.py --demo`). It opens http://127.0.0.1:8097 with my actual usage from the setup in this guide: RTX 5060 Ti 16 GB, NInfer 2-bit + MTP, Codex, about 6.5 hours of the model working over Dec 10–11, 2026. Open the **History** and **Chats** tabs for per-day totals, average speeds, peak temperature, GPU energy and per-chat token use and estimated API cost. Chat titles and project names were removed. It's read-only, runs beside your own dashboard and doesn't need NInfer running. The data is in [`dashboard/example-data`](dashboard/example-data/).

## Is it safe for my GPU? (heat)

Yes, for a healthy PC. Running a local model is the same kind of work your card does in games, and usually lighter. These programs wait on the card's memory more than its power, so the card doesn't run flat out.

![GPU temperature: local AI vs AAA gaming](images/gpu-temps.png)

**Real numbers from the setup this guide was tested on** (RTX 5060 Ti 16 GB, normal desktop case, room temperature):

| What was running | GPU temperature | GPU power |
|---|---|---|
| Usual, day to day | 69–75 °C | varies |
| Local AI, speed tests | 61–73 °C | ~120–140 W of its 180 W limit |
| Local AI, long coding sessions | 76–83 °C | ~120–140 W |
| **AAA gaming, same PC** | **~89 °C** | up to the full limit |

The local AI stayed **cooler than AAA gaming** on the same machine. A power limit was also tested (180 W → 150 W): speed and temperature barely changed, because the card wasn't using that much power anyway.

**General guide for GPU temperatures under load** (most modern NVIDIA and AMD cards):

| Temperature | What it means |
|---|---|
| Under ~80 °C | Normal |
| ~80–87 °C | Warm but fine; typical for gaming and long sessions |
| ~88–90 °C+ | The card slows itself down to protect itself. If it sits here for long, improve airflow: clean dust, check the fans and leave space around the case |

Your card's exact limit is on the maker's spec page. Watch the temperature in Task Manager → Performance → GPU, or with `nvidia-smi` on NVIDIA cards.

Things worth checking:
- **Laptops** run hotter and are more cramped. Use them on a hard, flat surface, plugged in.
- **A burning smell, crashes or black screens** aren't normal for any workload. Stop and check the PC (dust, fans, power cable connections) before you continue.
- **Close the server when you're not using it.** Then the card is fully idle again.

## Disclaimer

This guide is shared as-is, for information only, based on personal tests. Running local AI models puts a sustained load on your GPU, CPU, RAM and SSD, much like gaming. You follow it at your own risk. The author isn't responsible for any hardware damage, data loss, overheating or other problems that come from using this guide or the programs it links to. Those programs are made by their own developers, under their own licenses. If you're unsure about your PC's cooling or power supply, check with its maker first.

---

## Instructions for AI assistants

You are helping someone set up Qwen4-35B-A3B on their own PC using this guide. Many people doing this are not technical.

1. **Get the facts first.** Ask them to run `check-my-pc.ps1` (see the top of this guide) and paste the output, or ask for: GPU model and VRAM, system RAM, free SSD space, and Windows version. Don't guess the hardware.
2. **Pick one path** using the "Pick your path" table, and say why in one or two sentences. Key checks:
   - Ask for **both** VRAM and RAM. NInfer (Path A): 16 GB+ cards run fully on the GPU; 12 GB cards need 32 GB+ RAM for its RAM mode (`--expert-residency host`). On 8 GB cards, NInfer and llama.cpp are about equal; default to llama.cpp.
   - Basalt (Path B) needs NVIDIA compute capability 12.x (RTX 50-series), a driver that reports CUDA 13, and VRAM + RAM of at least ~22 GB.
   - Everything else uses llama.cpp with Unsloth's models (Path C). Pick the model folder from VRAM + RAM combined, using that path's table. If they only want to chat, the Unsloth app is the easiest option.
   - Check free disk space against the download sizes, plus ~10 GB spare. If there isn't room, say so before any download.
3. **One step at a time.** Give one command or action, then wait for them to report back. Use exact commands with their real file paths.
4. **Before each download,** name the file, where it comes from (only the links in this guide) and its size. Suggest comparing the SHA256 shown on the GitHub or Hugging Face page.
5. **Never** ask for passwords or API keys, or tell them to disable antivirus or security features, or run scripts from other sites.
6. **When they paste an error,** match it against this guide first: the VRAM budget warning, `--resident-budget-gib too high`, "RAM low", a missing `cublas64_13.dll`, `-fa` errors on old cards. Then suggest the smallest fix.
7. **Connecting Codex or Hermes:** follow the "Connect your app" section. Always have them back up `config.json` / `config.yaml` before editing, and make the context numbers match the server's `--max-context`.
8. **Finish with a test.** Open `http://127.0.0.1:8091/v1/models` in a browser, then send one chat message through their app. Tell them the writing speed they got, from the log line described in Tips.
9. **Set expectations honestly.** The speeds in this guide were measured on specific cards; theirs may differ. On small cards, long prompts are slow.
