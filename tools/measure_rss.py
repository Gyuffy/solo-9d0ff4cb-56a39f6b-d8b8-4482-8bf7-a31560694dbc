#!/usr/bin/env python3
"""测量服务处理 128 MiB 样例全流程时的峰值 RSS 增量。

流程：启动应用服务 → 采样空闲 RSS → 用 curl 发起真实 multipart 上传 →
处理期间高频读取 /proc/<pid>/status 的 VmRSS → 输出基线、峰值与增量。
客户端（curl）是独立进程，其内存不计入服务 RSS。
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read_rss(pid: int) -> int:
    with open(f"/proc/{pid}/status", encoding="ascii") as fp:
        for line in fp:
            if line.startswith("VmRSS:"):
                return int(line.split()[1])  # KiB
    raise RuntimeError("读不到 VmRSS")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample-dir", default="/tmp/sample128")
    ap.add_argument("--port", type=int, default=8020)
    args = ap.parse_args()

    env = dict(
        os.environ,
        PORT=str(args.port),
        HOST="127.0.0.1",
        ARCHIVE_DIR=os.path.join(tempfile.mkdtemp(prefix="rss_merge_"), "archive"),
    )
    server = subprocess.Popen(
        [sys.executable, "-m", "app.server"],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        # 等服务起来
        for _ in range(50):
            if server.poll() is not None:
                print(server.stdout.read())
                raise SystemExit("服务启动失败")
            try:
                import urllib.request

                urllib.request.urlopen(f"http://127.0.0.1:{args.port}/healthz", timeout=1)
                break
            except OSError:
                time.sleep(0.1)

        time.sleep(1.0)  # 稳定后再测空闲基线
        baseline_samples = [read_rss(server.pid) for _ in range(5)]
        baseline = max(baseline_samples)
        print(f"空闲 RSS 基线：{baseline / 1024:.2f} MiB（5 次采样最大值）")

        manifest = json.load(
            open(os.path.join(args.sample_dir, "manifest.json"), encoding="utf-8")
        )
        fn = " ".join(map(str, manifest["front"]["paper_numbers"]))
        bn = " ".join(map(str, manifest["back"]["paper_numbers"]))
        curl_cmd = [
            "curl", "-sS", "--max-time", "300",
            "-F", f"front_file=@{os.path.join(args.sample_dir, 'front.tif')}",
            "-F", f"back_file=@{os.path.join(args.sample_dir, 'back.tif')}",
            "-F", f"front_numbers={fn}",
            "-F", f"back_numbers={bn}",
            "-o", os.path.join(args.sample_dir, "merged.tif"),
            "-w", "HTTP %{http_code}，下载 %{size_download} 字节，耗时 %{time_total}s\n",
            f"http://127.0.0.1:{args.port}/merge",
        ]
        print("发起 128 MiB 上传合卷请求 …")
        curl = subprocess.Popen(curl_cmd, stdout=subprocess.PIPE, text=True)
        peak = baseline
        while curl.poll() is None:
            peak = max(peak, read_rss(server.pid))
            time.sleep(0.02)
        # 收尾阶段再补几秒采样
        deadline = time.time() + 3
        while time.time() < deadline:
            peak = max(peak, read_rss(server.pid))
            time.sleep(0.05)
        out, _ = curl.communicate()
        print(out.strip())
        if curl.returncode != 0:
            raise SystemExit(f"curl 失败，退出码 {curl.returncode}")

        merged = os.path.join(args.sample_dir, "merged.tif")
        size = os.path.getsize(merged)
        delta = peak - baseline
        print(f"处理期峰值 RSS：{peak / 1024:.2f} MiB")
        print(f"峰值 - 空闲基线：{delta} KiB = {delta / 1024:.2f} MiB（预算 32 MiB）")
        print(f"成品大小：{size} 字节（{size / 1024 / 1024:.2f} MiB）")
        if delta > 32 * 1024:
            print("结论：超出 32 MiB 预算，不合格")
            return 1
        print("结论：内存增量在 32 MiB 预算内，合格")
        return 0
    finally:
        if server.poll() is None:
            server.send_signal(signal.SIGINT)
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()


if __name__ == "__main__":
    raise SystemExit(main())
