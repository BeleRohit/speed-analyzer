#!/usr/bin/env python3
"""
speedtest.py — CLI Internet Speed Test Tool

Measurement Methodology:
- Selects best server from hardcoded list by measuring HTTP HEAD latency
- Latency: 20 HTTP HEAD requests, ping = min RTT, jitter = stddev of RTTs
- Download: 4 parallel async GET streams (~25MB each), sampled every 250ms
- Upload: 4 parallel async POST streams (~10MB each), sampled every 250ms
- Trimming (Ookla method): drop bottom 10% + top 10% of samples, then drop
  additional 20% from bottom (TCP slow-start). Final speed = mean of remaining
  30th–90th percentile samples.

Dependencies: httpx, rich (see requirements.txt)
"""

import argparse
import asyncio
import json
import math
import os
import statistics
import sys
import time
from dataclasses import dataclass, field

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

import httpx
from rich.console import Console
from rich.live import Live
from rich.panel import Panel
from rich.progress import Progress, SpinnerColumn, BarColumn, TextColumn, TimeElapsedColumn
from rich.table import Table
from rich.text import Text
from rich.layout import Layout
from rich.columns import Columns
from rich import box

console = Console(force_terminal=True)

# ─── ASCII Art ───────────────────────────────────────────────────────────────

LOGO = r"""
[bold cyan]
  ╔═══════════════════════════════════════════════════════════╗
  ║                                                           ║
  ║   ⚡  S P E E D T E S T  ·  C L I                        ║
  ║                                                           ║
  ║      ░▒▓███████▓▒░  Network Performance Analyzer          ║
  ║                                                           ║
  ╚═══════════════════════════════════════════════════════════╝
[/bold cyan]"""

DOWNLOAD_ART = r"""[bold green]
    ┌──────────┐
    │ ████████ │  ↓↓↓
    │ ████████ │  ↓↓↓   DOWNLOAD
    │ ████████ │  ↓↓↓
    └──────────┘[/bold green]"""

UPLOAD_ART = r"""[bold blue]
    ┌──────────┐
    │ ████████ │  ↑↑↑
    │ ████████ │  ↑↑↑   UPLOAD
    │ ████████ │  ↑↑↑
    └──────────┘[/bold blue]"""

LATENCY_ART = r"""[bold yellow]
    ┌──────────┐
    │  ◉ ─── ◉ │  ←→    LATENCY
    │  ◉ ─── ◉ │  ←→    MEASUREMENT
    └──────────┘[/bold yellow]"""


def spark_line(samples: list[float], width: int = 50) -> str:
    """Generate ASCII spark-line from throughput samples."""
    if not samples:
        return ""
    bars = "▁▂▃▄▅▆▇█"
    mn, mx = min(samples), max(samples)
    rng = mx - mn if mx != mn else 1.0

    # Resample to fit width
    if len(samples) > width:
        step = len(samples) / width
        resampled = [samples[int(i * step)] for i in range(width)]
    else:
        resampled = samples

    line = ""
    for v in resampled:
        idx = int((v - mn) / rng * (len(bars) - 1))
        line += bars[idx]
    return line


def format_speed(mbps: float) -> str:
    if mbps >= 1000:
        return f"{mbps / 1000:.2f} Gbps"
    return f"{mbps:.2f} Mbps"


# ─── Data structures ────────────────────────────────────────────────────────

@dataclass
class Server:
    name: str
    label: str
    url: str
    download_url: str
    upload_url: str


@dataclass
class LatencyResult:
    ping_ms: float
    jitter_ms: float
    rtts: list[float] = field(default_factory=list)


@dataclass
class SpeedResult:
    speed_mbps: float
    samples: list[float] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


# ─── Hardcoded test servers ─────────────────────────────────────────────────

