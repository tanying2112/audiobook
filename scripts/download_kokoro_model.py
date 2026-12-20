#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""安全下载 Kokoro ONNX 模型与 voices 文件。

下载到同目录 .part 临时文件，校验长度/可选 SHA256 后原子替换正式文件。
仓库不嵌入未经核实的摘要；建议先从可信发布渠道取得摘要并传入对应参数。

用法：.venv/bin/python scripts/download_kokoro_model.py [选项]
"""

import argparse
import hashlib
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional

MODEL_FILES = [
    {
        "name": "kokoro-v1.0.onnx",
        "url": "https://huggingface.co/hexgrad/Kokoro-82M/resolve/main/kokoro-v1.0.onnx",
        "size_mb": 82,
    },
    {
        "name": "voices-v1.0.bin",
        "url": "https://huggingface.co/hexgrad/Kokoro-82M/resolve/main/voices-v1.0.bin",
        "size_mb": 28,
    },
]
FALLBACK_URLS = {
    "kokoro-v1.0.onnx": [
        "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1/kokoro-v1.0.onnx",
    ],
    "voices-v1.0.bin": [
        "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1/voices-v1.0.bin",
    ],
}
CHUNK_SIZE = 1024 * 1024
DEFAULT_TIMEOUT = 90


def calculate_sha256(filepath: Path) -> str:
    digest = hashlib.sha256()
    with filepath.open("rb") as stream:
        for chunk in iter(lambda: stream.read(CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _verify(filepath: Path, expected_sha256: Optional[str], expected_size: Optional[int]) -> bool:
    if not filepath.is_file() or filepath.stat().st_size <= 0:
        print(f"  ✗ 文件缺失或为空：{filepath}")
        return False
    size = filepath.stat().st_size
    if expected_size is not None and size != expected_size:
        print(f"  ✗ 长度不匹配：期望 {expected_size}，实际 {size}")
        return False
    if expected_sha256:
        actual = calculate_sha256(filepath)
        if actual.lower() != expected_sha256.lower():
            print(f"  ✗ SHA256 不匹配：期望 {expected_sha256}，实际 {actual}")
            return False
        print(f"  ✓ SHA256 已校验：{actual}")
    else:
        print("  ⚠ 未提供可信 SHA256；仅确认文件非空及 HTTP 传输长度")
    return True


def download_with_progress(
    url: str,
    filepath: Path,
    expected_sha256: Optional[str] = None,
    proxy: Optional[str] = None,
    resume: bool = True,
    timeout: int = DEFAULT_TIMEOUT,
) -> bool:
    """下载至 .part，支持可靠 Range 续传并在成功后原子替换目标文件。"""
    filepath.parent.mkdir(parents=True, exist_ok=True)
    partial = filepath.with_name(filepath.name + ".part")
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy, "https": proxy}) if proxy else urllib.request.ProxyHandler({})
    )
    offset = partial.stat().st_size if resume and partial.exists() else 0
    request = urllib.request.Request(url)
    if offset:
        request.add_header("Range", f"bytes={offset}-")

    try:
        response = opener.open(request, timeout=timeout)
        with response:
            status = getattr(response, "status", response.getcode())
            content_range = response.headers.get("Content-Range", "")
            if offset and (status != 206 or not content_range.startswith(f"bytes {offset}-")):
                # Server ignored Range or resumed at a different offset; restart safely.
                offset = 0
                partial.unlink(missing_ok=True)
                response.close()
                request = urllib.request.Request(url)
                with opener.open(request, timeout=timeout) as fresh:
                    status = getattr(fresh, "status", fresh.getcode())
                    if status != 200:
                        raise OSError(f"期望 HTTP 200，收到 {status}")
                    expected_total = int(fresh.headers["Content-Length"]) if fresh.headers.get("Content-Length") else None
                    _stream_response(fresh, partial, 0, filepath.name)
            else:
                if status not in (200, 206):
                    raise OSError(f"HTTP 状态异常：{status}")
                expected_total = None
                if content_range and "/" in content_range:
                    try:
                        expected_total = int(content_range.rsplit("/", 1)[1])
                    except ValueError:
                        expected_total = None
                elif response.headers.get("Content-Length"):
                    expected_total = offset + int(response.headers["Content-Length"])
                _stream_response(response, partial, offset, filepath.name)

        if expected_total is not None and partial.stat().st_size != expected_total:
            raise OSError(f"下载长度不完整：期望 {expected_total}，实际 {partial.stat().st_size}")
        if not _verify(partial, expected_sha256, expected_total):
            return False
        partial.replace(filepath)
        return True
    except (urllib.error.URLError, urllib.error.HTTPError, OSError, ValueError) as exc:
        print(f"  ✗ 下载失败：{exc}")
        return False


def _stream_response(response, partial: Path, offset: int, display_name: str) -> None:
    total = int(response.headers.get("Content-Length", 0)) + offset
    mode = "ab" if offset else "wb"
    downloaded = offset
    print(f"  正在下载 {display_name}（约 {total / 1024 / 1024:.1f} MB）...")
    with partial.open(mode) as stream:
        while chunk := response.read(CHUNK_SIZE):
            stream.write(chunk)
            downloaded += len(chunk)
            if total:
                percent = min(100.0, downloaded * 100 / total)
                sys.stdout.write(f"\r  {percent:5.1f}% ({downloaded / 1024 / 1024:.1f}/{total / 1024 / 1024:.1f} MB)")
                sys.stdout.flush()
        stream.flush()
    print()


def try_download_with_fallbacks(file_info: dict, output_dir: Path, proxy: Optional[str], resume: bool, sha256: Optional[str]) -> bool:
    filepath = output_dir / file_info["name"]
    urls = [file_info["url"], *FALLBACK_URLS.get(file_info["name"], [])]
    for index, url in enumerate(urls):
        source = "主地址" if index == 0 else f"备用地址 {index}"
        print(f"  尝试{source}：{url}")
        if download_with_progress(url, filepath, expected_sha256=sha256, proxy=proxy, resume=resume):
            return True
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description="下载 Kokoro ONNX 模型（需 Python 3.11/3.12 项目虚拟环境）")
    parser.add_argument("--output-dir", "-o", default="./models/kokoro-onnx", help="模型保存目录")
    parser.add_argument("--proxy", "-p", help="HTTP(S) 代理 URL")
    parser.add_argument("--no-resume", action="store_true", help="忽略 .part 文件并从头下载")
    parser.add_argument("--verify-only", action="store_true", help="仅检查已有文件")
    parser.add_argument("--sha256-model", help="kokoro-v1.0.onnx 的可信 SHA256")
    parser.add_argument("--sha256-voices", help="voices-v1.0.bin 的可信 SHA256")
    args = parser.parse_args()

    supplied_hashes = [args.sha256_model, args.sha256_voices]
    for digest in supplied_hashes:
        if digest and not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
            parser.error("SHA256 必须恰好为 64 位十六进制字符")

    output_dir = Path(args.output_dir).expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    all_ok = True
    for info, digest in zip(MODEL_FILES, supplied_hashes, strict=True):
        filepath = output_dir / info["name"]
        print(f"\n[{info['name']}]")
        if args.verify_only:
            all_ok = _verify(filepath, digest, None) and all_ok
        else:
            if filepath.exists() and not args.no_resume and _verify(filepath, digest, None):
                print("  ✓ 文件已存在，跳过下载")
                continue
            if args.no_resume:
                filepath.with_name(filepath.name + ".part").unlink(missing_ok=True)
            ok = try_download_with_fallbacks(info, output_dir, args.proxy, not args.no_resume, digest)
            if not ok:
                print(f"  ✗ 下载失败：{info['name']}")
            all_ok = ok and all_ok
    print(f"\n模型目录：{output_dir}")
    if all_ok and not any(supplied_hashes):
        print("注意：下载未作密码学完整性校验；若要校验，请提供可信来源的 SHA256 参数。")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
