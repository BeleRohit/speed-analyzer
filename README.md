# speed-analyzer

CLI internet speed testing tool built from scratch in Python. Measures download speed, upload speed, latency (ping), and jitter using raw HTTP requests — no speedtest-cli or third-party speed testing libraries.

## Features

- **Server Selection** — Auto-selects fastest server from Cloudflare, Hetzner, and Tele2 based on latency
- **Latency & Jitter** — 20 HTTP HEAD round-trip measurements; ping = min RTT, jitter = stddev
- **Download Test** — 4 parallel async streams (25MB each), sampled every 250ms
- **Upload Test** — 4 parallel async streams (10MB each), sampled every 250ms
- **Ookla Trimming** — Drops bottom 10%, top 10%, and additional 20% from bottom (TCP slow-start). Final speed from 30th–90th percentile samples
- **Rich CLI Output** — Live progress bars, colored result panels, ASCII sparkline throughput graphs
- **JSON Output** — Machine-readable output with `--json` flag

## Installation

```bash
pip install -r requirements.txt
```

## Usage

```bash
# Full test (download + upload)
python speedtest.py

# Skip upload
python speedtest.py --no-upload

# JSON output
python speedtest.py --json
```

## Sample Output

```
  ╔═══════════════════════════════════════════════════════════╗
  ║   ⚡  S P E E D T E S T  ·  C L I                        ║
  ║      ░▒▓███████▓▒░  Network Performance Analyzer          ║
  ╚═══════════════════════════════════════════════════════════╝

  ┌─────────────────────────────────────────────────────┐
  │              ⚡ SPEED TEST RESULTS                   │
  │  Server      Cloudflare CDN (Global)                │
  │  Ping        31.25 ms                               │
  │  Jitter      22.91 ms                               │
  │  Download    94.79 Mbps                             │
  │  Upload      45.32 Mbps                             │
  └─────────────────────────────────────────────────────┘

  Download: ▁▇▇▇▇▇▇▇▇▇▇▇▇▇▇▇▁▇▇▇▇▆▇▆▇▇▇▇▇▇▇▆█▇▄▅▇
  Upload:   ▁▃▅▆▇▇▇▇▇▇▇▇▇▇▇▇▇▇▇▆▇▇▇▇▇▇▇▇▇▇▇▇▇▇▇▇▇
```

## How It Works

1. **Server Selection** — Pings 3 hardcoded servers, picks lowest latency
2. **Latency** — 20 HTTP HEAD requests measure round-trip times
3. **Download/Upload** — 4 concurrent async HTTP streams via `httpx` + `asyncio.gather`
4. **Sampling** — Background coroutine snapshots throughput every 250ms
5. **Trimming** — Ookla methodology applied to raw samples before averaging
6. **Display** — `rich` library renders results with progress bars and sparklines

## Dependencies

- `httpx` — Async HTTP client with HTTP/2 support
- `rich` — Terminal formatting, progress bars, panels

## Constraints

- No speedtest-cli, fast-cli, or Ookla API wrappers
- All measurement logic implemented directly with httpx + asyncio
- Ookla trimming algorithm applied manually on raw sample arrays
- Upload payload generated once, reused across streams (avoids CPU skew)
- Connection errors handled gracefully — failed streams excluded from results