SERVERS = [
    Server(
        name="Cloudflare",
        label="Cloudflare CDN (Global)",
        url="https://speed.cloudflare.com",
        download_url="https://speed.cloudflare.com/__down?bytes={size}",
        upload_url="https://speed.cloudflare.com/__up",
    ),
    Server(
        name="Hetzner-DE",
        label="Hetzner (Falkenstein, DE)",
        url="https://speed.hetzner.de",
        download_url="https://speed.hetzner.de/100MB.bin",
        upload_url="https://speed.hetzner.de",
    ),
    Server(
        name="Tele2-SE",
        label="Tele2 (Stockholm, SE)",
        url="https://speedtest.tele2.net",
        download_url="https://speedtest.tele2.net/100MB.zip",
        upload_url="https://speedtest.tele2.net/upload.php",
    ),
]


# ─── Server Selector ────────────────────────────────────────────────────────

class ServerSelector:
    """Selects best server from hardcoded list based on latency."""

    def __init__(self, servers: list[Server]):
        self.servers = servers

    async def select_best(self) -> tuple[Server, float]:
        results = []
        console.print(LATENCY_ART)
        console.print("[yellow]  Selecting best server...[/yellow]\n")

        async with httpx.AsyncClient(
            timeout=httpx.Timeout(10.0),
            follow_redirects=True,
            http2=True,
        ) as client:
            for server in self.servers:
                latencies = []
                for _ in range(3):
                    try:
                        start = time.perf_counter()
                        await client.head(server.url)
                        rtt = (time.perf_counter() - start) * 1000
                        latencies.append(rtt)
                    except Exception:
                        pass
                if latencies:
                    avg = statistics.mean(latencies)
                    results.append((server, avg))
                    console.print(f"    [dim]├─ {server.label}: {avg:.1f} ms[/dim]")
                else:
                    console.print(f"    [dim red]├─ {server.label}: unreachable[/dim red]")

        if not results:
            raise RuntimeError("All servers unreachable")

        results.sort(key=lambda x: x[1])
        best, latency = results[0]
        console.print(f"    [bold green]└─ Selected: {best.label} ({latency:.1f} ms)[/bold green]\n")
        return best, latency


# ─── Latency Tester ──────────────────────────────────────────────────────────

class LatencyTester:
    """Runs 20-ping measurement, returns ping (min RTT) and jitter (stddev)."""

    def __init__(self, server: Server):
        self.server = server

    async def measure(self) -> LatencyResult:
        rtts = []
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(10.0),
            follow_redirects=True,
            http2=True,
        ) as client:
            with Progress(
                SpinnerColumn(),
                TextColumn("[yellow]Measuring latency[/yellow]"),
                BarColumn(),
                TextColumn("{task.completed}/20 pings"),
                console=console,
            ) as progress:
                task = progress.add_task("ping", total=20)
                for _ in range(20):
                    try:
                        start = time.perf_counter()
                        await client.head(self.server.url)
                        rtt = (time.perf_counter() - start) * 1000
                        rtts.append(rtt)
                    except Exception:
                        pass
                    progress.advance(task)

        if not rtts:
            return LatencyResult(ping_ms=-1, jitter_ms=-1)

        return LatencyResult(
            ping_ms=min(rtts),
            jitter_ms=statistics.stdev(rtts) if len(rtts) > 1 else 0.0,
            rtts=rtts,
        )


# ─── Ookla Trimming ─────────────────────────────────────────────────────────

def ookla_trim(samples: list[float]) -> list[float]:
    """
    Ookla trimming: sort samples, drop bottom 10% and top 10%,
    then drop additional 20% from bottom (slow-start).
    Remaining = 30th–90th percentile.
    """
    if len(samples) < 5:
        return samples

    s = sorted(samples)
    n = len(s)
    low_cut = int(n * 0.10)
    high_cut = int(n * 0.10)
    s = s[low_cut: n - high_cut if high_cut > 0 else n]

    additional = int(len(s) * 0.25)  # 20% of original ≈ 25% of remaining 80%
    s = s[additional:]

    return s if s else samples


