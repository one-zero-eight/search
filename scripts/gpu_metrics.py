"""Expose only model metrics and GPU readings to a local Prometheus Docker bridge."""

import argparse
import csv
import http.client
import ipaddress
import json
import math
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


MODELS = {"llm": 8080, "embedder": 8081, "reranker": 8083}
GPU_FIELDS = (
    ("index", None, 1),
    ("name", None, 1),
    ("utilization.gpu", "utilization_percent", 1),
    ("memory.used", "memory_used_bytes", 1024**2),
    ("memory.total", "memory_total_bytes", 1024**2),
    ("temperature.gpu", "temperature_celsius", 1),
)
MAX_RESPONSE = 8 * 1024**2


def gpu_metrics(host: str) -> bytes:
    fields = ",".join(field for field, _, _ in GPU_FIELDS)
    process = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ClearAllForwardings=yes", "-o", "ConnectTimeout=3", "--", host,
         "nvidia-smi", f"--query-gpu={fields}", "--format=csv,noheader,nounits"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=7, check=True,
    )
    lines = []
    for index, name, *values in csv.reader(process.stdout.splitlines(), skipinitialspace=True):
        labels = f'gpu={json.dumps(index)},name={json.dumps(name, ensure_ascii=False)}'
        for (_, metric, multiplier), value in zip(GPU_FIELDS[2:], values, strict=True):
            try:
                number = float(value)
            except ValueError:  # Older drivers report [N/A] for unsupported counters.
                continue
            if math.isfinite(number):
                lines.append(f"catix_gpu_{metric}{{{labels}}} {number * multiplier:.17g}\n")
    if not lines:
        raise ValueError("no GPU metrics")
    return "".join(lines).encode()


def model_response(port: int, path: str) -> tuple[bytes, str]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError("upstream metrics are not available")
        body = response.read(MAX_RESPONSE + 1)
        if len(body) > MAX_RESPONSE:
            raise ValueError("upstream metrics are too large")
        return body, response.getheader("Content-Type", "text/plain; version=0.0.4")
    finally:
        connection.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bind", required=True, type=ipaddress.IPv4Address, help="IP of the local Docker bridge gateway")
    parser.add_argument("--port", type=int, default=9420)
    parser.add_argument("--gpu-host", default="inh-compute", help="SSH host alias (BatchMode, existing host key)")
    parser.add_argument("--targets", type=Path, help="write Prometheus file-SD JSON here after binding")
    parser.add_argument("--models", nargs="*", choices=MODELS, default=["llm", "reranker"])
    args = parser.parse_args()
    if not args.bind.is_private or args.bind.is_unspecified:
        parser.error("--bind must be a specific private or loopback IP")

    routes = {f"/metrics/{model}": MODELS[model] for model in args.models}
    health_routes = {f"/health/{model}": ("embeddings" if model == "embedder" else model, port)
                     for model, port in MODELS.items() if model in args.models or model == "embedder"}
    gpu_path = "/metrics/gpu"

    class MetricsHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            try:
                if self.path == gpu_path:
                    body, mime = gpu_metrics(args.gpu_host), "text/plain; version=0.0.4; charset=utf-8"
                elif self.path in routes:
                    body, mime = model_response(routes[self.path], "/metrics")
                elif self.path in health_routes:
                    model_response(health_routes[self.path][1], "/health")
                    body, mime = b"OK\n", "text/plain"
                else:
                    self.send_error(404)
                    return
            except (OSError, ValueError, http.client.HTTPException, subprocess.SubprocessError):
                self.send_error(502, "Metrics source is unavailable")
                return
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer((str(args.bind), args.port), MetricsHandler) as server:
        if args.targets:
            targets = [{"targets": [f"{args.bind}:{server.server_port}"],
                        "labels": {"metrics_job": path.rsplit("/", 1)[-1], "metrics_path": path}}
                       for path in (*routes, gpu_path)]
            health_targets = [{"targets": [f"http://{args.bind}:{server.server_port}{path}"], "labels": {"model": model}}
                              for path, (model, _) in health_routes.items()]
            for destination, rows in ((args.targets, targets), (args.targets.parent / "health" / args.targets.name, health_targets)):
                destination.parent.mkdir(exist_ok=True)
                pending = destination.with_suffix(".tmp")
                pending.write_text(json.dumps(rows, indent=2) + "\n")
                pending.replace(destination)
        print(f"GPU metrics relay ready on {args.bind}:{server.server_port}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
