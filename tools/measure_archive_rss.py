#!/usr/bin/env python3
"""测量收卷/封存/下载全流程的服务峰值 RSS 增量（预算 32 MiB）。

流程：启动服务 → 采样空闲 RSS → 用 curl 逐批上传 8 个单面批（64 × 1 MiB）、
封存 6 版、下载成品、作废 4 版并回收 → 全程高频采样 /proc/<pid>/status。
客户端（curl）是独立进程，其内存不计入服务 RSS。

用法：
  python3 tools/measure_archive_rss.py --sample-dir /tmp/sample_arch
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BUDGET_KIB = 32 * 1024


def read_rss(pid: int) -> int:
    with open(f"/proc/{pid}/status", encoding="ascii") as fp:
        for line in fp:
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
    raise RuntimeError("读不到 VmRSS")


class Sampler:
    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.peak = 0
        self.running = True

    def poll(self) -> None:
        self.peak = max(self.peak, read_rss(self.pid))


def wait_health(port: int, timeout: float = 10.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            urllib.request.urlopen(
                f"http://127.0.0.1:{port}/healthz", timeout=1
            ).read()
            return
        except OSError:
            time.sleep(0.05)
    raise SystemExit("服务启动超时")


def curl(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["curl", "-sS", "--max-time", "300", *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample-dir", default="/tmp/sample_arch")
    ap.add_argument("--port", type=int, default=8030)
    args = ap.parse_args()

    vol_dir = os.path.join(args.sample_dir, "volume")
    rescan_dir = os.path.join(args.sample_dir, "rescan")
    volume = json.load(open(os.path.join(vol_dir, "manifest.json"), encoding="utf-8"))
    rescan = json.load(open(os.path.join(rescan_dir, "manifest.json"), encoding="utf-8"))

    work = tempfile.mkdtemp(prefix="rss_archive_")
    env = dict(os.environ, PORT=str(args.port), HOST="127.0.0.1", ARCHIVE_DIR=work)
    server = subprocess.Popen(
        [sys.executable, "-m", "app.server"],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    sampler = Sampler(server.pid)
    try:
        wait_health(args.port)
        time.sleep(1.0)
        baseline = max(read_rss(server.pid) for _ in range(5))
        sampler.peak = baseline
        print(f"空闲 RSS 基线：{baseline / 1024:.2f} MiB（5 次采样最大值）")

        def sample_while(proc: subprocess.Popen) -> str:
            while proc.poll() is None:
                sampler.poll()
                time.sleep(0.01)
            sampler.poll()
            out, _ = proc.communicate()
            return out

        def _seal(url_base: str, work_dir: str) -> str:
            # 不带 -d 的 curl 默认 GET；封存是 POST，显式 -d '' 走表单编码
            proc = subprocess.Popen(
                [
                    "curl", "-sS", "--max-time", "120", "-X", "POST", "-d", "",
                    "-o", os.path.join(work_dir, "seal.html"),
                    "-w", "HTTP %{http_code}\n",
                    f"{url_base}/archive/seal",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            out = sample_while(proc)
            assert "HTTP 200" in out, out
            return out

        def post_file(url: str, fields: dict[str, str], files: dict[str, str], out: str) -> str:
            cmd = ["-o", out, "-w", "HTTP %{http_code}\n"]
            for key, value in fields.items():
                cmd += ["-F", f"{key}={value}"]
            for key, path in files.items():
                cmd += ["-F", f"{key}=@{path}"]
            cmd.append(url)
            proc = subprocess.Popen(
                ["curl", "-sS", "--max-time", "300", *cmd],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            return sample_while(proc)

        base = f"http://127.0.0.1:{args.port}"
        for side in ("front", "back"):
            numbers = " ".join(map(str, volume[side]["paper_numbers"]))
            out = post_file(
                f"{base}/archive/batch",
                {"side": side, "numbers": numbers},
                {"tiff_file": os.path.join(vol_dir, f"{side}.tif")},
                os.path.join(work, "resp.html"),
            )
            assert "HTTP 200" in out, out

        # 6 个版本：先封第 1 版，再每两批封一版，最后补交换面一版
        _seal(base, work)
        for index, batch in enumerate(rescan["batches"], start=1):
            out = post_file(
                f"{base}/archive/batch",
                {
                    "side": batch["side"],
                    "numbers": " ".join(map(str, batch["paper_numbers"])),
                },
                {"tiff_file": os.path.join(rescan_dir, batch["file"])},
                os.path.join(work, "resp.html"),
            )
            assert "HTTP 200" in out, out
            if index % 2 == 0:
                _seal(base, work)
        swap_dir = os.path.join(args.sample_dir, "swap")
        swap = json.load(open(os.path.join(swap_dir, "manifest.json"), encoding="utf-8"))
        out = post_file(
            f"{base}/archive/batch",
            {
                "side": swap["side"],
                "numbers": " ".join(map(str, swap["paper_numbers"])),
            },
            {"tiff_file": os.path.join(swap_dir, swap["file"])},
            os.path.join(work, "resp.html"),
        )
        assert "HTTP 200" in out, out
        _seal(base, work)

        state_html = urllib.request.urlopen(f"{base}/versions").read().decode()
        import re

        versions = list(dict.fromkeys(re.findall(r"v\d{6,}", state_html)))
        assert len(versions) >= 6, state_html[:300]

        download_out = os.path.join(work, "version.tif")
        for version in versions:
            proc = subprocess.Popen(
                [
                    "curl", "-sS", "--max-time", "300",
                    "-o", download_out, "-w", "HTTP %{http_code}\n",
                    f"{base}/versions/download?version={version}",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            out = sample_while(proc)
            assert "HTTP 200" in out, out

        # 作废最早的 4 版，保留最近两版（与 archive_check 的预算场景一致）
        for version in versions[:4]:
            proc = subprocess.Popen(
                [
                    "curl", "-sS", "--max-time", "60",
                    "-X", "POST",
                    "-d", f"version={version}",
                    "-o", os.path.join(work, "invalidate.html"),
                    "-w", "HTTP %{http_code}\n",
                    f"{base}/versions/invalidate",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            out = sample_while(proc)
            assert "HTTP 200" in out, out
        proc = subprocess.Popen(
            [
                "curl", "-sS", "--max-time", "120", "-X", "POST",
                "-o", os.path.join(work, "recycle.html"),
                "-w", "HTTP %{http_code}\n",
                f"{base}/archive/recycle",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        out = sample_while(proc)
        assert "HTTP 200" in out, out

        delta = sampler.peak - baseline
        print(f"全流程峰值 RSS：{sampler.peak / 1024:.2f} MiB")
        print(
            f"峰值 - 空闲基线：{delta} KiB = {delta / 1024:.2f} MiB"
            f"（预算 32 MiB）"
        )
        # 只统计档案数据目录（objects/batches/versions/invalidated），
        # 不含下载到同一临时目录的验证副本与 HTML 响应。
        data_size = sum(
            os.path.getsize(os.path.join(base_dir, name))
            for sub in ("objects", "batches", "versions", "invalidated", "ops")
            for base_dir, _dirs, files in os.walk(os.path.join(work, sub))
            for name in files
        )
        print(f"数据目录占用：{data_size / 1024 / 1024:.2f} MiB（预算 96 MiB）")
        ok = delta <= BUDGET_KIB and data_size <= 96 * 1024 * 1024
        print("结论：" + ("合格" if ok else "不合格"))
        return 0 if ok else 1
    finally:
        if server.poll() is None:
            server.send_signal(signal.SIGINT)
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