# ─── Download Tester ─────────────────────────────────────────────────────────

class DownloadTester:
    """Runs async multi-stream download, returns samples and final Mbps."""

    STREAM_SIZE = 25 * 1024 * 1024  # 25MB per stream
    NUM_STREAMS = 4
    SAMPLE_INTERVAL = 0.25

    def __init__(self, server: Server):
        self.server = server
        self.samples: list[float] = []
        self.errors: list[str] = []
        self._total_bytes = 0
        self._lock = asyncio.Lock()
        self._start_time = 0.0
        self._last_sample_time = 0.0
        self._last_sample_bytes = 0

    async def _download_stream(self, client: httpx.AsyncClient, stream_id: int):
        url = self.server.download_url.format(size=self.STREAM_SIZE)
        try:
            async with client.stream("GET", url) as resp:
                resp.raise_for_status()
                async for chunk in resp.aiter_bytes(chunk_size=65536):
                    async with self._lock:
                        self._total_bytes += len(chunk)
        except Exception as e:
            self.errors.append(f"Download stream {stream_id}: {e}")

    async def _sampler(self):
        self._last_sample_time = time.perf_counter()
        self._last_sample_bytes = 0
        while True:
            await asyncio.sleep(self.SAMPLE_INTERVAL)
            now = time.perf_counter()
            async with self._lock:
                current_bytes = self._total_bytes
            elapsed = now - self._last_sample_time
            delta_bytes = current_bytes - self._last_sample_bytes
            if elapsed > 0:
                mbps = (delta_bytes * 8) / (elapsed * 1_000_000)
                if mbps > 0:
                    self.samples.append(mbps)
            self._last_sample_time = now
            self._last_sample_bytes = current_bytes

    async def measure(self) -> SpeedResult:
        console.print(DOWNLOAD_ART)
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(60.0),
            follow_redirects=True,
            http2=True,
        ) as client:
            self._start_time = time.perf_counter()

            sampler_task = asyncio.create_task(self._sampler())

            with Progress(
                SpinnerColumn(),
                TextColumn("[green]Downloading[/green]"),
                BarColumn(bar_width=40),
                TextColumn("[green]{task.fields[speed]}[/green]"),
                TimeElapsedColumn(),
                console=console,
            ) as progress:
                ptask = progress.add_task("download", total=None, speed="-- Mbps")

                async def download_with_progress():
                    tasks = [
                        self._download_stream(client, i) for i in range(self.NUM_STREAMS)
                    ]
                    done_event = asyncio.Event()

                    async def run_all():
                        await asyncio.gather(*tasks)
                        done_event.set()

                    asyncio.create_task(run_all())

                    while not done_event.is_set():
                        await asyncio.sleep(0.3)
                        if self.samples:
                            progress.update(ptask, speed=f"{self.samples[-1]:.1f} Mbps")

                    if self.samples:
                        progress.update(ptask, speed=f"{self.samples[-1]:.1f} Mbps")

                await download_with_progress()

            sampler_task.cancel()
            try:
                await sampler_task
            except asyncio.CancelledError:
                pass

        trimmed = ookla_trim(self.samples)
        final_speed = statistics.mean(trimmed) if trimmed else 0.0

        return SpeedResult(
            speed_mbps=final_speed,
            samples=self.samples,
            errors=self.errors,
        )


# ─── Upload Tester ───────────────────────────────────────────────────────────

class UploadTester:
    """Runs async multi-stream upload, returns samples and final Mbps."""

    STREAM_SIZE = 10 * 1024 * 1024  # 10MB per stream
    NUM_STREAMS = 4
    SAMPLE_INTERVAL = 0.25
    CHUNK_SIZE = 65536

    def __init__(self, server: Server):
        self.server = server
        self.samples: list[float] = []
        self.errors: list[str] = []
        self._total_bytes = 0
        self._lock = asyncio.Lock()
        self._payload = os.urandom(self.STREAM_SIZE)

    async def _upload_stream(self, client: httpx.AsyncClient, stream_id: int):
        try:
            total = len(self._payload)
            sent = 0

            async def body_gen():
                nonlocal sent
                while sent < total:
                    end = min(sent + self.CHUNK_SIZE, total)
                    chunk = self._payload[sent:end]
                    sent = end
                    async with self._lock:
                        self._total_bytes += len(chunk)
                    yield chunk

            await client.post(
                self.server.upload_url,
                content=body_gen(),
                headers={"Content-Type": "application/octet-stream",
                         "Content-Length": str(total)},
            )
        except Exception as e:
            self.errors.append(f"Upload stream {stream_id}: {e}")

    async def _sampler(self):
        self._last_sample_time = time.perf_counter()
        self._last_sample_bytes = 0
        while True:
            await asyncio.sleep(self.SAMPLE_INTERVAL)
            now = time.perf_counter()
            async with self._lock:
                current_bytes = self._total_bytes
            elapsed = now - self._last_sample_time
            delta_bytes = current_bytes - self._last_sample_bytes
            if elapsed > 0:
                mbps = (delta_bytes * 8) / (elapsed * 1_000_000)
                if mbps > 0:
                    self.samples.append(mbps)
            self._last_sample_time = now
            self._last_sample_bytes = current_bytes

    async def measure(self) -> SpeedResult:
        console.print(UPLOAD_ART)
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(60.0),
            follow_redirects=True,
            http2=True,
        ) as client:
            sampler_task = asyncio.create_task(self._sampler())

            with Progress(
                SpinnerColumn(),
                TextColumn("[blue]Uploading[/blue]"),
                BarColumn(bar_width=40),
                TextColumn("[blue]{task.fields[speed]}[/blue]"),
                TimeElapsedColumn(),
                console=console,
            ) as progress:
                ptask = progress.add_task("upload", total=None, speed="-- Mbps")

                async def upload_with_progress():
                    tasks = [
                        self._upload_stream(client, i) for i in range(self.NUM_STREAMS)
                    ]
                    done_event = asyncio.Event()

                    async def run_all():
                        await asyncio.gather(*tasks)
                        done_event.set()

                    asyncio.create_task(run_all())

                    while not done_event.is_set():
                        await asyncio.sleep(0.3)
                        if self.samples:
                            progress.update(ptask, speed=f"{self.samples[-1]:.1f} Mbps")

                    if self.samples:
                        progress.update(ptask, speed=f"{self.samples[-1]:.1f} Mbps")

                await upload_with_progress()

            sampler_task.cancel()
            try:
                await sampler_task
            except asyncio.CancelledError:
                pass

        trimmed = ookla_trim(self.samples)
        final_speed = statistics.mean(trimmed) if trimmed else 0.0

        return SpeedResult(
            speed_mbps=final_speed,
            samples=self.samples,
            errors=self.errors,
        )


# ─── Result Display ─────────────────────────────────────────────────────────

class ResultDisplay:
    """Handles all rich CLI rendering including final panel."""

    @staticmethod
    def show_results(
        server: Server,
        latency: LatencyResult,
        download: SpeedResult,
        upload: SpeedResult | None,
    ):
        console.print()

        # Sparklines
        dl_spark = spark_line(download.samples)
        ul_spark = spark_line(upload.samples) if upload else ""

        # Build result table
        table = Table(
            box=box.DOUBLE_EDGE,
            title="[bold cyan]⚡ SPEED TEST RESULTS[/bold cyan]",
            title_style="bold",
            min_width=60,
            show_header=False,
            padding=(0, 2),
        )
        table.add_column("Metric", style="bold", width=20)
        table.add_column("Value", width=40)

        table.add_row("🌐 Server", f"[cyan]{server.label}[/cyan]")
        table.add_row("", "")
        table.add_row(
            "📡 Ping",
            f"[yellow]{latency.ping_ms:.2f} ms[/yellow]",
        )
        table.add_row(
            "📊 Jitter",
            f"[yellow]{latency.jitter_ms:.2f} ms[/yellow]",
        )
        table.add_row("", "")
        table.add_row(
            "⬇  Download",
            f"[bold green]{format_speed(download.speed_mbps)}[/bold green]",
        )
        if upload:
            table.add_row(
                "⬆  Upload",
                f"[bold blue]{format_speed(upload.speed_mbps)}[/bold blue]",
            )

        console.print(Panel(table, border_style="cyan", padding=(1, 2)))

        # Sparkline panel
        spark_content = ""
        spark_content += f"[green]Download:[/green] [dim]{dl_spark}[/dim]\n"
        spark_content += f"           {format_speed(min(download.samples) if download.samples else 0)} → {format_speed(max(download.samples) if download.samples else 0)}\n"
        if upload and ul_spark:
            spark_content += f"\n[blue]Upload:  [/blue] [dim]{ul_spark}[/dim]\n"
            spark_content += f"           {format_speed(min(upload.samples) if upload.samples else 0)} → {format_speed(max(upload.samples) if upload.samples else 0)}"

        console.print(Panel(
            spark_content,
            title="[bold]📈 Throughput Over Time[/bold]",
            border_style="dim",
            padding=(1, 2),
        ))

        # Errors
        all_errors = download.errors + (upload.errors if upload else [])
        if all_errors:
            console.print(Panel(
                "\n".join(f"[red]• {e}[/red]" for e in all_errors),
                title="[bold red]⚠ Errors[/bold red]",
                border_style="red",
            ))

    @staticmethod
    def show_json(
        server: Server,
        latency: LatencyResult,
        download: SpeedResult,
        upload: SpeedResult | None,
    ):
        result = {
            "server": {"name": server.name, "label": server.label},
            "ping_ms": round(latency.ping_ms, 2),
            "jitter_ms": round(latency.jitter_ms, 2),
            "download_mbps": round(download.speed_mbps, 2),
            "download_samples": [round(s, 2) for s in download.samples],
        }
        if upload:
            result["upload_mbps"] = round(upload.speed_mbps, 2)
            result["upload_samples"] = [round(s, 2) for s in upload.samples]
        result["errors"] = download.errors + (upload.errors if upload else [])
        print(json.dumps(result, indent=2))


# ─── Main ────────────────────────────────────────────────────────────────────

async def run(args):
    console.print(LOGO)

    # Server selection
    selector = ServerSelector(SERVERS)
    server, _ = await selector.select_best()

    # Latency
    latency_tester = LatencyTester(server)
    latency = await latency_tester.measure()
    console.print(f"  [yellow]Ping: {latency.ping_ms:.2f} ms | Jitter: {latency.jitter_ms:.2f} ms[/yellow]\n")

    # Download
    dl_tester = DownloadTester(server)
    download = await dl_tester.measure()
    console.print(f"  [green]Download: {format_speed(download.speed_mbps)}[/green]\n")

    # Upload
    upload = None
    if not args.no_upload:
        ul_tester = UploadTester(server)
        upload = await ul_tester.measure()
        console.print(f"  [blue]Upload: {format_speed(upload.speed_mbps)}[/blue]\n")

    # Results
    if args.json:
        ResultDisplay.show_json(server, latency, download, upload)
    else:
        ResultDisplay.show_results(server, latency, download, upload)


def main():
    parser = argparse.ArgumentParser(
        description="CLI Internet Speed Test - measure download, upload, latency & jitter",
    )
    parser.add_argument("--no-upload", action="store_true", help="Skip upload test")
    parser.add_argument("--json", action="store_true", help="Output results as JSON")
    args = parser.parse_args()

    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        console.print("\n[red]Test cancelled.[/red]")
    except Exception as e:
        console.print(f"\n[bold red]Error: {e}[/bold red]")
        raise


if __name__ == "__main__":
    main()
